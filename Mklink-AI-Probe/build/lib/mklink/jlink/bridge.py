"""Host-side bridge adapter that lets the existing Device API drive a J-Link.

The rest of the application talks to ``MKLinkSerialBridge``: memory commands,
clock acknowledgements, resets and a handful of HPM console calls.  Rather
than duplicating the whole Device stack, this adapter implements that bounded
contract on top of :class:`~mklink.jlink.transport.JLinkTransport` and reports
MKLink-only capabilities as unavailable.
"""

from __future__ import annotations

import json
import logging
import re
import threading
from typing import Optional

from mklink._types import DeviceContext, DeviceState
from mklink.capture_clock import V3_CLOCKS

from .transport import JLinkError, JLinkTransport

_LOG = logging.getLogger(__name__)

JLINK_PORT_PREFIX = "jlink:"

_CLOCK_RE = re.compile(r"cmd\.set_swd_clock\(\s*(\d+)\s*\)")
_READ_RAM_RE = re.compile(
    r"cmd\.read_ram\(\s*0x([0-9A-Fa-f]+)\s*,\s*(\d+)\s*\)"
)
_WRITE_RAM_RE = re.compile(
    r"cmd\.write_ram\(\s*0x([0-9A-Fa-f]+)\s*,"
    r"\s*0x([0-9A-Fa-f]{2})\s*,\s*0x([0-9A-Fa-f]{2})\s*,"
    r"\s*0x([0-9A-Fa-f]{2})\s*,\s*0x([0-9A-Fa-f]{2})\s*\)"
)
_RESET_RC_RE = re.compile(r"MKLINK_RESET_RC")
_HPM_DEBUG_RE = re.compile(r"hpm\.debug\(\s*(.*?)\s*\)\s*$", re.S)
_HPM_DEBUG_VERSION_RE = re.compile(r"hpm\.debug_version\(\s*\)")

_UNSUPPORTED = {
    "power": "J-Link 不提供目标供电控制（VCC）",
    "bootloader": "J-Link 不支持下载器固件引导模式",
    "firmware": "J-Link 没有 MKLink 下载器固件升级流程",
    "otp": "J-Link 路径未实现 HPM OTP/ISP 烧录",
    "systemview": "SystemView 采集需要 MKLink 的 MUX 通道；J-Link 路径暂不支持",
    "serial": "J-Link 不提供 MKLink 的 UART/RS485 串口",
    "offline": "脱机烧录需要 MKLink 下载器",
}


class JLinkUnsupported(JLinkError):
    """The requested operation is MKLink-only and has no J-Link equivalent."""


def is_jlink_port(value: object) -> bool:
    return str(value or "").strip().casefold().startswith(JLINK_PORT_PREFIX)


def jlink_serial_from_port(value: object) -> str:
    text = str(value or "").strip()
    if text.casefold().startswith(JLINK_PORT_PREFIX):
        return text[len(JLINK_PORT_PREFIX):]
    return text


def jlink_port(serial: object) -> str:
    return JLINK_PORT_PREFIX + str(serial).strip()


class JLinkMemoryTransport:
    """The small mux-like surface the Device memory/clock paths use."""

    transport_kind = "jlink"
    sampling = False
    sleep_access = False
    supports_atomic_sleep = False
    transfer_quantum = 64 * 1024

    def __init__(self, bridge: "JLinkBridge") -> None:
        self._bridge = bridge

    def read_memory(self, address: int, size: int, *, deadline: float | None = None) -> bytes:
        del deadline
        return self._bridge.transport.memory_read(address, size)

    def write_memory(self, address: int, data: bytes) -> None:
        self._bridge.transport.memory_write(address, data)

    def read_atomic_memory(self, address: int, size: int, *, deadline: float | None = None) -> bytes:
        raise JLinkUnsupported("J-Link 路径不支持原子 sleep 读写")

    def write_atomic_ram(self, address: int, data: bytes) -> None:
        raise JLinkUnsupported("J-Link 路径不支持原子 sleep 读写")

    def software_reset(self) -> None:
        self._bridge.transport.reset(halt=False)

    def supports_software_reset(self) -> bool:
        return True

    def invalidate_target_binding(self) -> None:
        return None

    def check_capture_binding(self) -> None:
        return None

    def stats(self) -> dict[str, int]:
        return {
            "protocol_frames": 0,
            "bulk_dropped_bytes": 0,
            "watch_dropped_bytes": 0,
            "crc_errors": 0,
        }

    def request(self, *args, **kwargs):
        raise JLinkUnsupported("J-Link 路径不支持 MUX 二进制请求")

    def drain(self, *args, **kwargs):
        raise JLinkUnsupported("J-Link 路径不支持 MUX 二进制流")


class JLinkBridge:
    """MKLinkSerialBridge-compatible facade backed by a J-Link probe."""

    transport_kind = "jlink"
    auto_recovery = False

    def __init__(
        self,
        port: str,
        *,
        part_number: str | None = None,
        interface: str | None = None,
        speed_khz: int | None = None,
        device_name: str | None = None,
        serial_number: str | None = None,
    ) -> None:
        self._port = str(port).strip()
        self.serial = jlink_serial_from_port(serial_number or self._port)
        if not self.serial:
            raise ValueError("J-Link probe serial number is required")
        self._part_number = str(part_number or "").strip()
        self._interface = "JTAG" if str(interface or "JTAG").upper() != "SWD" else "SWD"
        self._speed_khz = int(speed_khz) if speed_khz else 4000
        self._device_name = str(device_name or "").strip()
        self._ctx = DeviceContext()
        self._ctx.clock_interface = self._interface
        self._cmd_lock = threading.RLock()
        self._transport: Optional[JLinkTransport] = None
        self._memory = JLinkMemoryTransport(self)
        self._transport_error: Optional[BaseException] = None
        self._firmware_capabilities: frozenset[str] = frozenset()
        self._breakpoints: dict[int, tuple[int, int]] = {}
        self._generation = 0
        self.last_connect_error = ""
        self.attach_profile = None
        self._mux = None
        self._sleep_debug_atomic = False
        self._sleep_debug_previous_clock = None
        self._firmware_capabilities = self._capabilities()

    # -- identity ------------------------------------------------------
    @property
    def port(self) -> str:
        return self._port

    @property
    def part_number(self) -> str:
        return self._part_number

    @property
    def interface(self) -> str:
        return self._interface

    @property
    def transport(self) -> JLinkTransport:
        transport = self._transport
        if transport is None or not transport.connected:
            raise JLinkError("J-Link 未连接")
        return transport

    @property
    def device_name(self) -> str:
        return self._device_name

    @property
    def transport_healthy(self) -> bool:
        return self._transport is not None and self._transport.connected

    @property
    def live_connection_token(self):
        return (id(self._transport), self._generation, self._port)

    @property
    def state(self) -> DeviceState:
        return self._ctx.state

    @property
    def idcode(self) -> int:
        return self._ctx.idcode

    @property
    def current_mcu(self) -> str:
        return self._ctx.current_mcu

    def _capabilities(self) -> frozenset[str]:
        clocks = ",".join(str(value) for value in V3_CLOCKS)
        return frozenset(
            {
                "V4.0.0 JLINK",
                "PROBE_PRODUCT=JLINK",
                "JTAG_CLOCK_ACK=1",
                f"JTAG_CLOCKS={clocks}",
                "JTAG_CLOCKS_EXTRA=4000000",
                "SWD_CLOCK_ACK=1",
                f"SWD_CLOCKS={clocks}",
                "SWD_CLOCKS_EXTRA=4000000",
            }
        )

    def _get_firmware_capabilities(self) -> frozenset[str]:
        return self._firmware_capabilities

    # -- lifecycle -----------------------------------------------------
    def connect(self) -> bool:
        with self._cmd_lock:
            if self._transport is not None and self._transport.connected:
                return True
            self._ctx.state = DeviceState.CONNECTING
            transport = None
            try:
                transport = JLinkTransport(
                    self.serial,
                    interface=self._interface,
                    speed_khz=self._speed_khz,
                    part_number=self._part_number,
                    device_name=self._device_name or None,
                )
                transport.open()
                self._transport = transport
                self._device_name = transport.device_name
                self._ctx.idcode = transport.idcode
                self._ctx.swd_clock_hz = transport.speed_khz * 1000
                self._ctx.applied_clock_hz = self._ctx.swd_clock_hz
                self._ctx.clock_apply_state = "applied"
                self._ctx.clock_interface = self._interface
                self._ctx.state = DeviceState.READY
                self._generation += 1
                self._transport_error = None
                self.last_connect_error = ""
                return True
            except Exception as error:
                self.last_connect_error = str(error)
                self._transport_error = error
                self._ctx.state = DeviceState.ERROR
                if transport is not None:
                    transport.close()
                self._transport = None
                raise
    def close(self) -> None:
        with self._cmd_lock:
            transport, self._transport = self._transport, None
            self._ctx.state = DeviceState.DISCONNECTED
            if transport is not None:
                transport.close()

    def enter_bootloader(self) -> None:
        raise JLinkUnsupported(_UNSUPPORTED["bootloader"])

    def release_profile_claim(self) -> None:
        return None

    def renew_profile_binding(self, previous, hardware):
        raise JLinkUnsupported("J-Link 路径不支持 MKLink 的 MUX 目标绑定")

    # -- multiplex / memory -------------------------------------------
    def supports_multiplex(self) -> bool:
        return False

    def enable_multiplex(self):
        if self._transport is None or not self._transport.connected:
            raise JLinkError("J-Link 未连接")
        return self._memory

    def supports_dump_write(self) -> bool:
        return True

    def supports_hpm_dump_write(self) -> bool:
        return True

    # -- commands ------------------------------------------------------
    def send_command(
        self,
        cmd: str,
        timeout: float | None = None,
        echo: bool = False,
    ) -> str:
        del timeout, echo
        command = str(cmd or "").strip()
        if not command:
            raise ValueError("command must not be empty")
        with self._cmd_lock:
            transport = self.transport
            try:
                return self._dispatch_command(transport, command)
            except JLinkUnsupported:
                raise
            except JLinkError:
                raise
            except Exception as error:
                raise JLinkError(f"J-Link 命令失败: {command[:80]}: {error}") from error

    def _dispatch_command(self, transport: JLinkTransport, command: str) -> str:
        match = _CLOCK_RE.fullmatch(command)
        if match:
            return self._set_clock(transport, int(match.group(1)))

        if command in {"cmd.get_idcode()", "cmd.read_swd_idcode()"}:
            return f"idcode = 0x{transport.idcode:08X}"

        if command == "cmd.get_version()":
            return f"J-Link S/N {self.serial}\nJLINK_VERSION=1"

        if _RESET_RC_RE.search(command):
            transport.reset(halt=False)
            return "MKLINK_RESET_RC=0"

        match = re.fullmatch(r"cmd\.reset_target\(\s*1\s*\)", command)
        if match:
            transport.reset(halt=False)
            return "0"

        if command in {"cmd.cpu_halt()"}:
            transport.halt()
            return "0"

        if command in {"cmd.cpu_run()"}:
            transport.resume()
            return "0"

        match = _READ_RAM_RE.fullmatch(command)
        if match:
            address = int(match.group(1), 16)
            size = int(match.group(2))
            return _hex_dump(address, transport.memory_read(address, size))

        match = _WRITE_RAM_RE.fullmatch(command)
        if match:
            address = int(match.group(1), 16)
            payload = bytes(int(match.group(index), 16) for index in range(2, 6))
            transport.memory_write(address, payload)
            return "0"

        if _HPM_DEBUG_VERSION_RE.fullmatch(command):
            return "1"

        match = _HPM_DEBUG_RE.fullmatch(command)
        if match:
            arguments = [item.strip() for item in match.group(1).split(",")]
            return self._hpm_debug(transport, arguments)

        self._raise_unsupported(command)

    def send_command_nowait(self, cmd: str) -> None:
        self.send_command(cmd)

    def send_script(self, commands: list[str]) -> list[str]:
        return [self.send_command(command) for command in commands]

    def _raise_unsupported(self, command: str) -> None:
        lowered = command.casefold()
        if "power" in lowered:
            reason = _UNSUPPORTED["power"]
        elif "bootloader" in lowered:
            reason = _UNSUPPORTED["bootloader"]
        elif "hpm.otp" in lowered or "hpm.isp" in lowered or "hpm.jtag_otp" in lowered:
            reason = _UNSUPPORTED["otp"]
        elif "systemview" in lowered:
            reason = _UNSUPPORTED["systemview"]
        elif "serial" in lowered or "uart" in lowered or "modbus" in lowered:
            reason = _UNSUPPORTED["serial"]
        elif "offline" in lowered:
            reason = _UNSUPPORTED["offline"]
        elif "firmware" in lowered or lowered.startswith("cmd.enter_"):
            reason = _UNSUPPORTED["firmware"]
        else:
            reason = "该操作依赖 MKLink 下载器的私有命令协议"
        raise JLinkUnsupported(f"{reason}（J-Link 不支持命令 {command.splitlines()[0][:60]}）")

    def _set_clock(self, transport: JLinkTransport, hz: int) -> str:
        if type(hz) is not int or hz <= 0:
            raise ValueError("clock must be a positive integer")
        speed_khz = max(1, hz // 1000)
        transport.set_speed_khz(speed_khz)
        applied = speed_khz * 1000
        interface = self._interface
        self._ctx.swd_clock_hz = applied
        self._ctx.applied_clock_hz = applied
        self._ctx.clock_apply_state = "applied"
        self._ctx.clock_interface = interface
        return (
            f"set clock {applied}\n"
            f"{interface} profile={applied}\n"
            f"{interface} clock_state=applied"
        )

    # -- HPM_DEBUG v1 (RISC-V) ----------------------------------------
    def _hpm_debug(self, transport: JLinkTransport, raw_arguments: list[str]) -> str:
        try:
            values = [int(item, 0) for item in raw_arguments if item]
        except ValueError as error:
            raise JLinkError(f"HPM debug 参数无效: {error}") from error
        if not values:
            raise JLinkError("HPM debug 缺少操作码")
        op = values[0]
        record = {
            "v": 1,
            "op": op,
            "rc": 0,
            "issued": 0,
            "cleanup": 0,
            "value": 0,
            "dmstatus": 0,
            "state": 2 if transport.halted() else 1,
            "slot": 0,
            "tdata1": 0,
            "tdata2": 0,
            "xlen": 32,
            "hart": 0,
            "max_slot": 7,
        }

        def result(rc: int = 0, *, issued: int = 0) -> str:
            record["rc"] = rc
            record["issued"] = issued
            return "HPM_DEBUG " + json.dumps(record, separators=(",", ":"))

        if op == 0:
            # Every advertised action is mapped by this bridge.
            record["value"] = 0x1FF
            return result()
        if op == 1:
            return result()
        if op in (2, 3, 4):
            if op == 2:
                transport.halt()
                record["state"] = 2
                return result()
            if op == 3:
                transport.resume()
                record["state"] = 1
                return result()
            if not transport.halted():
                return result(-7)
            transport.step()
            record["state"] = 2
            return result()
        if op in (5, 6):
            if len(values) < 3:
                return result(-1)
            kind, number = values[1], values[2]
            index = self._riscv_register_index(kind, number)
            if index is None:
                return result(-3)
            if not transport.halted():
                return result(-7)
            if op == 5:
                record["value"] = transport.register_read(index)
                return result()
            if len(values) < 4:
                return result(-1)
            try:
                transport.register_write(index, values[3])
            except JLinkError:
                return result(-4, issued=1)
            return result(issued=1)
        if op in (7, 8, 9):
            if len(values) < 2:
                return result(-1)
            slot = values[1]
            record["slot"] = slot
            if not 0 <= slot <= 7:
                return result(-1)
            entry = self._breakpoints.get(slot)
            if op == 7:
                if entry is not None:
                    record["tdata1"] = 1
                    record["tdata2"] = entry[0]
                return result()
            if len(values) < 3:
                return result(-1)
            address = values[2]
            if op == 8:
                if entry is not None:
                    return result(0 if entry[0] == address else -8)
                try:
                    handle = transport.breakpoint_set(address)
                except JLinkError:
                    return result(-4, issued=1)
                self._breakpoints[slot] = (address, handle)
                record["tdata1"] = 1
                record["tdata2"] = address
                return result(issued=1)
            if entry is None or entry[0] != address:
                return result(-8)
            try:
                transport.breakpoint_clear(entry[1])
            except JLinkError:
                return result(-4, issued=1)
            self._breakpoints.pop(slot, None)
            return result(issued=1)
        return result(-3)

    @staticmethod
    def _riscv_register_index(kind: int, number: int) -> Optional[int]:
        """Map HPM_DEBUG register selectors to J-Link RISC-V indices."""
        if kind == 0:
            if number == 32:
                return 0x1080  # J-Link names the PC "PC" at 0x1080
            if 0 <= number <= 31:
                return 0x1000 + number
            return None
        if kind == 1:
            if 0 <= number <= 0xFFF:
                return number
            return None
        return None


def _hex_dump(address: int, data: bytes) -> str:
    lines = []
    for offset in range(0, len(data), 16):
        chunk = data[offset:offset + 16]
        lines.append(
            f"{address + offset:08X} " + " ".join(f"{value:02X}" for value in chunk)
        )
    return "\n".join(lines)
