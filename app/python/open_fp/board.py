"""Board glue (§9.1): Bridge frames in, Core in the middle, WebUI messages out.

Framework-free so it can be tested without the board: `bridge` needs `provide(name, fn)` and
`call(name, *args, timeout=...)`; `ui` needs `send_message(event, data)`.

Threads: `on_frames` runs on the Bridge's handler thread and only queues the payload with its
arrival time. `step()` runs on App Lab's main loop: it feeds the queue into the Core, pushes
whatever the Core has for the page, and polls the MCU's `fp_status` once in a while.
"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from queue import Empty, Full, Queue

from .app import Core
from .config import N_CH, Config, save_config

log = logging.getLogger("open_fp.board")

INBOX_MAX = 200            # 10 s of batches at 20/s
MCU_STATUS_PERIOD_S = 2.0
MCU_CALL_TIMEOUT_S = 1.0


def seed_config(data_dir: Path) -> None:
    """A fresh data dir gets signs of -1: these cells read lower under load (bench press tests,
    same default as tools/bench/live_plates.py)."""
    path = Path(data_dir) / "config.json"
    if not path.exists():
        Path(data_dir).mkdir(parents=True, exist_ok=True)
        save_config(Config(signs=[-1] * N_CH), path)


class BoardLink:
    """Moves MCU batches into the Core and Core messages out to the WebUI."""

    def __init__(self, core: Core, ui, bridge, monotonic_fn=time.monotonic):
        self.core, self.ui, self.bridge = core, ui, bridge
        self.monotonic_fn = monotonic_fn
        self.inbox: Queue = Queue(maxsize=INBOX_MAX)
        self._last_mcu_poll = -float("inf")
        self._frames_seen = 0
        self.mcu_errors = 0

    def attach(self) -> None:
        """Register `fp_frames` so the MCU's batches land in the inbox."""
        self.bridge.provide("fp_frames", self.on_frames)

    def on_frames(self, payload) -> None:
        """Bridge thread: queue the payload with its arrival time, nothing heavy."""
        try:
            self.inbox.put_nowait((payload, self.monotonic_fn()))
        except Full:
            self.core.pipe.stats.dropped += 1

    def step(self, wait_s: float = 0.02) -> int:
        """Process queued batches, push UI messages, poll the MCU. Returns batches processed."""
        n = 0
        try:
            item = self.inbox.get(timeout=wait_s)
        except Empty:
            item = None
        while item is not None:
            payload, arrival = item
            self.core.on_payload(payload, arrival)
            n += 1
            try:
                item = self.inbox.get_nowait()
            except Empty:
                item = None
        now = self.monotonic_fn()
        self._push(now)
        if now - self._last_mcu_poll >= MCU_STATUS_PERIOD_S:
            self._last_mcu_poll = now
            self.poll_mcu()
        return n

    def _push(self, now: float) -> None:
        # Only after new frames: a `live` message with no samples blanks the page's readouts.
        frames = self.core.pipe.stats.frames
        if frames == self._frames_seen:
            return
        self._frames_seen = frames
        for event, payload in self.core.tick(now):
            self.ui.send_message(event, payload)

    def poll_mcu(self) -> None:
        """Fetch the MCU's fp_status JSON into core.mcu_status; failures are counted, not raised."""
        try:
            raw = self.bridge.call("fp_status", timeout=MCU_CALL_TIMEOUT_S)
            status = json.loads(raw) if isinstance(raw, (str, bytes, bytearray)) else raw
        except Exception as e:  # noqa: BLE001  (MCU flashing, router restarting, bad JSON)
            self.mcu_errors += 1
            if self.mcu_errors in (1, 10) or self.mcu_errors % 100 == 0:
                log.warning("fp_status failed (%d so far): %s", self.mcu_errors, e)
            return
        with self.core._lock:  # pylint: disable=protected-access
            self.core.mcu_status = status

    def reconfigure(self) -> dict:
        """Ask the MCU to re-check every ADC (e.g. after reseating a cable)."""
        ok = bool(self.bridge.call("fp_reconfigure", timeout=MCU_CALL_TIMEOUT_S))
        return {"ok": ok}
