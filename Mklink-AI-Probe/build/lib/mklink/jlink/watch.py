"""SuperWatch sampling session backed by J-Link memory reads.

The MKLink capture path samples inside the probe firmware and streams frames
over its CDC mux.  A J-Link has no such stream, so this session samples from
the host with one background thread and queues timestamped frames in the same
shape the SuperWatch decoder already accepts.
"""

from __future__ import annotations

import logging
import math
import threading
import time
from collections import deque
from typing import Any, Optional

from .bridge import JLinkBridge

_LOG = logging.getLogger(__name__)

_MAX_QUEUED_FRAMES = 4096
_MAX_COALESCE_GAP = 32


class JLinkWatchSession:
    """Periodic target-memory sampler with the mux watch session surface."""

    def __init__(
        self,
        bridge: JLinkBridge,
        region_pairs,
        period: float,
        *,
        write_ranges=(),
        fastest: bool = False,
        wait_after_sample: bool = False,
    ) -> None:
        if not math.isfinite(period) or period < 0:
            raise ValueError("dump period must be nonnegative and finite")
        if type(fastest) is not bool or (fastest and period != 0):
            raise ValueError("Fastest sampling requires fastest=True and period=0")
        self.bridge = bridge
        self.region_pairs = [(int(address), int(size)) for address, size in region_pairs]
        if not self.region_pairs or any(size <= 0 for _, size in self.region_pairs):
            raise ValueError("sampling regions must be non-empty")
        self.period = float(period)
        self.write_ranges = tuple(write_ranges)
        self.fastest = fastest
        del wait_after_sample
        self.timing: Optional[dict] = None
        self.samples = 0
        self.gaps = 0
        self.read_errors = 0
        self._pending = []
        self._frames: deque[dict] = deque(maxlen=_MAX_QUEUED_FRAMES)
        self._dropped = 0
        self._running = False
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._lock = threading.Lock()
        self._plan = _coalesce_regions(self.region_pairs)

    # -- lifecycle -----------------------------------------------------
    def start(self) -> None:
        if self._running:
            return
        transport = self.bridge.transport
        if not transport.connected:
            raise RuntimeError("J-Link 未连接")
        self._stop.clear()
        self._running = True
        self.timing = {
            "mode": "fastest" if self.fastest else "periodic",
            "requested_period_us": int(self.period * 1_000_000),
            "accepted_period_us": int(self.period * 1_000_000),
            "timebase_hz": 1_000_000,
            "source": "host-scheduled-jlink",
        }
        self._thread = threading.Thread(
            target=self._sample_loop, name="jlink-superwatch", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        if not self._running:
            return
        self._running = False
        self._stop.set()
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.join(timeout=2.0)

    # -- sampling ------------------------------------------------------
    def _sample_loop(self) -> None:
        transport = self.bridge.transport
        period = self.period
        next_deadline = time.monotonic()
        while not self._stop.is_set():
            try:
                payloads = [transport.memory_read(start, size) for start, size, _ in self._plan]
                regions = []
                for (start, _size, members), payload in zip(self._plan, payloads):
                    for address, size, index in members:
                        offset = address - start
                        regions.append((index, payload[offset:offset + size]))
                frame = {
                    "timestamp_us": time.monotonic_ns() // 1000,
                    "regions": regions,
                    "flags": 0,
                    "break_before": 0,
                }
                with self._lock:
                    if len(self._frames) == self._frames.maxlen:
                        self._dropped += 1
                        self.gaps += 1
                    self._frames.append(frame)
                self.samples += 1
            except Exception as error:
                self.read_errors += 1
                if self.read_errors <= 3:
                    _LOG.warning("J-Link SuperWatch read failed: %s", error)
                if self.read_errors > 32:
                    self._stop.set()
                    break
            if period <= 0:
                continue
            next_deadline += period
            delay = next_deadline - time.monotonic()
            if delay > 0:
                self._stop.wait(delay)
            else:
                # The host could not keep up; do not accumulate fake deadlines.
                next_deadline = time.monotonic()

    # -- public session surface ---------------------------------------
    def read_frames(self, *, packed: bool = False, max_bytes: Optional[int] = None) -> list[dict]:
        del packed, max_bytes
        with self._lock:
            frames = list(self._frames)
            self._frames.clear()
        return frames

    def request_write(self, address: int, data: bytes, future) -> None:
        if not self._running:
            raise RuntimeError("Sampling stream is not started")
        if len(data) not in (1, 2, 4, 8) or not any(
            start <= address and address + len(data) <= end
            for start, end in self.write_ranges
        ):
            raise ValueError("Live writes require supported target RAM scalars of 1/2/4/8 bytes")
        try:
            self.bridge.transport.memory_write(address, data)
            future.set_result(
                {
                    "data": data,
                    "acknowledged": True,
                    "verified": False,
                    "mode": "jlink",
                    "timestamp_us": None,
                }
            )
        except Exception as error:
            future.set_exception(error)
            raise

    @property
    def stats(self) -> dict[str, int]:
        return {
            "protocol_frames": self.samples,
            "complete_samples": self.samples,
            "parser_dropped_bytes": 0,
            "parser_dropped_frames": self._dropped,
            "firmware_read_errors": self.read_errors,
            "incomplete_samples": 0,
            "parser_crc_errors": 0,
            "firmware_flagged_frames": 0,
            "firmware_sample_drop_flags": 0,
        }


def _coalesce_regions(regions):
    """Merge overlapping or nearly adjacent regions into one read per group."""
    normalized = sorted(
        (address, address + size, index)
        for index, (address, size) in enumerate(regions)
    )
    groups: list[dict[str, Any]] = []
    for start, end, index in normalized:
        if groups and start <= groups[-1]["end"] + _MAX_COALESCE_GAP:
            groups[-1]["end"] = max(groups[-1]["end"], end)
            groups[-1]["members"].append((start, end, index))
        else:
            groups.append({"start": start, "end": end, "members": [(start, end, index)]})
    return [(group["start"], group["end"] - group["start"], group["members"]) for group in groups]
