"""J-Link host adapters: probe ids, bridge commands, sampling and flashing."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from mklink.cmsis_dap.models import ImageInspection, ImageSegment
from mklink.cmsis_dap.probes import list_flash_probes
from mklink.jlink.bridge import JLinkBridge
from mklink.jlink.flash import JLinkFlashBackend
from mklink.jlink.transport import JLinkTransport, jlink_device_name
from mklink.jlink.watch import JLinkWatchSession


class FakeTransport:
    def __init__(self) -> None:
        self.serial = "123"
        self.device_name = "HPM6E6YxGNx"
        self.speed_khz = 4000
        self.connected = True
        self._idcode = 0x1000563D
        self._halted = False
        self.memory: dict[int, bytearray] = {}
        self.registers: dict[int, int] = {0x1080: 0x80001234}
        self.breakpoints: dict[int, int] = {}
        self.calls = []
        self.flashed = None
        self.reset_calls = 0
        self.flash_error = None

    @property
    def idcode(self):
        return self._idcode

    def close(self):
        self.connected = False

    def set_speed_khz(self, speed_khz):
        self.speed_khz = speed_khz
        return speed_khz

    def memory_read(self, address, size):
        self.calls.append(("read", address, size))
        data = bytes(self.memory.get(address, bytearray(size)))[:size]
        return data + b"\x00" * (size - len(data))

    def memory_write(self, address, data):
        self.calls.append(("write", address, bytes(data)))
        bucket = self.memory.setdefault(address, bytearray())
        if len(bucket) < len(data):
            bucket.extend(b"\x00" * (len(data) - len(bucket)))
        bucket[: len(data)] = data

    def halt(self):
        self._halted = True
        return True

    def halted(self):
        return self._halted

    def resume(self):
        self._halted = False

    def step(self):
        return None

    def reset(self, *, halt=False):
        self.reset_calls += 1
        self._halted = halt

    def register_read(self, index):
        return self.registers.get(index, 0)

    def register_write(self, index, value):
        self.registers[index] = value

    def breakpoint_set(self, address):
        handle = len(self.breakpoints)
        self.breakpoints[handle] = address
        return handle

    def breakpoint_clear(self, handle):
        self.breakpoints.pop(handle, None)

    def breakpoint_find(self, address):
        return next((handle for handle, value in self.breakpoints.items() if value == address), -1)

    def flash_file(self, path, address, progress=None):
        if self.flash_error:
            raise self.flash_error
        self.flashed = (str(path), int(address))
        if progress:
            progress("Flash", "50%", 50)
        return 1024

    def erase_chip(self):
        return 0

    def rtt_start(self, address=None):
        return 1

    def rtt_stop(self):
        return None

    def rtt_up_channels(self):
        return 1


def make_bridge() -> tuple[JLinkBridge, FakeTransport]:
    bridge = JLinkBridge("jlink:123", part_number="HPM6E6YIGN", interface="JTAG", speed_khz=10000)
    transport = FakeTransport()
    bridge._transport = transport
    bridge._firmware_capabilities = bridge._capabilities()
    from mklink._types import DeviceState

    bridge._ctx.state = DeviceState.READY
    bridge._ctx.idcode = transport.idcode
    bridge._ctx.swd_clock_hz = 10_000_000
    bridge._ctx.clock_interface = "JTAG"
    return bridge, transport


def test_jlink_device_names_follow_segger_package_naming():
    assert jlink_device_name("HPM6E6YIGN") == "HPM6E6YxGNx"
    assert jlink_device_name("HPM6750IVM") == "HPM6750xVMx"
    assert jlink_device_name("HPM6E6YxGNx") == "HPM6E6YxGNx"
    assert jlink_device_name("stm32f103rc") is None


def test_flash_probe_listing_prefixes_jlink_serial():
    emulator = SimpleNamespace(serial="123", product="J-Link Pro", firmware="")
    records = list_flash_probes([], jlink_emulators=[emulator])
    assert [(record.unique_id, record.vendor_name) for record in records] == [
        ("jlink:123", "SEGGER")
    ]


def test_bridge_clock_ack_updates_context_and_speed():
    from mklink.capture_clock import acknowledge_clock

    bridge, transport = make_bridge()
    response = bridge.send_command("cmd.set_swd_clock(20000000)")

    assert transport.speed_khz == 20000
    assert "JTAG profile=20000000" in response
    result = acknowledge_clock(bridge, 20_000_000, response)
    assert result["interface"] == "JTAG"
    assert bridge._ctx.swd_clock_hz == 20_000_000
    assert bridge._ctx.clock_apply_state == "applied"


def test_bridge_memory_and_reset_commands():
    bridge, transport = make_bridge()
    transport.memory[0x80000000] = bytearray(b"\x01\x02\x03\x04")

    bridge.send_command("cmd.write_ram(0x20000000, 0xAA, 0xBB, 0xCC, 0xDD)")
    assert transport.memory[0x20000000] == bytearray(b"\xAA\xBB\xCC\xDD")

    dump = bridge.send_command("cmd.read_ram(0x80000000, 4)")
    assert dump.split()[-4:] == ["01", "02", "03", "04"]

    response = bridge.send_command("print('MKLINK_RESET_RC=' + str(cmd.reset_target(1)))")
    assert response == "MKLINK_RESET_RC=0"
    assert transport.reset_calls == 1


def test_bridge_rejects_mklink_only_commands_with_reason():
    bridge, _transport = make_bridge()
    with pytest.raises(Exception, match="供电"):
        bridge.send_command("cmd.set_power_on(3300)")


def test_hpm_debug_register_and_breakpoint_records():
    import json

    bridge, transport = make_bridge()
    assert json.loads(bridge.send_command("hpm.debug_version()")) == 1

    capabilities = json.loads(bridge.send_command("hpm.debug(0)")[len("HPM_DEBUG "):])
    assert capabilities["value"] & 0x1FF == 0x1FF
    assert capabilities["max_slot"] == 7

    halted = json.loads(bridge.send_command("hpm.debug(2)")[len("HPM_DEBUG "):])
    assert halted["state"] == 2 and transport.halted()

    pc = json.loads(bridge.send_command("hpm.debug(5,0,32)")[len("HPM_DEBUG "):])
    assert pc["value"] == 0x80001234

    assert json.loads(bridge.send_command("hpm.debug(8,3,0x80001234)")[len("HPM_DEBUG "):])["rc"] == 0
    query = json.loads(bridge.send_command("hpm.debug(7,3)")[len("HPM_DEBUG "):])
    assert query["tdata1"] == 1 and query["tdata2"] == 0x80001234
    assert json.loads(bridge.send_command("hpm.debug(9,3,0x80001234)")[len("HPM_DEBUG "):])["rc"] == 0
    clears = json.loads(bridge.send_command("hpm.debug(9,3,0x80001234)")[len("HPM_DEBUG "):])
    assert clears["rc"] == -8


def test_watch_session_emits_complete_frames():
    bridge, transport = make_bridge()
    transport.memory[0x20000000] = bytearray(b"\x01\x00\x00\x00\x02\x00\x00\x00")
    session = JLinkWatchSession(bridge, [(0x20000000, 8)], 0.001)
    session.start()
    try:
        deadline = time.monotonic() + 1.0
        frames = []
        while time.monotonic() < deadline and len(frames) < 5:
            frames.extend(session.read_frames())
            time.sleep(0.005)
    finally:
        session.stop()
    assert frames
    assert frames[0]["regions"] == [(0, b"\x01\x00\x00\x00\x02\x00\x00\x00")]
    assert all(frame["timestamp_us"] > 0 for frame in frames)


def test_flash_backend_programs_and_verifies(tmp_path):
    payload = b"\x01\x02\x03\x04"
    image_path = tmp_path / "app.bin"
    image_path.write_bytes(payload)
    image = ImageInspection(
        image_id="img",
        file_name="app.bin",
        file_path=str(image_path),
        format="bin",
        size=len(payload),
        start=0x80000000,
        end=0x80000004,
        segments=(ImageSegment(0x80000000, len(payload)),),
        base_address=0x80000000,
    )
    backend = JLinkFlashBackend()
    bridge, transport = make_bridge()
    backend._transport = transport
    progress = []
    backend.program(image, progress_callback=progress.append)
    assert transport.flashed == (str(image_path), 0x80000000)
    assert progress == [pytest.approx(0.5)]

    transport.memory[0x80000000] = bytearray(payload)
    backend.verify(image)

    transport.memory[0x80000000] = bytearray(b"\x01\x02\x03\x05")
    with pytest.raises(Exception, match="读回校验失败"):
        backend.verify(image)


def test_routing_selects_jlink_backend_for_hpm_and_strips_prefix_for_pyocd():
    from mklink.cmsis_dap.backend import RoutingFlashBackend

    used = []

    class Backend:
        def __init__(self, name):
            self.name = name

        def connect(self, probe, target, frequency, **kwargs):
            used.append((self.name, probe, kwargs.get("reset_mode")))

        def disconnect(self):
            pass

    routing = RoutingFlashBackend(
        pyocd_factory=lambda: Backend("pyocd"),
        hpm_factory=lambda: Backend("hpm"),
        jlink_factory=lambda: Backend("jlink"),
    )
    routing.connect(probe="jlink:123", target="HPM6E6YIGN", frequency=10_000_000)
    routing.connect(probe="usb-abcdef", target="HPM6E6YIGN", frequency=10_000_000)
    routing.connect(probe="jlink:123", target="STM32F103RC", frequency=1_000_000)
    assert used == [
        ("jlink", "jlink:123", None),
        ("hpm", "usb-abcdef", None),
        ("pyocd", "123", None),
    ]

    with pytest.raises(Exception, match="供电"):
        routing.connect(
            probe="jlink:123",
            target="STM32F103RC",
            frequency=1_000_000,
            reset_mode="power-cycle",
        )


def test_rtt_start_waits_for_asynchronous_channel_table():
    from mklink.jlink.rtt import JLinkRTTSession

    bridge, transport = make_bridge()
    calls = []

    def up_channels():
        calls.append(1)
        return 0 if len(calls) < 3 else 3

    transport.rtt_up_channels = up_channels
    session = JLinkRTTSession(bridge, channel=0, channels=[0])
    result = session.start("0x0127F000")
    assert result["control_block_addr"] == "0x0127F000"
    assert result["up_buffer_count"] == 3
    assert len(calls) == 3
