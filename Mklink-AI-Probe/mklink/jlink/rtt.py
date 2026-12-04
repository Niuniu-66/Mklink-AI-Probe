"""J-Link RTT session compatible with the MKLink RTTSession surface."""

from __future__ import annotations

import logging
import time
from typing import Optional

from .bridge import JLinkBridge

_LOG = logging.getLogger(__name__)

_RTT_READ_CHUNK = 4096


class JLinkRTTSession:
    """Read/write SEGGER RTT channels through the J-Link DLL."""

    def __init__(self, bridge: JLinkBridge, channel: int = 0, channels: Optional[list[int]] = None):
        self._bridge = bridge
        self.transport = bridge.transport
        self._channel = channel
        self.channels = list(channels if channels is not None else [channel])
        if not self.channels or len(set(self.channels)) != len(self.channels):
            raise ValueError("RTT channels must be unique")
        self._running = False
        self.dropped_bytes: dict[int, int] = {}

    # -- lifecycle -----------------------------------------------------
    def start(self, addr, search_size: int = 0, project_root: str = ".", *, mode: int = 0) -> dict:
        del search_size, project_root, mode
        try:
            address = int(str(addr), 0)
        except (TypeError, ValueError) as error:
            raise ValueError("RTT control block address is invalid") from error
        if address <= 0:
            raise ValueError("RTT control block address is invalid")
        transport = self._bridge.transport
        transport.rtt_start(address)
        # J-Link parses the control block asynchronously in its background
        # reader.  The channel table is commonly still empty immediately after
        # START, so poll briefly instead of declaring the block missing.
        deadline = time.monotonic() + 2.0
        up = 0
        while True:
            up = transport.rtt_up_channels()
            if up > 0:
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError("J-Link 未在目标中找到 RTT 控制块")
            time.sleep(min(0.05, remaining))
        self._running = True
        return {
            "control_block_addr": f"0x{address:08X}",
            "transport": "jlink-rtt",
            "channels": list(self.channels),
            "up_buffer_count": up,
        }

    def stop(self) -> str:
        if not self._running:
            return ""
        self._running = False
        try:
            self._bridge.transport.rtt_stop()
        except Exception:
            _LOG.debug("J-Link RTT stop failed", exc_info=True)
        return ""

    def reset_failed_start(self) -> str:
        self._running = False
        try:
            self._bridge.transport.rtt_stop()
        except Exception:
            pass
        return ""

    # -- reading -------------------------------------------------------
    def read_channels(self, duration: float = 0.01, *, max_bytes: Optional[int] = None) -> dict[int, bytes]:
        if not self._running:
            raise RuntimeError("RTT not started")
        deadline = time.monotonic() + max(0.0, float(duration))
        limit = _RTT_READ_CHUNK if max_bytes is None else max(1, min(_RTT_READ_CHUNK, int(max_bytes)))
        result: dict[int, bytes] = {channel: b"" for channel in self.channels}
        transport = self._bridge.transport
        while True:
            received = False
            for channel in self.channels:
                try:
                    data = transport.rtt_read(channel, limit)
                except Exception:
                    # J-Link returns an error for a channel without a target
                    # buffer on some firmware revisions; treat it as empty.
                    data = b""
                if data:
                    result[channel] += data
                    received = True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            if not received:
                time.sleep(min(0.001, remaining))
        return result

    def read_output(self, duration: float = 10.0, callback=None) -> str:
        del callback
        payload = self.read_output_bytes(duration)
        return payload.decode("utf-8", errors="replace")

    def read_output_bytes(self, duration: float = 10.0) -> bytes:
        data = self.read_channels(duration).get(self._channel, b"")
        return data

    # -- writing -------------------------------------------------------
    def send_input(self, data: bytes, channel: Optional[int] = None) -> bool:
        if not isinstance(data, bytes):
            raise TypeError("RTT input must be bytes")
        if not self._running:
            raise RuntimeError("RTT not started")
        target = self._channel if channel is None else int(channel)
        if target not in self.channels:
            raise ValueError("Selected RTT channel is not active")
        transport = self._bridge.transport
        transport.rtt_write(target, data)
        return True
