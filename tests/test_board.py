"""BoardLink: the glue main.py runs on the UNO Q, with a fake Bridge and WebUI."""
import json
import struct

import numpy as np
import pytest

from open_fp.app import Core
from open_fp.board import INBOX_MAX, MCU_STATUS_PERIOD_S, BoardLink, seed_config
from open_fp.calibration import Calibration, save_calibration
from open_fp.config import Config, load_config
from open_fp.protocol import HEADER, MAGIC, VERSION, decode_batch, encode_batch
from synth import RATE_HZ, Scenario, generate, to_batches

CAL = Calibration(tares=[100.0 * i for i in range(8)], gains=[4.5e-4] * 8, created="2026-12-30T00:00:00")


class FakeBridge:
    def __init__(self, status='{"cfg":[1,1,1,1,1,1,1,1],"seq":0,"missed":0}'):
        self.provided, self.calls, self.status = {}, [], status

    def provide(self, name, fn):
        self.provided[name] = fn

    def call(self, name, *args, timeout=None):
        self.calls.append(name)
        if isinstance(self.status, Exception):
            raise self.status
        return self.status if name == "fp_status" else True


class FakeUI:
    def __init__(self):
        self.sent = []

    def send_message(self, event, data):
        json.dumps(data)  # the WebUI brick sends it as JSON
        self.sent.append((event, data))

    def events(self, kind):
        return [d for k, d in self.sent if k == kind]


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


@pytest.fixture
def env(tmp_path):
    save_calibration(CAL, tmp_path / "calibration.json")
    clock = Clock()
    core = Core(tmp_path, monotonic_fn=clock)
    bridge, ui = FakeBridge(), FakeUI()
    link = BoardLink(core, ui, bridge, monotonic_fn=clock)
    link.attach()
    return link, core, bridge, ui, clock


def mcu_pack(b) -> bytes:
    """The firmware's packing (app/sketch/sketch.ino senderMain), written out field by field."""
    head = struct.pack("<HBBIIHBB", MAGIC, VERSION, b.n, b.seq, b.t_first_us, b.period_us, b.flags, 0)
    return head + b"".join(struct.pack("<8i", *row) for row in b.counts.tolist())


def stream(link, clock, counts, seq0=0):
    for b in to_batches(counts, seq0=seq0):
        clock.t += b.n / RATE_HZ
        link.bridge.provided["fp_frames"](mcu_pack(b))
        link.step(wait_s=0)


def test_firmware_packing_matches_protocol():
    counts = np.arange(80, dtype=np.int32).reshape(10, 8) - 40
    b = to_batches(counts, seq0=7, t0_us=123456)[0]
    raw = mcu_pack(b)
    assert len(raw) == HEADER.size + 320 == 336
    assert raw == encode_batch(b)
    got = decode_batch(raw)
    assert (got.seq, got.t_first_us, got.n) == (7, 123456, 10)
    np.testing.assert_array_equal(got.counts, counts)


def test_frames_reach_core_and_ui(env):
    link, core, _, ui, clock = env
    data = generate([Scenario("stance", 2.0)], core.cfg, cal=CAL, seed=1)
    stream(link, clock, data.counts)
    assert core.pipe.stats.frames == len(data.counts)
    assert core.pipe.stats.decode_errors == 0
    assert ui.events("live") and ui.events("status")


def test_no_live_message_without_new_frames(env):
    link, _, _, ui, clock = env
    clock.t += 1.0
    link.step(wait_s=0)
    assert not ui.events("live")


def test_full_inbox_counts_drops(env):
    link, core, _, _, _ = env
    for _ in range(INBOX_MAX + 5):
        link.on_frames(b"x")
    assert core.pipe.stats.dropped == 5


def test_bad_payload_is_counted_not_raised(env):
    link, core, _, _, _ = env
    link.on_frames(b"\x00" * 20)
    link.step(wait_s=0)
    assert core.pipe.stats.decode_errors == 1


def test_mcu_status_polled_into_core_status(env):
    link, core, bridge, _, clock = env
    link.step(wait_s=0)
    assert core.status()["mcu"]["cfg"] == [1] * 8
    n = bridge.calls.count("fp_status")
    clock.t += MCU_STATUS_PERIOD_S / 2
    link.step(wait_s=0)
    assert bridge.calls.count("fp_status") == n
    clock.t += MCU_STATUS_PERIOD_S
    link.step(wait_s=0)
    assert bridge.calls.count("fp_status") == n + 1


def test_mcu_status_failure_keeps_running(env):
    link, core, bridge, _, _ = env
    bridge.status = TimeoutError("router busy")
    link.step(wait_s=0)
    assert link.mcu_errors == 1 and core.status()["mcu"] is None


def test_swing_captured_through_the_link(env):
    link, core, _, ui, clock = env
    data = generate([Scenario("step_on"), Scenario("swing"), Scenario("stance", 2.0)],
                    core.cfg, cal=CAL, seed=1)
    stream(link, clock, data.counts)
    assert len(ui.events("swing")) == 1
    assert len(core.swings()) == 1


def test_reconfigure_calls_mcu(env):
    link, _, bridge, _, _ = env
    assert link.reconfigure() == {"ok": True}
    assert "fp_reconfigure" in bridge.calls


def test_seed_config_only_when_missing(tmp_path):
    seed_config(tmp_path)
    assert load_config(tmp_path / "config.json").signs == [-1] * 8
    from open_fp.config import save_config
    save_config(Config(signs=[1] * 8), tmp_path / "config.json")
    seed_config(tmp_path)
    assert load_config(tmp_path / "config.json").signs == [1] * 8
