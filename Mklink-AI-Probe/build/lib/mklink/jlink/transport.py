"""SEGGER J-Link transport built on pylink.

One transport owns exactly one probe handle.  The app may call memory reads
from the acquisition thread, RTT reads from another and control operations
from an HTTP worker; pylink and the J-Link DLL are not thread safe, so every
DLL call in this module is serialized by ``_lock``.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

from .dll import configure_pylink, library_path

_LOG = logging.getLogger(__name__)

DEFAULT_INTERFACE = "JTAG"
DEFAULT_SPEED_KHZ = 4000
# J-Link accepts 8/16/32-bit memory transfers only for aligned accesses.
_MEMORY_CHUNK = 64 * 1024


class JLinkError(RuntimeError):
    """A J-Link operation failed; the operation must not be replayed blindly."""


class JLinkUnavailable(JLinkError):
    """No J-Link library or no matching emulator is available."""


@dataclass(frozen=True)
class JLinkEmulator:
    serial: str
    product: str
    firmware: str
    nickname: str = ""

    @property
    def label(self) -> str:
        return (self.product or "J-Link").strip() or "J-Link"


def _text(value: object) -> str:
    if isinstance(value, bytes):
        return value.decode("ascii", errors="replace").strip("\x00 ").strip()
    return str(value or "").strip()


def _require_pylink():
    if not configure_pylink():
        raise JLinkUnavailable(
            "未找到 SEGGER J-Link 驱动库（libjlinkarm / JLink_x64.dll）。"
            "请安装 J-Link 软件包，或用 MKLINK_JLINK_LIB 指定库文件路径。"
        )
    import pylink

    return pylink


_ENUMERATION_LOCK = threading.Lock()
_ENUMERATION_TTL = 1.5
_enumeration_cache: tuple[float, list[JLinkEmulator]] | None = None


def enumerate_emulators(*, fresh: bool = False) -> list[JLinkEmulator]:
    """List connected J-Link emulators without attaching to a target.

    The J-Link DLL is process-global and is also used by an active transport;
    serializing enumeration and keeping a very short cache avoids opening two
    handles per heartbeat while still noticing a replugged probe quickly.
    """
    global _enumeration_cache
    if os.environ.get("MKLINK_DISABLE_JLINK", "").strip().casefold() in ("1", "true", "yes"):
        return []
    now = time.monotonic()
    with _ENUMERATION_LOCK:
        if (
            not fresh
            and _enumeration_cache is not None
            and now - _enumeration_cache[0] < _ENUMERATION_TTL
        ):
            return list(_enumeration_cache[1])
        try:
            pylink = _require_pylink()
        except JLinkUnavailable:
            _enumeration_cache = (now, [])
            return []
        link = None
        try:
            link = pylink.JLink()
            emulators = []
            for info in link.connected_emulators():
                serial = str(int(info.SerialNumber))
                emulators.append(
                    JLinkEmulator(
                        serial=serial,
                        product=_text(info.acProduct),
                        firmware=_text(info.acFWString),
                        nickname=_text(info.acNickname),
                    )
                )
            _enumeration_cache = (now, emulators)
            return list(emulators)
        except Exception as error:  # pylink raises DLL-specific exception types
            _LOG.debug("J-Link enumeration failed: %s", error)
            _enumeration_cache = (now, [])
            return []
        finally:
            if link is not None:
                try:
                    link.close()
                except Exception:
                    pass


def probe_limits() -> dict[str, object]:
    """Cheap availability facts for status pages and capability flags."""
    path = library_path()
    return {"library": path, "available": path is not None}


def jlink_device_name(part_number: object) -> Optional[str]:
    """Map an HPMicro part number to the J-Link device name.

    SEGGER names HPM parts by replacing the package code's leading letter
    with ``x`` on both sides, e.g. ``HPM6E6YIGN`` -> ``HPM6E6YxGNx`` and
    ``HPM6750IVM`` -> ``HPM6750xVMx``.
    """
    raw = str(part_number or "").strip()
    if not raw:
        return None
    # Already a SEGGER device name (e.g. HPM6E6YxGNx); keep the user's casing.
    if re.fullmatch(r"[A-Za-z0-9]+x[A-Za-z0-9]+x", raw):
        return raw
    value = raw.upper()
    match = re.fullmatch(r"(HPM[0-9A-Z]+?)([A-Z])([A-Z0-9]{2})", value)
    if not match:
        return None
    base, _, package = match.groups()
    return f"{base}x{package}x"


def _split_device_ids(part_number: object) -> list[str]:
    """Return candidate J-Link device names for a target part number."""
    value = str(part_number or "").strip()
    if not value:
        return []
    candidates = []
    override = os.environ.get("MKLINK_JLINK_DEVICE", "").strip()
    if override:
        candidates.append(override)
    mapped = jlink_device_name(value)
    if mapped:
        candidates.append(mapped)
    if re.fullmatch(r"[A-Za-z0-9_]+", value):
        candidates.append(value)
    seen = set()
    return [item for item in candidates if not (item.casefold() in seen or seen.add(item.casefold()))]


def _normalize_speed_khz(speed_khz: int) -> int:
    if type(speed_khz) is not int or speed_khz < 1:
        raise ValueError("J-Link speed must be a positive integer in kHz")
    return min(speed_khz, 50_000)


class JLinkTransport:
    """A connected J-Link handle; owns the DLL session for one probe."""

    def __init__(
        self,
        serial: str,
        *,
        interface: str = DEFAULT_INTERFACE,
        speed_khz: int = DEFAULT_SPEED_KHZ,
        part_number: str | None = None,
        device_name: str | None = None,
    ) -> None:
        value = str(serial or "").strip()
        if not value:
            raise ValueError("J-Link serial number is required")
        self.serial = value
        self.interface = "JTAG" if str(interface).upper() == "JTAG" else "SWD"
        self.speed_khz = _normalize_speed_khz(speed_khz)
        self.part_number = str(part_number or "").strip()
        self.device_name = str(device_name or "").strip()
        self._link = None
        self._lock = threading.RLock()
        self._idcode = 0
        self._open = False
        self._generic_device = False
        self._last_error = ""

    # -- lifecycle -----------------------------------------------------
    @property
    def connected(self) -> bool:
        return self._open and self._link is not None

    @property
    def idcode(self) -> int:
        return self._idcode

    @property
    def last_error(self) -> str:
        return self._last_error

    def open(self, *, attach: bool = True) -> None:
        with self._lock:
            if self._open:
                return
            pylink = _require_pylink()
            link = None
            try:
                link = pylink.JLink()
                link.open(serial_no=int(self.serial))
                interfaces = pylink.enums.JLinkInterfaces
                link.set_tif(
                    interfaces.JTAG if self.interface == "JTAG" else interfaces.SWD
                )
                link.set_speed(self.speed_khz)
                self._link = link
                if attach:
                    self._attach()
                self._open = True
            except Exception as error:
                self._last_error = str(error)
                if link is not None:
                    try:
                        link.close()
                    except Exception:
                        pass
                self._link = None
                raise self._translate(error, "连接 J-Link 失败") from error

    def _device_candidates(self) -> list[str]:
        if self.device_name:
            return [self.device_name]
        if self.part_number:
            return _split_device_ids(self.part_number)
        # Without an exact part number a generic device still gives memory,
        # RTT and core-control access.  Flashing requires the real part.
        if self.interface == "JTAG":
            return ["RISC-V"]
        return ["Cortex-M3", "Cortex-M4", "Cortex-M7", "Cortex-M33", "Cortex-M0+", "Cortex-M0"]

    def _attach(self) -> None:
        candidates = self._device_candidates()
        if not candidates:
            raise JLinkError(
                "未指定目标型号。连接 J-Link 需要给出目标芯片型号"
                "（HPM 型号可直接使用，或用 MKLINK_JLINK_DEVICE 指定 J-Link 设备名）。"
            )
        errors = []
        for name in candidates:
            try:
                self._link.connect(name, speed=self.speed_khz)
                self._idcode = int(self._link.core_id())
                self.device_name = name
                self._generic_device = name in {
                    "RISC-V", "Cortex-M3", "Cortex-M4", "Cortex-M7", "Cortex-M33",
                    "Cortex-M0+", "Cortex-M0",
                }
                return
            except Exception as error:
                errors.append(f"{name}: {error}")
        raise JLinkError(
            "J-Link 无法连接目标器件；已尝试 " + ", ".join(candidates)
            + "。请核对接线与目标供电，或在配置中选择准确的芯片型号。"
            + (" 详情: " + "; ".join(errors[:2]) if errors else "")
        )

    def close(self) -> None:
        with self._lock:
            link, self._link = self._link, None
            was_open = self._open
            self._open = False
            if link is not None:
                try:
                    if was_open:
                        try:
                            link.resume()
                        except Exception:
                            pass
                    link.close()
                except Exception:
                    pass

    # -- errors --------------------------------------------------------
    @staticmethod
    def _translate(error: Exception, action: str) -> JLinkError:
        text = str(error).strip() or type(error).__name__
        return JLinkError(f"{action}: {text}")

    def _call(self, action: str, function: Callable, *args, **kwargs):
        with self._lock:
            if self._link is None:
                raise JLinkError("J-Link 未连接")
            try:
                return function(*args, **kwargs)
            except Exception as error:
                self._last_error = str(error)
                raise self._translate(error, action) from error

    # -- clock ---------------------------------------------------------
    def set_speed_khz(self, speed_khz: int) -> int:
        speed = _normalize_speed_khz(speed_khz)
        with self._lock:
            if self._link is None:
                raise JLinkError("J-Link 未连接")
            try:
                self._link.set_speed(speed)
            except Exception as error:
                raise self._translate(error, "设置 J-Link 速度失败") from error
            self.speed_khz = speed
            return speed

    # -- memory --------------------------------------------------------
    def memory_read(self, address: int, size: int) -> bytes:
        if type(address) is not int or not 0 <= address <= 0xFFFFFFFF:
            raise ValueError("J-Link read address must be a 32-bit integer")
        if type(size) is not int or size < 0 or address + size > 0x100000000:
            raise ValueError("J-Link read size is invalid")
        if size == 0:
            return b""
        with self._lock:
            link = self._link
            if link is None:
                raise JLinkError("J-Link 未连接")
            chunks = []
            offset = 0
            try:
                while offset < size:
                    count = min(_MEMORY_CHUNK, size - offset)
                    data = link.memory_read(address + offset, count)
                    if isinstance(data, (bytes, bytearray)):
                        payload = bytes(data)
                    else:
                        payload = bytes(int(value) & 0xFF for value in data)
                    if len(payload) != count:
                        raise JLinkError(
                            f"J-Link 短读：0x{address + offset:08X} 期望 {count} 字节，收到 {len(payload)} 字节"
                        )
                    chunks.append(payload)
                    offset += count
            except JLinkError:
                raise
            except Exception as error:
                raise self._translate(error, f"读取内存 0x{address:08X} ({size} 字节)失败") from error
            return b"".join(chunks)

    def memory_write(self, address: int, data: bytes | bytearray) -> None:
        if type(address) is not int or not 0 <= address <= 0xFFFFFFFF:
            raise ValueError("J-Link write address must be a 32-bit integer")
        payload = bytes(data)
        if not payload:
            return
        if address + len(payload) > 0x100000000:
            raise ValueError("J-Link write exceeds the 32-bit address space")
        with self._lock:
            link = self._link
            if link is None:
                raise JLinkError("J-Link 未连接")
            try:
                for offset in range(0, len(payload), _MEMORY_CHUNK):
                    chunk = payload[offset:offset + _MEMORY_CHUNK]
                    link.memory_write(address + offset, chunk)
            except Exception as error:
                raise self._translate(error, f"写入内存 0x{address:08X} ({len(payload)} 字节)失败") from error

    # -- core control --------------------------------------------------
    def halt(self) -> bool:
        halted = bool(self._call("暂停目标失败", lambda: self._link.halt()))
        if halted and not self._call("读取目标暂停状态失败", lambda: self._link.halted()):
            raise JLinkError("J-Link 未确认目标已暂停")
        return halted

    def halted(self) -> bool:
        return bool(self._call("读取目标暂停状态失败", lambda: self._link.halted()))

    def resume(self) -> None:
        """Resume a halted RISC-V core.

        pylink 1.7 has no ``resume``/``go`` wrapper; ``restart(0)`` maps to
        ``JLINKARM_GoEx(0, 0)`` which is the DLL's "run" operation.
        """
        with self._lock:
            link = self._link
            if link is None:
                raise JLinkError("J-Link 未连接")
            try:
                if not link.halted():
                    return
                link.restart(0)
            except Exception as error:
                raise self._translate(error, "恢复目标运行失败") from error

    def step(self) -> None:
        self._call("单步执行失败", lambda: self._link.step())

    def reset(self, *, halt: bool = False) -> None:
        self._call("复位目标失败", lambda: self._link.reset(0, halt))

    def register_read(self, index: int) -> int:
        value = self._call(
            f"读取寄存器 {index} 失败", lambda: self._link.register_read(index)
        )
        return int(value) & 0xFFFFFFFF

    def register_write(self, index: int, value: int) -> None:
        self._call(
            f"写入寄存器 {index} 失败",
            lambda: self._link.register_write(index, int(value) & 0xFFFFFFFF),
        )

    def breakpoint_set(self, address: int) -> int:
        return int(
            self._call(
                f"设置断点 0x{int(address):08X} 失败",
                lambda: self._link.breakpoint_set(int(address)),
            )
        )

    def breakpoint_clear(self, handle: int) -> None:
        self._call(
            "清除断点失败", lambda: self._link.breakpoint_clear(int(handle))
        )

    def breakpoint_find(self, address: int) -> int:
        return int(
            self._call(
                "查询断点失败", lambda: self._link.breakpoint_find(int(address))
            )
        )

    # -- flash ---------------------------------------------------------
    def flash_file(
        self,
        path: str | Path,
        address: int,
        progress: Optional[Callable[[str, str, int], None]] = None,
    ) -> int:
        source = str(Path(path).expanduser().resolve())
        if not os.path.isfile(source):
            raise FileNotFoundError(source)
        if self._generic_device:
            raise JLinkError(
                "J-Link 当前使用通用内核连接，没有目标 Flash 算法；"
                "请提供精确芯片型号（HPM 型号或 J-Link 设备名）后重新烧录"
            )
        result = self._call(
            "J-Link 烧录失败",
            lambda: self._link.flash_file(source, int(address), on_progress=progress),
        )
        return int(result or 0)

    def erase_chip(self) -> int:
        return int(self._call("J-Link 全片擦除失败", lambda: self._link.erase()) or 0)

    # -- RTT -----------------------------------------------------------
    def rtt_start(self, control_block_address: int | None = None) -> int:
        if control_block_address is None:
            result = self._call("启动 J-Link RTT 失败", lambda: self._link.rtt_start())
        else:
            if type(control_block_address) is not int or control_block_address < 0:
                raise ValueError("RTT control block address is invalid")
            result = self._call(
                "启动 J-Link RTT 失败",
                lambda: self._link.rtt_start(int(control_block_address)),
            )
        return int(result) if result is not None else 1

    def rtt_stop(self) -> None:
        self._call("停止 J-Link RTT 失败", lambda: self._link.rtt_stop())

    def rtt_read(self, channel: int, length: int) -> bytes:
        if type(channel) is not int or not 0 <= channel < 16:
            raise ValueError("RTT channel must be 0..15")
        if type(length) is not int or length < 0:
            raise ValueError("RTT read length is invalid")
        if length == 0:
            return b""
        return bytes(
            self._call(
                f"读取 RTT 通道 {channel} 失败",
                lambda: self._link.rtt_read(channel, length),
            )
            or b""
        )

    def rtt_write(self, channel: int, data: bytes) -> int:
        if type(channel) is not int or not 0 <= channel < 16:
            raise ValueError("RTT channel must be 0..15")
        return int(
            self._call(
                f"写入 RTT 通道 {channel} 失败",
                lambda: self._link.rtt_write(channel, bytes(data)),
            )
            or 0
        )

    def rtt_up_channels(self) -> int:
        try:
            return int(self._call("读取 RTT 通道数量失败", lambda: self._link.rtt_get_num_up_buffers()))
        except JLinkError:
            return 0

    def rtt_down_channels(self) -> int:
        try:
            return int(self._call("读取 RTT 通道数量失败", lambda: self._link.rtt_get_num_down_buffers()))
        except JLinkError:
            return 0
