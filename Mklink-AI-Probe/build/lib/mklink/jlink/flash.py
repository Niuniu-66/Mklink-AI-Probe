"""J-Link flashing adapters.

Two layers:

* :class:`JLinkFlash` is the ``Device._flash`` replacement used by the
  dashboard/SDK/CLI flashing API.
* :class:`JLinkFlashBackend` is the online-flash job backend for HPM targets.
"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Any, Callable, Optional, Tuple

from mklink.cmsis_dap.errors import FlashError, FlashErrorCode
from mklink.cmsis_dap.models import ImageInspection, MemoryRegion

from .bridge import JLinkBridge, jlink_serial_from_port
from .transport import JLinkTransport

_LOG = logging.getLogger(__name__)

_VERIFY_CHUNK = 32 * 1024
_HPM_FLASH_START = 0x80000000
_HPM_FLASH_LENGTH = 0x10000000


def _progress_adapter(callback: Optional[Callable[[int], None]]):
    if callback is None:
        return None

    def report(action: str, text: str, percentage: int) -> None:
        del action, text
        try:
            callback(max(0, min(100, int(percentage))))
        except Exception:
            _LOG.debug("flash progress callback failed", exc_info=True)

    return report


def _flash_address(image: ImageInspection) -> int:
    if str(image.format).casefold() == "hex":
        return 0
    address = image.base_address if image.base_address is not None else image.start
    if address is None:
        raise FlashError(FlashErrorCode.BIN_ADDRESS_MISSING, "BIN 固件需要显式基地址")
    return int(address)


class JLinkFlash:
    """``MKLinkFlash`` compatible facade for one J-Link connection."""

    def __init__(self, bridge: JLinkBridge) -> None:
        self._bridge = bridge
        self._online_files: dict = {}
        self._lock = threading.RLock()

    # -- identity/clock ------------------------------------------------
    def get_idcode(self, timeout: float = 10.0) -> int:
        del timeout
        return int(self._bridge.transport.idcode)

    def set_swd_clock(self, clock_hz: int) -> None:
        from mklink.debug_speed import apply_bridge_clock

        apply_bridge_clock(self._bridge, int(clock_hz))

    # -- HPM -----------------------------------------------------------
    def burn_hpm_bin(
        self,
        bin_path: str,
        addr: str,
        board: str | None = None,
        flash_cfg: tuple[str, str, str, str] | list[str] | None = None,
        microkeen_filename: str | None = None,
        progress_callback=None,
    ) -> dict:
        del board, flash_cfg, microkeen_filename
        return self._flash_file(bin_path, int(str(addr), 0), progress_callback)

    def burn_hpm_hex(
        self,
        hex_path: str,
        board: str | None = None,
        flash_cfg: tuple[str, str, str, str] | list[str] | None = None,
        microkeen_filename: str | None = None,
        progress_callback=None,
    ) -> dict:
        del board, flash_cfg, microkeen_filename
        return self._flash_file(hex_path, 0, progress_callback)

    def _flash_file(self, path: str, address: int, progress_callback) -> dict:
        started = time.monotonic()
        transport = self._bridge.transport
        written = transport.flash_file(
            path, address, progress=_progress_adapter(progress_callback)
        )
        return {
            "success": True,
            "verified": False,
            "algorithm_source": "jlink-flash",
            "bytes": int(written),
            "elapsed_ms": int((time.monotonic() - started) * 1000),
            "device": transport.device_name,
        }

    # -- generic -------------------------------------------------------
    def burn_bin(self, bin_path: str, addr: str, progress_callback=None) -> dict:
        return self._flash_file(bin_path, int(str(addr), 0), progress_callback)

    def burn_hex(self, hex_path: str, progress_callback=None) -> dict:
        return self._flash_file(hex_path, 0, progress_callback)

    def erase_chip(self, flash_base: str | None = None) -> bool:
        del flash_base
        self._bridge.transport.erase_chip()
        return True

    def erase_sector(self, addr: str | None = None) -> bool:
        del addr
        raise FlashError(
            FlashErrorCode.TARGET_NOT_SUPPORTED,
            "J-Link 路径只支持全片擦除；扇区/范围擦除请改用整片擦除或直接烧录镜像",
        )

    def load_flm(self, *args, **kwargs) -> bool:
        del args, kwargs
        raise FlashError(
            FlashErrorCode.TARGET_NOT_SUPPORTED,
            "J-Link 使用自身器件库中的 Flash 算法，不需要 MKLink FLM",
        )


class JLinkFlashBackend:
    """Online-flash backend for HPM targets connected through J-Link."""

    def __init__(self) -> None:
        self._transport: Optional[JLinkTransport] = None
        self._target = ""
        self._frequency = 1_000_000
        self._lock = threading.RLock()
        self._reset_mode = "default"

    @property
    def erase_deferred(self) -> bool:
        return False

    def connect(
        self,
        probe: Any,
        target: str,
        frequency: int,
        *,
        connect_mode: str = "halt",
        reset_mode: str = "default",
        reset_voltage_mv: Optional[int] = None,
        interface: str | None = None,
        **kwargs: Any,
    ) -> None:
        del connect_mode, kwargs
        from mklink.hpm_config import is_hpm_target

        if not is_hpm_target(target):
            raise FlashError(
                FlashErrorCode.TARGET_NOT_SUPPORTED,
                "J-Link 在线烧录后端当前只实现了 HPM 目标；其他芯片请使用 pyOCD 探针路径",
            )
        if reset_mode == "power-cycle":
            raise FlashError(
                FlashErrorCode.TARGET_NOT_SUPPORTED,
                "J-Link 不提供目标供电控制，无法执行断电复位",
            )
        if reset_voltage_mv is not None:
            raise ValueError("reset_voltage_mv is not valid for J-Link")
        serial = jlink_serial_from_port(probe)
        if not serial:
            raise FlashError(FlashErrorCode.MKLINK_DAP_NOT_FOUND, "未选择 J-Link 探针")
        if type(frequency) is not int or frequency <= 0:
            raise ValueError("frequency must be a positive integer")
        with self._lock:
            self.disconnect()
            transport = JLinkTransport(
                serial,
                interface=interface or "JTAG",
                speed_khz=max(1, frequency // 1000),
                part_number=str(target),
            )
            try:
                transport.open()
            except Exception as error:
                raise FlashError(FlashErrorCode.CONNECT_FAIL, str(error)) from error
            self._transport = transport
            self._target = str(target)
            self._frequency = frequency
            self._reset_mode = reset_mode

    def disconnect(self) -> None:
        with self._lock:
            transport, self._transport = self._transport, None
            if transport is not None:
                transport.close()

    def memory_regions(self) -> Tuple[MemoryRegion, ...]:
        return (
            MemoryRegion(
                "hpm-xpi",
                _HPM_FLASH_START,
                _HPM_FLASH_LENGTH,
                True,
                True,
                None,
            ),
        )

    def _require(self) -> JLinkTransport:
        transport = self._transport
        if transport is None or not transport.connected:
            raise FlashError(FlashErrorCode.CONNECT_FAIL, "J-Link 未连接")
        return transport

    def program(
        self,
        image: ImageInspection,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> None:
        path = Path(image.file_path)
        if not path.is_file():
            raise FlashError(FlashErrorCode.FILE_NOT_FOUND, "固件文件不存在")
        address = _flash_address(image)
        callback = None
        if progress_callback is not None:

            def callback(action: str, text: str, percentage: int) -> None:
                del action, text
                progress_callback(max(0.0, min(1.0, float(percentage) / 100.0)))

        try:
            self._require().flash_file(str(path), address, progress=callback)
        except FlashError:
            raise
        except Exception as error:
            raise FlashError(FlashErrorCode.PROGRAM_FAIL, str(error)) from error

    def verify(
        self,
        image: ImageInspection,
        progress_callback: Optional[Callable[[float], None]] = None,
    ) -> None:
        transport = self._require()
        path = Path(image.file_path)
        if not path.is_file():
            raise FlashError(FlashErrorCode.FILE_NOT_FOUND, "固件文件不存在")
        blocks = _image_blocks(image, path)
        total = sum(len(payload) for payload in blocks) or 1
        done = 0
        try:
            for address, payload in blocks:
                for offset in range(0, len(payload), _VERIFY_CHUNK):
                    chunk = payload[offset:offset + _VERIFY_CHUNK]
                    actual = transport.memory_read(address + offset, len(chunk))
                    if actual != chunk:
                        raise FlashError(
                            FlashErrorCode.VERIFY_FAIL,
                            f"读回校验失败：0x{address + offset:08X}",
                        )
                    done += len(chunk)
                    if progress_callback is not None:
                        progress_callback(min(1.0, done / total))
        except FlashError:
            raise
        except Exception as error:
            raise FlashError(FlashErrorCode.VERIFY_FAIL, str(error)) from error

    def erase_chip(self) -> None:
        try:
            self._require().erase_chip()
        except Exception as error:
            raise FlashError(FlashErrorCode.ERASE_FAIL, str(error)) from error

    def erase_sectors(self, addresses: Any) -> None:
        del addresses
        raise FlashError(
            FlashErrorCode.TARGET_NOT_SUPPORTED,
            "J-Link 路径只支持全片擦除；请改用全片擦除或直接烧录镜像",
        )

    def erase_algorithm_range(self, start: int, end: int, digest: str | None = None) -> None:
        del start, end, digest
        raise FlashError(
            FlashErrorCode.TARGET_NOT_SUPPORTED,
            "J-Link 路径不支持按算法范围擦除；请直接烧录镜像",
        )

    def reset_run(self, reset_mode: Optional[str] = None) -> None:
        mode = self._reset_mode if reset_mode is None else reset_mode
        if mode == "power-cycle":
            raise FlashError(
                FlashErrorCode.TARGET_NOT_SUPPORTED,
                "J-Link 不提供目标供电控制，无法执行断电复位",
            )
        try:
            self._require().reset(halt=False)
        except FlashError:
            raise
        except Exception as error:
            raise FlashError(FlashErrorCode.RESET_FAIL, str(error)) from error

    def read_memory(self, address: int, size: int) -> bytes:
        return self._require().memory_read(int(address), int(size))

    def write_memory(self, address: int, data: bytes) -> None:
        self._require().memory_write(int(address), bytes(data))

    def unlock_security(self) -> dict:
        raise FlashError(
            FlashErrorCode.TARGET_NOT_SUPPORTED,
            "J-Link 路径未实现 HPM 安全/OTP 操作",
        )

    def lock_security(self) -> dict:
        raise FlashError(
            FlashErrorCode.TARGET_NOT_SUPPORTED,
            "J-Link 路径未实现 HPM 安全/OTP 操作",
        )

    def complete(self) -> dict:
        return {}


def _image_blocks(image: ImageInspection, path: Path) -> list[tuple[int, bytes]]:
    if str(image.format).casefold() == "hex":
        from intelhex import IntelHex

        decoded = IntelHex(str(path))
        return [
            (start, bytes(decoded.tobinarray(start=start, end=end - 1)))
            for start, end in decoded.segments()
        ]
    address = _flash_address(image)
    return [(address, path.read_bytes())]
