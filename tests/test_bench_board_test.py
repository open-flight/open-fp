import json
import queue
import re
import threading
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

import board_test
import pytest
import single_cell
from board_test import (
    FAULTS,
    FS,
    MEASURES,
    PAGE,
    PLUG_RATIO,
    SKETCH_VERSION,
    Beat,
    Drdy,
    Finished,
    Gone,
    Hello,
    Meas,
    Other,
    Readback,
    Session,
    Simulator,
    Start,
    check_ain0,
    check_ain1,
    check_avdd,
    check_bus,
    check_drdy,
    check_noise,
    check_ref,
    classify_ain0,
    fake_test,
    judge,
    open_monitor,
    parse_line,
    parts,
    pattern,
    read_log,
    run_monitor,
)
from live_view import Hub, make_handler
from multi_cell import CHANNELS, CS_PIN

SKETCH = Path(__file__).resolve().parents[1] / "bench" / "board_test" / "board_test.ino"


def m(what="avdd", ch="L1", mean=0, std=3, ok=True, n=40, rep=0):
    return Meas(what, ch, ok, n, mean, std, mean - 3 * std, mean + 3 * std, rep)


def ratio(r: float, what: str, ch: str = "L1") -> Meas:
    return m(what, ch, round(r * FS))


def items(lines):
    return [parse_line(x) for x in lines]


def failing(result, ch=None):
    """{(channel or 'board', check name): check} for every check that didn't pass."""
    out = {}
    for name, info in result["channels"].items():
        for c in info["checks"]:
            if c["ok"] is not True:
                out[(name, c["name"])] = c
    for c in result["board"]:
        if c["ok"] is not True:
            out[("board", c["name"])] = c
    return {k: v for k, v in out.items() if ch is None or k[0] == ch}


# -- the sketch and this tool agree ----------------------------------------------------------


def test_sketch_measures_in_the_order_the_tool_expects():
    src = SKETCH.read_text()
    assert tuple(re.findall(r'\{"(\w+)", \{0x', src)) == MEASURES


def test_sketch_version_and_pattern_match():
    src = SKETCH.read_text()
    assert f'#define VERSION "{SKETCH_VERSION}"' in src
    assert '"H,board_test," VERSION' in src and '"W,1," VERSION : "W,0," VERSION' in src
    assert "r[0] = (uint8_t)((i << 4) | 0x0E);" in src
    assert "r[1] = 0xC4;" in src and "r[2] = 0x40;" in src and "r[3] = 0x00;" in src


def test_sketch_chip_selects_match_the_pin_map():
    src = SKETCH.read_text()
    pins = re.search(r"const uint8_t CS\[NCH\] = \{([^}]*)\}", src)[1]
    assert [p.strip() for p in pins.split(",")] == [CS_PIN[ch].lstrip("D") for ch in CHANNELS]


def test_patterns_are_unique_and_never_a_blank_bus():
    pats = [pattern(i) for i in range(8)]
    assert len(set(pats)) == 8
    assert pattern(0) == 0x0EC44000 and pattern(7) == 0x7EC44000
    assert not {0, 0xFFFFFFFF} & set(pats)


def test_parts_follow_the_design_numbering():
    p = parts("R2")
    assert (p["u"], p["j"], p["ra"], p["rs0"], p["cdiff"], p["cbulk"]) == (
        "U6",
        "J6",
        "R601",
        "R603",
        "C604",
        "C607",
    )


# -- parsing ---------------------------------------------------------------------------------


def test_parse_every_line_type():
    assert parse_line("H,board_test,1") == Hello("1")
    assert parse_line("W,0,2") == Beat(False, "2") and parse_line("W,1,2") == Beat(True, "2")
    assert parse_line("W,1") == Beat(True, "1")  # version 1 sent no version
    assert parse_line("P,FB,0") == Start(0xFB, False)
    assert parse_line("P,00,1") == Start(0, True)
    assert parse_line("B,R4,7EC44000") == Readback("R4", 0x7EC44000)
    assert parse_line("M,noise,L2,1,40,-120,412,-1300,1100,0") == Meas(
        "noise", "L2", True, 40, -120, 412, -1300, 1100, 0
    )
    assert parse_line("D,189,200") == Drdy(189, 200)
    assert parse_line("F") == Finished()
    assert parse_line("G\r\n") == Gone()


@pytest.mark.parametrize(
    "line",
    [
        "ssh: Could not resolve hostname open-fp.local",
        "S,1000,95,95,L1:95:1:2:3:4:5",  # another bench sketch
        "B,X9,0EC44000",
        "B,L1,0EC4",
        "M,volts,L1,1,40,1,1,1,1,0",
        "M,avdd,L1,1,40,abc,1,1,1,0",
        "W",
        "W,2",
    ],
)
def test_anything_else_is_other(line):
    assert parse_line(line) == Other(line)


def test_blank_lines_are_skipped():
    assert parse_line("  \n") is None


# -- single checks ---------------------------------------------------------------------------


def test_bus_names_the_fault():
    assert check_bus("L1", pattern(0)).ok
    none = check_bus("L3", 0)
    assert (
        not none.ok and none.value == "no answer" and "U3" in none.hint and "J11 pin 6" in none.hint
    )
    bridged = check_bus("L2", pattern(2))
    assert bridged.value == "L3's pattern" and "D4" in bridged.hint and "D5" in bridged.hint
    garbled = check_bus("R4", 0x12345678)
    assert not garbled.ok and "two chips" in garbled.hint and "J10" not in garbled.hint
    assert check_bus("R4", None).value == "no reading"


def test_unusable_measurements_fail():
    assert check_avdd("L1", None).value == "no reading"
    rejected = check_avdd("L1", m(ok=False, n=0))
    assert not rejected.ok and rejected.value == "setup not taken" and "U1" in rejected.hint


def counts_for_avdd(mv: float) -> int:
    return round(mv / 4 * FS / 2048)


def test_avdd_range():
    assert check_avdd("L1", m(mean=counts_for_avdd(3310))).ok
    low = check_avdd("L4", m(mean=counts_for_avdd(3000)))
    assert not low.ok and low.value == "3.000 V" and "C401" in low.hint


def test_reference_from_ain1_read_two_ways():
    avdd = m(mean=counts_for_avdd(3310))
    a1i = m("ain1i", mean=round(1655 * FS / 2048))  # AIN1 = 1655 mV
    assert check_ref("L1", a1i, ratio(0.5, "ain1"), avdd).value == "3.310 V"
    low = check_ref("L1", a1i, ratio(0.5155, "ain1"), avdd)  # 1655 / 0.5155 = 3210 mV
    assert not low.ok and low.value == "3.210 V" and "REFP0" in low.hint and "C103" in low.hint
    assert check_ref("L1", a1i, ratio(1.0, "ain1"), avdd).value == "no reference"
    assert check_ref("L1", a1i, m("ain1", mean=-5), avdd).value == "no reference"
    railed = check_ref("L1", m("ain1i", mean=FS - 1), ratio(0.99, "ain1"), avdd)
    assert railed.ok is None and "see ain1" in railed.hint
    assert check_ref("L1", a1i, ratio(0.5, "ain1"), None).value == "no reading"


def test_first_rev_b_board_ref_bug_stays_fixed():
    # Board #1 (2026-12-21): the supply monitor read the internal reference even with REFP0/REFN0
    # selected, so the old ref check reported exactly 2.048 V on every channel.
    assert "ref" not in MEASURES and {"ain1i", "ain1"} <= set(MEASURES)


def test_ain1_divider():
    assert check_ain1("L1", ratio(0.5004, "ain1")).ok
    assert "R102" in check_ain1("L1", ratio(0.9999, "ain1")).hint  # bottom resistor open
    assert "R101" in check_ain1("L1", ratio(0.0001, "ain1")).hint  # top resistor open
    wrong = check_ain1("L1", ratio(0.52, "ain1"))
    assert not wrong.ok and "wrong value" in wrong.hint


@pytest.mark.parametrize(
    "a0,src,sink,kind",
    [
        (0.41, 0.90, 0.50, "open"),
        (0.93, 0.95, 0.50, "open"),  # a floating AIN0 can sit anywhere
        (0.025, 0.65, 0.50, "open"),  # 50 uA can't take it past what IDAC1 can drive
        (0.688, 0.700, -0.188, "plug"),
        (0.0004, 0.001, 0.50, "gnd"),
        (0.9999, 0.9999, -0.50, "avdd"),
        (0.503, 0.513, 0.003, "ain1"),
        (0.30, 0.31, 0.19, "odd"),
        (0.688, 0.90, 0.50, "open"),  # near the plug value by chance, but not stiff
        (0.03, 0.30, 0.50, "odd"),  # the 50 uA went somewhere
    ],
)
def test_classify_ain0(a0, src, sink, kind):
    assert classify_ain0(ratio(a0, "ain0"), ratio(src, "src"), ratio(sink, "sink")) == kind


def ain0_check(a0, src, sink, plugs=False, ch="L1"):
    return check_ain0(ch, ratio(a0, "ain0"), ratio(src, "src"), ratio(sink, "sink"), plugs=plugs)


def test_ain0_open_passes_without_plugs_and_fails_with():
    assert ain0_check(0.4, 0.97, 0.48).ok
    need = ain0_check(0.4, 0.97, 0.48, plugs=True, ch="R3")
    assert not need.ok and need.value == "no plug signal" and "J7" in need.hint


def test_ain0_plug_passes_either_way():
    assert ain0_check(PLUG_RATIO, PLUG_RATIO + 0.002, 0.5 - PLUG_RATIO, plugs=True).ok
    assert ain0_check(PLUG_RATIO, PLUG_RATIO + 0.002, 0.5 - PLUG_RATIO).ok


def test_ain0_shorts_point_at_parts():
    gnd = ain0_check(0.0, 0.003, 0.5, ch="R1")
    assert gnd.value == "held at GND" and "C505" in gnd.hint and "E+" not in gnd.hint
    assert "E+" in ain0_check(0.0, 0.003, 0.5, plugs=True).hint
    assert "pins 11-12" in ain0_check(1.0, 1.0, -0.5).hint
    cell = ain0_check(0.5, 0.503, 0.0, ch="R4")
    assert cell.value == "sits at AIN1" and "C804" in cell.hint and "load cell" in cell.hint
    assert "loads AIN0" in ain0_check(0.3, 0.31, 0.19).hint


def test_ain0_needs_all_three_readings():
    c = check_ain0("L1", ratio(0.4, "ain0"), None, ratio(0.48, "sink"))
    assert c.name == "ain0" and not c.ok and c.value == "no reading"


def test_noise():
    assert check_noise("L1", m("noise", mean=-900, std=420)).ok
    assert "C101" in check_noise("L1", m("noise", std=9000)).hint
    assert "offset" in check_noise("L1", m("noise", mean=80_000, std=400)).hint
    assert "CLK" in check_noise("L1", m("noise", std=0, rep=39)).hint
    assert check_noise("L1", m("noise", mean=8_388_607, std=0)).value == "saturated"


def test_drdy():
    assert check_drdy(Drdy(189, 200), True).ok
    slow = check_drdy(Drdy(0, 200), True)
    assert not slow.ok and "J11 pin 3" in slow.hint
    assert check_drdy(Drdy(189, 200), False).ok is None
    assert check_drdy(None, True).value == "no reading"


# -- whole boards ----------------------------------------------------------------------------


def test_good_board_passes():
    r = judge(items(fake_test()))
    assert r["verdict"] == "PASS" and r["problems"] == [] and failing(r) == {}
    assert r["channels"]["R2"]["parts"] == "U6 · J6"


def test_plugged_board_passes_with_and_without_plugs_mode():
    lines = fake_test(plugs=True)
    assert judge(items(lines), plugs=True)["verdict"] == "PASS"
    assert judge(items(lines))["verdict"] == "PASS"


def test_unplugged_board_fails_plugs_mode_on_every_channel():
    r = judge(items(fake_test()), plugs=True)
    assert r["verdict"] == "FAIL"
    assert set(failing(r)) == {(ch, "ain0") for ch in CHANNELS}


@pytest.mark.parametrize(
    "fault,where",
    [
        ("dead_u3", {("L3", "bus")}),
        ("cs_bridge", {("L2", "bus")}),
        ("r202_open", {("L2", "ain1"), ("L2", "ref")}),  # ref needs AIN1 off the rails
        ("ain0_gnd", {("R1", "ain0")}),
        ("ain0_ain1", {("R4", "ain0")}),
        ("noisy_u6", {("R2", "noise")}),
        ("no_drdy", {("board", "drdy")}),
        (
            "no_power",
            {(ch, "bus") for ch in CHANNELS} | {("board", "drdy"), ("board", "power")},
        ),
    ],
)
def test_each_fault_fails_only_where_it_is(fault, where):
    r = judge(items(fake_test(fault)))
    assert r["verdict"] == "FAIL"
    assert set(failing(r)) == where
    if fault == "no_power":  # one cause, listed once
        assert len(r["problems"]) == 1 and r["problems"][0].startswith("power: no ADC answers")
    else:
        assert len(r["problems"]) == len(where)


def test_every_simulated_fault_is_tested():
    assert set(FAULTS) == {
        "dead_u3",
        "cs_bridge",
        "r202_open",
        "ain0_gnd",
        "ain0_ain1",
        "noisy_u6",
        "no_drdy",
        "no_power",
    }


def test_miso_held_high_is_a_board_fault():
    lines = [x if not x.startswith("B,") else x[:5] + "FFFFFFFF" for x in fake_test()]
    r = judge(items(lines))
    assert failing(r)[("board", "miso")]["hint"].count("DRDY-DOUT") == 1
    assert len(r["problems"]) == 1 and r["problems"][0].startswith("miso: MISO held high")


def test_lost_lines_fail_rather_than_pass():
    lines = [x for x in fake_test() if not x.startswith("M,noise,L4")]
    r = judge(items(lines))
    assert set(failing(r)) == {("L4", "noise")}
    assert failing(r)[("L4", "noise")]["value"] == "no reading"


# -- one board after another -----------------------------------------------------------------


BEAT0, BEAT1 = f"W,0,{SKETCH_VERSION}", f"W,1,{SKETCH_VERSION}"


class Keys:
    """Stands in for the link to the sketch: records the keys sent."""

    def __init__(self):
        self.sent = []

    def send(self, key):
        self.sent.append(key)


def linked(tmp_path) -> Session:
    s = Session(None, tmp_path / "log.jsonl")
    s.sender = Keys()
    s.new_link()
    return s


def feed_lines(s: Session, lines):
    for line in lines:
        s.feed(parse_line(line))


def test_session_numbers_logs_and_keeps_the_result(tmp_path):
    log = tmp_path / "board-test.jsonl"
    s = Session(None, log)
    feed_lines(s, [f"H,board_test,{SKETCH_VERSION}", BEAT0] + fake_test())
    assert s.phase == "done" and s.result["n"] == 1 and s.result["verdict"] == "PASS"
    feed_lines(s, [BEAT1, "G", BEAT0] + fake_test("noisy_u6"))
    assert s.result["n"] == 2 and (s.passed, s.failed) == (1, 1)
    records = [json.loads(x) for x in log.read_text().splitlines()]
    assert [r["n"] for r in records] == [1, 2]
    assert records[1]["result"]["verdict"] == "FAIL"
    assert records[0]["raw"][0] == {"type": "Start", "mask": 0xFF, "forced": False}
    assert len(records[0]["raw"]) == 1 + 8 + 7 * 8 + 1  # P, B, M, D (F isn't kept)
    assert [h["n"] for h in s.history] == [2, 1]
    assert s.history[0]["why"].startswith("R2 noise")
    json.dumps(s.snapshot())  # the page gets it as JSON


def test_session_keeps_the_last_result_after_the_board_comes_off(tmp_path):
    s = Session(None, tmp_path / "log.jsonl")
    feed_lines(s, fake_test() + ["G"])
    assert s.phase == "waiting" and s.result["verdict"] == "PASS"


def test_numbering_continues_from_the_log(tmp_path):
    log = tmp_path / "log.jsonl"
    old = {"n": 41, "time": "2026-12-21T10:00:00", "result": {"verdict": "PASS", "problems": []}}
    log.write_text(json.dumps(old) + "\n" + '{"n": 42, "torn\n')
    s = Session(None, log)
    assert s.count == 41 and s.history[0]["n"] == 41
    feed_lines(s, fake_test())
    assert s.result["n"] == 42


def test_mcu_restart_mid_test_is_reported_and_not_logged(tmp_path):
    log = tmp_path / "log.jsonl"
    s = Session(None, log)
    feed_lines(s, fake_test()[:20] + [f"H,board_test,{SKETCH_VERSION}"])
    assert s.phase == "waiting" and "restarted" in s.message and s.result is None
    assert not log.exists()
    feed_lines(s, fake_test())  # the board is found again and tested
    assert s.result["n"] == 1 and s.message == ""


@pytest.mark.parametrize("beat", [f"W,0,{SKETCH_VERSION}", f"W,1,{SKETCH_VERSION}"])
def test_lost_finish_line_is_reported(tmp_path, beat):
    s = Session(None, tmp_path / "log.jsonl")
    feed_lines(s, fake_test()[:-1] + [beat])
    assert "cut short" in s.message and s.phase == "waiting" and s.result is None


def test_lost_gone_line_recovers_on_the_next_heartbeat(tmp_path):
    s = Session(None, tmp_path / "log.jsonl")
    feed_lines(s, fake_test() + [BEAT1])
    assert s.phase == "done"
    feed_lines(s, [BEAT0])
    assert s.phase == "waiting"


def test_board_already_on_when_the_link_comes_up_gets_tested(tmp_path):
    s = linked(tmp_path)
    feed_lines(s, [BEAT1, BEAT1])
    assert s.sender.sent == ["t"] and "already on" in s.message
    feed_lines(s, fake_test())
    assert s.result["n"] == 1 and s.message == ""


def test_empty_q_on_a_new_link_is_left_alone(tmp_path):
    s = linked(tmp_path)
    feed_lines(s, [BEAT0, BEAT1])  # a board found later is the sketch's to test
    assert s.sender.sent == [] and s.message == ""


def test_board_swapped_while_the_q_was_off_gets_tested(tmp_path):
    s = linked(tmp_path)
    feed_lines(s, fake_test() + [BEAT1])
    assert s.phase == "done" and s.result["n"] == 1
    s.new_link()  # the Q went off, a new board went on, the Q came back
    assert s.phase == "waiting" and s.result["n"] == 1
    feed_lines(s, [BEAT1])
    assert s.sender.sent == ["t"]


def test_link_lost_during_a_test(tmp_path):
    s = linked(tmp_path)
    feed_lines(s, fake_test()[:10])
    s.new_link()
    assert "dropped" in s.message and s.phase == "waiting" and s.result is None
    feed_lines(s, [BEAT1])
    assert s.sender.sent == ["t"] and "already on" in s.message
    assert not read_log(s.log_path)


def test_mcu_starting_while_listening_tests_by_itself(tmp_path):
    s = linked(tmp_path)
    feed_lines(s, [f"H,board_test,{SKETCH_VERSION}"] + fake_test() + [BEAT1])
    assert s.sender.sent == [] and s.result["n"] == 1


def test_old_sketch_is_found_from_its_heartbeat(tmp_path):
    s = linked(tmp_path)
    feed_lines(s, ["W,1"])  # version 1: no version in the heartbeat, and no H on a late link
    assert "version 1" in s.message and "--ssh" in s.message and s.sender.sent == []


def test_run_monitor_starts_each_link_afresh(tmp_path, monkeypatch):
    s = Session(None, tmp_path / "log.jsonl")
    feed_lines(s, fake_test() + [BEAT1])
    assert s.phase == "done"
    sent = []

    class Mon:
        def __init__(self):
            self.q = queue.Queue()
            self.q.put(parse_line(BEAT1))
            self.q.put(None)

        def send(self, key):
            sent.append(key)

        def close(self):
            pass

    class Stop(Exception):
        pass

    def stop(_seconds):
        raise Stop

    monkeypatch.setattr(board_test, "open_monitor", lambda host: Mon())
    monkeypatch.setattr(board_test.time, "sleep", stop)
    with pytest.raises(Stop):
        run_monitor(s, "q.local")
    assert sent == ["t"] and s.link == "offline" and s.sender is None


def test_wrong_sketch_version_is_reported(tmp_path):
    s = Session(None, tmp_path / "log.jsonl")
    feed_lines(s, ["H,board_test,0"])
    assert "flash bench/board_test again" in s.message


def test_link_state(tmp_path):
    s = Session(None, tmp_path / "log.jsonl")
    assert s.link == "connecting"
    s.feed(Other("ssh: connect to host open-fp.local port 22: Host is down"))
    assert s.link == "connecting" and "Host is down" in s.link_detail
    feed_lines(s, [BEAT0])
    assert s.link == "online" and s.link_detail == "" and s.last_heard > 0


def test_stray_results_outside_a_test_are_ignored(tmp_path):
    s = Session(None, tmp_path / "log.jsonl")
    feed_lines(s, ["B,L1,0EC44000", "F"])
    assert s.result is None and s.phase == "waiting"


def test_forced_test_is_logged_as_forced(tmp_path):
    log = tmp_path / "log.jsonl"
    s = Session(None, log)
    feed_lines(s, fake_test("no_power"))
    rec = json.loads(log.read_text())
    assert rec["forced"] is True and rec["result"]["verdict"] == "FAIL"


def test_state_is_replayed_to_a_new_page():
    hub = Hub(sticky=("state",))
    s = Session(hub, Path("/nonexistent/log.jsonl"))
    s.publish()
    q = hub.add()
    assert json.loads(q.get_nowait())["type"] == "state"


def test_default_hub_still_replays_readbacks_only():
    hub = Hub()
    hub.publish(json.dumps({"type": "state"}))
    hub.publish(json.dumps({"type": "readback", "ok": True, "regs": "0E C4 40 00"}))
    q = hub.add()
    assert json.loads(q.get_nowait())["type"] == "readback" and q.empty()


def test_simulator_forwards_test_now():
    sim = Simulator(Session(None, Path("/nonexistent/log.jsonl")))
    sim.send("x")
    assert not sim.forced.is_set()
    sim.send("t")
    assert sim.forced.is_set()


# -- the page --------------------------------------------------------------------------------


@pytest.fixture
def server():
    keys = Keys()
    srv = ThreadingHTTPServer(
        ("127.0.0.1", 0), make_handler(keys, Hub(sticky=("state",)), page=PAGE, keys=("t",))
    )
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", keys
    srv.shutdown()
    srv.server_close()


def test_page_and_test_now_button(server):
    url, keys = server
    with urllib.request.urlopen(url + "/") as r:
        assert "ADC board test" in r.read().decode()
    with urllib.request.urlopen(urllib.request.Request(url + "/key/t", method="POST")) as r:
        assert r.status == 204
    assert keys.sent == ["t"]
    with pytest.raises(urllib.error.HTTPError):
        urllib.request.urlopen(urllib.request.Request(url + "/key/x", method="POST"))
    assert keys.sent == ["t"]


class FakeSsh:
    calls: list = []

    def __init__(self, args, **_):
        FakeSsh.calls.append(args)
        self.stdout = iter(())
        self.stdin = None

    def terminate(self):
        pass


def test_board_test_reads_the_monitor_on_a_terminal(monkeypatch):
    FakeSsh.calls = []
    monkeypatch.setattr(single_cell.subprocess, "Popen", FakeSsh)
    open_monitor("q.local")
    args = FakeSsh.calls[-1]
    assert args[:2] == ["ssh", "-tt"] and "arduino@q.local" in args
    assert args[-1] == "stty -echo -icanon min 1 time 0; exec arduino-app-cli monitor"


def test_other_tools_keep_the_plain_monitor(monkeypatch):
    FakeSsh.calls = []
    monkeypatch.setattr(single_cell.subprocess, "Popen", FakeSsh)
    single_cell.Monitor("q.local")
    assert FakeSsh.calls[-1] == [
        "ssh",
        "-o",
        "BatchMode=yes",
        "arduino@q.local",
        "arduino-app-cli",
        "monitor",
    ]


def test_terminal_line_endings_parse():
    assert parse_line("W,0,2\r\r\n") == Beat(False, "2")
    assert parse_line("\r\n") is None
