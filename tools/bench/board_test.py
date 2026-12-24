#!/usr/bin/env python3
"""Pass/fail test for assembled ADC boards (rev B): plug a board onto the UNO Q, read the verdict.

    tools/bench/flash.sh bench/board_test --ssh       # once: the test sketch onto the Q's MCU
    .venv/bin/python tools/bench/board_test.py        # opens http://localhost:7072
    .venv/bin/python tools/bench/board_test.py --plugs     # a test plug in every JST (below)
    .venv/bin/python tools/bench/board_test.py --simulate  # no Q: fake boards, to try the page

Swap boards with the Q unplugged: power it off, take the old board off, put the new one on and
power it up. When the page's link to the Q comes back with a board on, it tests that board (the
sketch's own test at power-up is over before Linux is up to pass it on). Each test gets the next
number in bench/results/board-test.jsonl (one JSON line per test, with the raw readings). Write
the number on the board to find its record later. Test now retests whatever is on the Q.

Per channel (L1-L4, R1-R4 = U1-U8 and J1-J8):
  bus    the ADC reads back a register pattern only it was sent, on its own chip-select
  avdd   the 3V3 rail at the chip
  ref    REFP0/REFN0 reach 3V3/GND: AIN1 read against the internal reference and against them
  ain1   the 1.5k/1.5k divider holds AIN1 at half supply (0.1 % parts, so within 0.5 %)
  ain0   nothing shorts AIN0 (to GND, 3V3 or AIN1), found by pushing 50 uA into it and pulling
         10 uA out with the ADC's own current sources; with --plugs, the S path from the JST
  noise  inputs shorted inside the ADC at gain 128: low noise, small offset, not stuck
and per board, L1's DRDY reaches D2 at about 1000 pulses a second.

With nothing plugged in, S floats, so the JST pins and the S path aren't tested. A test plug
covers them: a JST-XH 3-pin housing with 1 kΩ from pin 1 (E+) to pin 3 (S) and 2.2 kΩ from
pin 3 to pin 2 (E-). S then sits at 0.69 of the supply, which no short on the board can fake.
A load cell can't stand in for it: balanced, it reads the same as AIN0 shorted to AIN1.

Run the Q from its own USB-C supply: on a Mac's USB port it reboot-looped with a board on. And
don't hot-plug: a board's ~90 uF of decoupling dips the Q's 3V3 as it goes on, which reset the
whole Q, Linux included, on the first batch (2026-12-21), on its own supply as well. The sketch
still notices a board put on a running Q a second later, and tests it.
"""

from __future__ import annotations

import argparse
import functools
import json
import random
import signal
import sys
import threading
import time
import webbrowser
from dataclasses import asdict, dataclass
from datetime import datetime
from http.server import ThreadingHTTPServer
from pathlib import Path

from live_view import Hub, make_handler
from multi_cell import (
    AVDD_RANGE_MV,
    CHANNELS,
    CS_PIN,
    MAX_REF_ERROR_MV,
    STUCK_REPEAT_FRACTION,
)
from single_cell import Monitor

ROOT = Path(__file__).resolve().parents[2]
SKETCH_VERSION = "2"

FS = 1 << 23  # codes at positive full scale
SAT = 8_388_000  # at or above this a reading is pinned at full scale
INT_REF_MV = 2048.0
AIN1_TOL = 0.005  # of supply
OPEN_UP_MIN = 0.60  # open AIN0, 50 uA in: charged most of the way up to AVDD
OPEN_SINK_MIN = 0.30  # open AIN0, sink on: AIN1 (half supply) minus an AIN0 pulled near AVSS
SHORT_TOL = 0.03  # of supply
PLUG_RATIO = 2.2 / 3.2  # the test plug: 1k pin 1 to pin 3, 2.2k pin 3 to pin 2
PLUG_TOL = 0.03  # 5 % resistors
PLUG_STIFF = 0.03  # 50 uA moves a plugged AIN0 by ~0.012 of supply; an open one far more
MAX_NOISE = 3_000  # counts std, inputs shorted at gain 128 (a few hundred expected)
MAX_OFFSET = 50_000  # counts, ~150 uV at gain 128
DRDY_HZ = (850.0, 1100.0)  # rev A ran at ~945
HISTORY = 12  # boards listed on the page

# Where each chip-select lands on the shield headers (hardware/pcb/adc-board/scripts/design.py).
HEADER_PIN = {
    "D2": "J11 pin 3",
    "D3": "J11 pin 4",
    "D4": "J11 pin 5",
    "D5": "J11 pin 6",
    "D6": "J11 pin 7",
    "D7": "J11 pin 8",
    "D8": "J12 pin 1",
    "D9": "J12 pin 2",
    "A2": "J10 pin 3",
}


def parts(ch: str) -> dict[str, str]:
    """Reference designators of one channel's parts (design.py numbers them by channel order)."""
    k = CHANNELS.index(ch) + 1
    return {
        "u": f"U{k}",
        "j": f"J{k}",
        "ra": f"R{k}01",  # 1.5k, 3V3 to the divider
        "rb": f"R{k}02",  # 1.5k, divider to GND
        "rs0": f"R{k}03",  # 100R, S to AIN0
        "rs1": f"R{k}04",  # 100R, divider to AIN1
        "cavdd": f"C{k}01",
        "cdvdd": f"C{k}02",
        "cref": f"C{k}03",
        "cdiff": f"C{k}04",  # 10n, AIN0 to AIN1
        "ccm0": f"C{k}05",  # 1n, AIN0 to GND
        "ccm1": f"C{k}06",  # 1n, AIN1 to GND
        "cbulk": f"C{k}07",
    }


def pattern(i: int) -> int:
    """The register pattern only channel i is sent (as the sketch's pattern()), as 0xR0R1R2R3."""
    return (((i << 4) | 0x0E) << 24) | (0xC4 << 16) | (0x40 << 8)


# -- sketch output ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Hello:
    version: str


@dataclass(frozen=True)
class Beat:
    on: bool  # a board is on (tested, not yet taken off)
    version: str = SKETCH_VERSION  # of the sketch; version 1 didn't send it


@dataclass(frozen=True)
class Start:
    mask: int  # bit i: channel i answered the probe
    forced: bool  # started with 't', not by a board turning up


@dataclass(frozen=True)
class Readback:
    ch: str
    value: int  # the four registers as 0xR0R1R2R3


@dataclass(frozen=True)
class Meas:
    what: str  # one of MEASURES
    ch: str
    ok: bool  # the ADC read back the measurement's setup
    n: int
    mean: int
    std: int
    vmin: int
    vmax: int
    rep: int  # reads equal to the read before


@dataclass(frozen=True)
class Drdy:
    pulses: int
    ms: int


@dataclass(frozen=True)
class Finished:
    pass


@dataclass(frozen=True)
class Gone:
    pass


@dataclass(frozen=True)
class Other:
    text: str  # not the sketch's: ssh errors, monitor banners, another sketch's output


MEASURES = ("avdd", "ain1i", "ain1", "ain0", "up", "sink", "noise")


def parse_line(line: str):  # pylint: disable=too-many-return-statements
    """One line from the monitor -> an item above, or None for a blank line."""
    text = line.strip()
    if not text:
        return None
    p = text.split(",")
    try:
        if p[0] == "H" and len(p) == 3 and p[1] == "board_test":
            return Hello(p[2])
        if p[0] == "W" and len(p) in (2, 3) and p[1] in ("0", "1"):
            return Beat(p[1] == "1", p[2] if len(p) == 3 else "1")
        if p[0] == "P" and len(p) == 3:
            return Start(int(p[1], 16), p[2] == "1")
        if p[0] == "B" and len(p) == 3 and p[1] in CHANNELS and len(p[2]) == 8:
            return Readback(p[1], int(p[2], 16))
        if p[0] == "M" and len(p) == 10 and p[1] in MEASURES and p[2] in CHANNELS:
            n, mean, std, vmin, vmax, rep = (int(v) for v in p[4:])
            return Meas(p[1], p[2], p[3] == "1", n, mean, std, vmin, vmax, rep)
        if p[0] == "D" and len(p) == 3:
            return Drdy(int(p[1]), int(p[2]))
        if p == ["F"]:
            return Finished()
        if p == ["G"]:
            return Gone()
    except ValueError:
        pass
    return Other(text)


# -- judging ---------------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    ok: bool | None  # None: not tested
    value: str  # what it read
    hint: str = ""  # where to look when it fails


def _missing(name: str) -> Check:
    return Check(name, False, "no reading", "a line from the Q was lost: test again")


def _rejected(name: str, u: str) -> Check:
    return Check(
        name,
        False,
        "setup not taken",
        f"{u} didn't read back this measurement's settings: test again; "
        f"if it repeats, look at {u}'s SPI joints (pins 1, 2, 15, 16)",
    )


def _usable(name: str, m: Meas | None, u: str) -> Check | None:
    """A failed Check if the measurement can't be used, else None."""
    if m is None:
        return _missing(name)
    if not m.ok or m.n == 0:
        return _rejected(name, u)
    return None


def check_bus(ch: str, value: int | None) -> Check:
    i = CHANNELS.index(ch)
    u, pin = parts(ch)["u"], CS_PIN[ch]
    if value is None:
        return _missing("bus")
    if value == pattern(i):
        return Check("bus", True, f"{value:08X}")
    others = [o for o in CHANNELS if o != ch and pattern(CHANNELS.index(o)) == value]
    if others:
        o = others[0]
        return Check(
            "bus",
            False,
            f"{o}'s pattern",
            f"{ch} answers with {o}'s registers: CS {pin} and {CS_PIN[o]} are bridged "
            f"({u} pin 2, {HEADER_PIN[pin]}, {HEADER_PIN[CS_PIN[o]]})",
        )
    if value == 0:
        return Check(
            "bus",
            False,
            "no answer",
            f"{u} doesn't answer on CS {pin}: {u} pins 1, 2, 13, 15, 16 "
            f"(SCLK, CS, DVDD, DOUT, DIN) and {HEADER_PIN[pin]}",
        )
    return Check(
        "bus",
        False,
        f"{value:08X}",
        f"{u} read back {value:08X}, not {pattern(i):08X}: two chips driving MISO "
        f"(another CS stuck low?) or a weak SCLK, DIN or DOUT joint on {u}",
    )


def avdd_mv(m: Meas) -> float:
    return 4 * m.mean * INT_REF_MV / FS


def check_avdd(ch: str, m: Meas | None) -> Check:
    p = parts(ch)
    bad = _usable("avdd", m, p["u"])
    if bad:
        return bad
    mv = avdd_mv(m)
    lo, hi = AVDD_RANGE_MV
    if lo <= mv <= hi:
        return Check("avdd", True, f"{mv / 1000:.3f} V")
    return Check(
        "avdd",
        False,
        f"{mv / 1000:.3f} V",
        f"expect {lo / 1000:.2f}-{hi / 1000:.2f} V: {p['u']} pins 12 (AVDD) and 5 (AVSS), "
        f"{p['cavdd']}; if every channel is off, J9 pin 4 (3V3) and pins 6-7 (GND)",
    )


def check_ref(ch: str, ain1i: Meas | None, ain1: Meas | None, avdd: Meas | None) -> Check:
    """REFP0-REFN0 = AIN1 in volts (internal reference) / AIN1 as a fraction of the reference.

    The ADS1220's supply monitor always uses its internal reference, so it can't measure the
    external one; any steady input read both ways can.
    """
    p = parts(ch)
    for name, m in (("ain1i", ain1i), ("ain1", ain1), ("avdd", avdd)):
        bad = _usable(name, m, p["u"])
        if bad:
            return Check("ref", False, bad.value, bad.hint)
    hint = f"{p['u']} pins 9 (REFP0, to 3V3) and 8 (REFN0, to GND), {p['cref']}"
    a1_mv = ain1i.mean * INT_REF_MV / FS
    if ain1i.mean >= SAT or a1_mv < 100:
        return Check("ref", None, "not tested", "needs AIN1 off the rails (see ain1)")
    if ain1.mean <= 0 or ain1.mean >= SAT:
        return Check("ref", False, "no reference", hint)
    vref = a1_mv / (ain1.mean / FS)
    supply = avdd_mv(avdd)
    if abs(vref - supply) <= MAX_REF_ERROR_MV:
        return Check("ref", True, f"{vref / 1000:.3f} V")
    return Check("ref", False, f"{vref / 1000:.3f} V", f"expect the same as AVDD: {hint}")


def check_ain1(ch: str, m: Meas | None) -> Check:
    p = parts(ch)
    bad = _usable("ain1", m, p["u"])
    if bad:
        return bad
    r = m.mean / FS
    value = f"{r:.4f}"
    if abs(r - 0.5) <= AIN1_TOL:
        return Check("ain1", True, value)
    if r > 0.9:
        hint = f"pulled up to 3V3: {p['rb']} (1.5k to GND) open or missing"
    elif r < 0.1:
        hint = (
            f"pulled to GND: {p['ra']} (1.5k from 3V3) open or missing, or AIN1 shorted "
            f"({p['ccm1']}, {p['u']} pin 10)"
        )
    else:
        hint = (
            f"expect 0.5000: a wrong value in {p['ra']}/{p['rb']} (both 1.5k 0.1 %), "
            f"or {p['rs1']} (100R) open"
        )
    return Check("ain1", False, value, hint)


def classify_ain0(ain0: Meas, up: Meas, sink: Meas, plug_ratio: float = PLUG_RATIO) -> str:
    """plug | open | gnd | avdd | ain1 | odd, from AIN0 with no test current, 50 uA pushed in
    (up), and 10 uA pulled out (sink, read as AIN1 - AIN0)."""
    a0, u, k = ain0.mean / FS, up.mean / FS, sink.mean / FS
    if abs(a0 - plug_ratio) <= PLUG_TOL and abs(u - a0) <= PLUG_STIFF:
        return "plug"
    if u >= OPEN_UP_MIN and k >= OPEN_SINK_MIN:
        return "open"
    if u <= SHORT_TOL:
        return "gnd"
    if k <= -OPEN_SINK_MIN:
        return "avdd"
    if abs(u - 0.5) <= SHORT_TOL and abs(k) <= SHORT_TOL:
        return "ain1"
    return "odd"


def check_ain0(
    ch: str,
    ain0: Meas | None,
    up: Meas | None,
    sink: Meas | None,
    *,
    plugs: bool = False,
    plug_ratio: float = PLUG_RATIO,
) -> Check:
    p = parts(ch)
    u, j = p["u"], p["j"]
    for name, m in (("ain0", ain0), ("up", up), ("sink", sink)):
        bad = _usable(name, m, u)
        if bad:
            return Check("ain0", False, bad.value, bad.hint)
    kind = classify_ain0(ain0, up, sink, plug_ratio)
    plug_pins = f", or {j} pin 1 (E+) / pin 2 (E-) open" if plugs else ""
    if kind == "plug":
        return Check("ain0", True, f"plug {ain0.mean / FS:.3f}")
    if kind == "open":
        if not plugs:
            return Check("ain0", True, "open, no plug")
        return Check(
            "ain0",
            False,
            "no plug signal",
            f"the plug isn't seated in {j}, or the S path is open ({j} pin 3, {p['rs0']}, "
            f"{u} pin 11)",
        )
    hints = {
        "gnd": (
            "held at GND",
            f"{p['ccm0']} shorted, or {u} pin 11 bridged to ground{plug_pins}",
        ),
        "avdd": (
            "held at 3V3",
            f"{u} pins 11-12 bridged, or {j} pin 3 bridged to pin 1{plug_pins}",
        ),
        "ain1": (
            "sits at AIN1",
            f"{u} pins 10-11 bridged or {p['cdiff']} shorted, or a load cell is plugged into "
            f"{j} (a balanced cell reads the same; unplug it)",
        ),
    }
    value, hint = hints.get(
        kind,
        (
            f"{ain0.mean / FS:.3f} of supply",
            f"with the test currents it reads {up.mean / FS:.3f} / {sink.mean / FS:+.3f}: "
            f"something loads AIN0 ({p['rs0']}, {p['cdiff']}, {p['ccm0']}, {u} pin 11, "
            f"{j} pin 3)",
        ),
    )
    return Check("ain0", False, value, hint)


def check_noise(ch: str, m: Meas | None) -> Check:
    p = parts(ch)
    bad = _usable("noise", m, p["u"])
    if bad:
        return bad
    value = f"std {m.std}, offset {m.mean:+d}"
    if abs(m.mean) >= SAT:
        return Check(
            "noise", False, "saturated", f"{p['u']} reads full scale with its inputs shorted"
        )
    if m.rep >= STUCK_REPEAT_FRACTION * m.n:
        return Check(
            "noise",
            False,
            f"stuck ({m.rep}/{m.n} repeats)",
            f"{p['u']} isn't converting: pin 3 (CLK) must be grounded; its DVDD/DGND pins",
        )
    if m.std > MAX_NOISE:
        return Check(
            "noise",
            False,
            value,
            f"expect std under {MAX_NOISE}: decoupling {p['cavdd']}, {p['cdvdd']}, {p['cbulk']} "
            f"and {p['u']} pins 12-13",
        )
    if abs(m.mean) > MAX_OFFSET:
        return Check(
            "noise", False, value, f"expect an offset under {MAX_OFFSET:,}: {p['u']} itself"
        )
    return Check("noise", True, value)


def check_drdy(d: Drdy | None, l1_answers: bool) -> Check:
    if not l1_answers:
        return Check("drdy", None, "not tested", "needs L1 (U1) on the bus")
    if d is None or d.ms <= 0:
        return _missing("drdy")
    hz = d.pulses * 1000 / d.ms
    lo, hi = DRDY_HZ
    if lo <= hz <= hi:
        return Check("drdy", True, f"{hz:.0f} Hz")
    return Check(
        "drdy",
        False,
        f"{hz:.0f} Hz",
        f"expect ~1000 pulses a second from L1: U1 pin 14 (DRDY) and {HEADER_PIN['D2']} (D2)",
    )


def judge(items, plugs: bool = False, plug_ratio: float = PLUG_RATIO) -> dict:
    """One test's items (Start to Finished) -> the verdict, per-channel checks and board checks."""
    readbacks = {i.ch: i.value for i in items if isinstance(i, Readback)}
    meas = {(i.what, i.ch): i for i in items if isinstance(i, Meas)}
    drdy = next((i for i in items if isinstance(i, Drdy)), None)
    channels = {}
    for ch in CHANNELS:
        p = parts(ch)
        bus = check_bus(ch, readbacks.get(ch))
        if bus.ok:
            m = {w: meas.get((w, ch)) for w in MEASURES}
            checks = [
                bus,
                check_avdd(ch, m["avdd"]),
                check_ref(ch, m["ain1i"], m["ain1"], m["avdd"]),
                check_ain1(ch, m["ain1"]),
                check_ain0(ch, m["ain0"], m["up"], m["sink"], plugs=plugs, plug_ratio=plug_ratio),
                check_noise(ch, m["noise"]),
            ]
        else:
            checks = [bus]
        channels[ch] = {
            "parts": f"{p['u']} · {p['j']}",
            "ok": all(c.ok for c in checks),
            "checks": [asdict(c) for c in checks],
        }
    board = [check_drdy(drdy, readbacks.get("L1") == pattern(0))]
    values = {readbacks.get(ch, 0) for ch in CHANNELS}
    if values == {0}:
        board.append(
            Check(
                "power",
                False,
                "no ADC answers",
                "J9 pin 4 (3V3) and pins 6-7 (GND), J12 pins 4-6 (D11-D13), R1 (33R on SCLK)",
            )
        )
    elif values == {0xFFFFFFFF}:
        board.append(
            Check(
                "miso",
                False,
                "MISO held high",
                "something drives MISO all the time: a pin 14-15 (DRDY-DOUT) bridge on one of "
                "U1-U8 (only U1's DRDY is wired), or MISO shorted to 3V3",
            )
        )
    whole = [c for c in board if c.name in ("power", "miso")]
    if whole:  # one cause for every channel: say that, not eight "no answer"s
        problems = [f"{c.name}: {c.value} ({c.hint})" for c in whole]
    else:
        problems = [
            f"{ch} {c['name']}: {c['value']}" + (f" ({c['hint']})" if c["hint"] else "")
            for ch, info in channels.items()
            for c in info["checks"]
            if c["ok"] is not True
        ]
        problems += [f"{c.name}: {c.value} ({c.hint})" for c in board if c.ok is not True]
    ok = all(info["ok"] for info in channels.values()) and all(c.ok for c in board)
    return {
        "verdict": "PASS" if ok else "FAIL",
        "channels": channels,
        "board": [asdict(c) for c in board],
        "problems": problems,
    }


# -- one test after another ------------------------------------------------------------------


def item_record(item) -> dict:
    return {"type": type(item).__name__, **asdict(item)}


def read_log(path: Path) -> list[dict]:
    if not path.exists():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue  # a torn line from an interrupted write
    return out


def brief(record: dict) -> dict:
    problems = record["result"]["problems"]
    return {
        "n": record["n"],
        "time": record["time"][11:19],
        "verdict": record["result"]["verdict"],
        "why": problems[0] + (f" (+{len(problems) - 1} more)" if len(problems) > 1 else "")
        if problems
        else "",
    }


class Session:
    """Turns the sketch's lines into numbered, logged board results and the page's state."""

    def __init__(self, hub, log_path: Path, plugs: bool = False, plug_ratio: float = PLUG_RATIO):
        self.hub = hub
        self.log_path = log_path
        self.plugs = plugs
        self.plug_ratio = plug_ratio
        past = read_log(log_path)
        self.count = max((r.get("n", 0) for r in past), default=0)
        self.history = [brief(r) for r in past[-HISTORY:]][::-1]
        self.passed = self.failed = 0  # this run
        self.link, self.link_detail = "connecting", ""
        self.phase = "waiting"  # waiting | testing | done (board still on)
        self.items: list = []
        self.result: dict | None = None
        self.message = ""
        self.last_heard = 0.0
        self.sender = None  # whatever reaches the sketch: the live Monitor or the simulator
        self.fresh = True  # nothing heard yet on this link
        self._want_test = False
        self._lock = threading.Lock()

    def send(self, key: str):
        sender = self.sender
        if sender is not None:
            sender.send(key)

    def set_link(self, link: str, detail: str = ""):
        with self._lock:
            self.link = link
            if detail:
                self.link_detail = detail
        self.publish()

    def new_link(self):
        """A new ssh link to the Q. The board on it may have changed while we couldn't see (the
        Q was off for a swap), and a test it ran meanwhile went to nobody: start over."""
        with self._lock:
            if self.phase == "testing":
                self.message = "The link to the Q dropped during the test."
            self.phase, self.items, self.fresh = "waiting", [], True
        self.publish()

    def feed(self, item):
        if item is None:
            return
        with self._lock:
            self._feed(item)
            want, self._want_test = self._want_test, False
        if want:
            self.send("t")
        self.publish()

    def _feed(self, item):
        if isinstance(item, Other):
            self.link_detail = item.text
            return
        self.link, self.link_detail, self.last_heard = "online", "", time.time()
        fresh, self.fresh = self.fresh, False
        if isinstance(item, Hello):
            self._hello(item)
        elif isinstance(item, Start):
            self.phase, self.items, self.message = "testing", [item], ""
        elif isinstance(item, (Readback, Meas, Drdy)):
            if self.phase == "testing":
                self.items.append(item)
        elif isinstance(item, Finished):
            if self.phase == "testing":
                self._finish()
        elif isinstance(item, (Gone, Beat)):
            if self.phase == "testing":  # the sketch moved on, so F was lost
                self.message = (
                    "The test was cut short (lines lost?). Take the board off and put it on "
                    "again, or press Test now."
                )
                self.phase = "waiting"
            elif isinstance(item, Gone) or not item.on:
                self.phase = "waiting"
            if fresh and isinstance(item, Beat):
                self._first_beat(item)

    def _first_beat(self, item: Beat):
        """The first line on a new link is a heartbeat: the sketch was already running."""
        if item.version != SKETCH_VERSION:
            self.message = self._wrong_version(item.version)
        elif item.on and self.phase == "waiting":
            # It tested this board before we were listening (at power-up, before Linux was up).
            self.message = "A board was already on the Q when the link came up: testing it."
            self._want_test = True

    @staticmethod
    def _wrong_version(version: str) -> str:
        return (
            f"The Q runs board_test version {version}, this tool expects {SKETCH_VERSION}: "
            "flash bench/board_test again (tools/bench/flash.sh bench/board_test --ssh)."
        )

    def _hello(self, item: Hello):
        if item.version != SKETCH_VERSION:
            self.message = self._wrong_version(item.version)
        elif self.phase == "testing":
            self.message = (
                "The Q's MCU restarted during the test (a 3V3 dip as the board went on?). "
                "It will test the board again."
            )
        else:
            self.message = ""
        self.phase, self.items = "waiting", []

    def _finish(self):
        result = judge(self.items, self.plugs, self.plug_ratio)
        start = self.items[0]
        self.count += 1
        record = {
            "n": self.count,
            "time": datetime.now().isoformat(timespec="seconds"),
            "forced": start.forced,
            "plugs": self.plugs,
            "result": result,
            "raw": [item_record(i) for i in self.items],
        }
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record) + "\n")
        self.result = {"n": self.count, **result}
        self.history = ([brief(record)] + self.history)[:HISTORY]
        if result["verdict"] == "PASS":
            self.passed += 1
        else:
            self.failed += 1
        self.phase, self.items = "done", []

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "link": self.link,
                "link_detail": self.link_detail,
                "last_heard": self.last_heard,
                "phase": self.phase,
                "next": self.count + 1,
                "result": self.result,
                "history": self.history,
                "passed": self.passed,
                "failed": self.failed,
                "logged": self.count,
                "message": self.message,
                "plugs": self.plugs,
                "log": str(self.log_path),
            }

    def publish(self):
        if self.hub is not None:
            self.hub.publish(json.dumps({"type": "state", **self.snapshot()}))


def open_monitor(host: str) -> Monitor:
    # On a terminal: the sketch's few short lines would otherwise sit in the Q's output buffer.
    return Monitor(host, parse=parse_line, tty=True)


def run_monitor(session: Session, host: str, retry_s: float = 3.0):
    """Feed the session from the Q, reconnecting whenever the ssh monitor drops."""
    while True:
        session.set_link("connecting", f"ssh arduino@{host} arduino-app-cli monitor")
        mon = open_monitor(host)
        session.sender = mon
        session.new_link()
        while (item := mon.q.get()) is not None:
            session.feed(item)
        mon.close()
        session.sender = None
        session.set_link("offline")
        time.sleep(retry_s)


# -- simulated boards ------------------------------------------------------------------------


def _m(what: str, ch: str, mean: int, *, std: int = 3, ok: bool = True, rep: int = 0) -> str:
    if not ok:
        return f"M,{what},{ch},0,0,0,0,0,0,0"
    return f"M,{what},{ch},1,40,{mean},{std},{mean - 3 * std},{mean + 3 * std},{rep}"


FAULTS = {  # a fault -> what it does to the sketch's lines
    "dead_u3": "L3 doesn't answer",
    "cs_bridge": "L2's CS bridged to L3's",
    "r202_open": "L2's divider has no bottom resistor",
    "ain0_gnd": "R1's AIN0 shorted to GND",
    "ain0_ain1": "R4's AIN0 bridged to AIN1",
    "noisy_u6": "R2 noisy",
    "no_drdy": "L1's DRDY not connected",
    "no_power": "nothing answers (forced test)",
}


def fake_test(fault: str | None = None, plugs: bool = False, rng: random.Random | None = None):
    """The sketch's lines for one board, good or with one fault (for --simulate and the tests)."""
    rng = rng or random.Random(0)
    j = rng.randint
    dead = {"dead_u3": {"L3"}, "no_power": set(CHANNELS)}.get(fault, set())
    mask = sum(1 << i for i, ch in enumerate(CHANNELS) if ch not in dead)
    lines = [f"P,{mask:02X},{1 if fault == 'no_power' else 0}"]
    for i, ch in enumerate(CHANNELS):
        value = 0 if ch in dead else pattern(i)
        if fault == "cs_bridge" and ch == "L2":
            value = pattern(CHANNELS.index("L3"))
        lines.append(f"B,{ch},{value:08X}")
    for ch in CHANNELS:
        ok = ch not in dead
        supply = 3300 + j(0, 30)
        a0, up, sink = j(0, FS // 2), FS - j(500_000, 1_500_000), FS // 2 + j(20_000, 40_000)
        if plugs:
            a0 = int(FS * PLUG_RATIO) + j(-20_000, 20_000)
            up, sink = a0 + 100_000, FS // 2 - a0 + 20_000
        if fault == "ain0_gnd" and ch == "R1":
            a0, up, sink = j(0, 2000), 3_000, FS // 2
        if fault == "ain0_ain1" and ch == "R4":
            a0, up, sink = FS // 2, FS // 2 + 100_000, 20_000
        ain1 = FS - 1 if fault == "r202_open" and ch == "L2" else FS // 2 + j(-3000, 3000)
        std = 9_000 if fault == "noisy_u6" and ch == "R2" else j(250, 700)
        lines += [
            _m("avdd", ch, round(supply / 4 * FS / INT_REF_MV), ok=ok),
            _m("ain1i", ch, round(min(ain1 * supply / INT_REF_MV, SAT)), ok=ok),
            _m("ain1", ch, ain1, ok=ok),
            _m("ain0", ch, a0, std=4000, ok=ok),
            _m("up", ch, up, ok=ok),
            _m("sink", ch, sink, ok=ok),
            _m("noise", ch, j(-3000, 3000), std=std, ok=ok),
        ]
    pulses = 0 if fault in ("no_drdy", "no_power") or "L1" in dead else 189
    return lines + [f"D,{pulses},200", "F"]


class Simulator:
    """Stands in for the Q: boards go on, get tested and come off, now and then with a fault."""

    def __init__(self, session: Session, rng: random.Random | None = None):
        self.session = session
        self.rng = rng or random.Random()
        self.forced = threading.Event()

    def send(self, key: str):
        if key == "t":
            self.forced.set()

    def _say(self, line: str):
        self.session.feed(parse_line(line))

    def run(self):
        self.session.sender = self
        self._say(f"H,board_test,{SKETCH_VERSION}")
        while True:
            for _ in range(2):  # a few seconds with nothing on, unless 't'
                self._say(f"W,0,{SKETCH_VERSION}")
                if self.forced.wait(2.0):
                    break
            forced = self.forced.is_set()
            self.forced.clear()
            fault = "no_power" if forced else None
            if not forced and self.rng.random() < 0.35:
                fault = self.rng.choice([f for f in FAULTS if f != "no_power"])
            lines = fake_test(fault, self.session.plugs, self.rng)
            self._say(lines[0])
            time.sleep(1.0)  # the sketch measures before it reports
            for line in lines[1:]:
                self._say(line)
            for _ in range(2):  # the board stays on while you read the verdict
                time.sleep(2.0)
                self._say(f"W,1,{SKETCH_VERSION}")
            self._say("G")


# -- the page --------------------------------------------------------------------------------


PAGE = (Path(__file__).with_name("board_test.html")).read_text(encoding="utf-8")


def main() -> int:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--host", default="open-fp.local", help="the UNO Q")
    ap.add_argument("--port", type=int, default=7072)
    ap.add_argument("--plugs", action="store_true", help="expect a test plug in every JST")
    ap.add_argument(
        "--plug-ratio",
        type=float,
        default=PLUG_RATIO,
        help=f"S over supply with a test plug in (default {PLUG_RATIO:.4f}: 1k over 2.2k)",
    )
    ap.add_argument("--log", help="results file (default bench/results/board-test.jsonl)")
    ap.add_argument("--simulate", action="store_true", help="fake boards, no Q needed")
    ap.add_argument("--no-open", action="store_true", help="don't open a browser")
    args = ap.parse_args()

    name = "board-test-simulated.jsonl" if args.simulate else "board-test.jsonl"
    log = Path(args.log) if args.log else ROOT / "bench" / "results" / name
    hub = Hub(sticky=("state",))
    session = Session(hub, log, args.plugs, args.plug_ratio)
    # On SIGTERM (e.g. pkill), exit through the normal path so the ssh monitor is closed too.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if args.simulate:
        target = Simulator(session).run
    else:
        target = functools.partial(run_monitor, session, args.host)
    threading.Thread(target=target, daemon=True).start()
    session.publish()
    server = ThreadingHTTPServer(
        ("127.0.0.1", args.port), make_handler(session, hub, page=PAGE, keys=("t",))
    )
    url = f"http://localhost:{args.port}"
    print(f"ADC board test: {url}  (log: {log}; Ctrl-C to stop)")
    if not args.no_open:
        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        sender = session.sender
        if isinstance(sender, Monitor):
            sender.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
