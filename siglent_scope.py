"""SIGLENT SDS1000X HD identification, settings, and calibrated waveform reads."""

from __future__ import annotations

from dataclasses import dataclass
import math
import re
import struct
import time

import numpy as np

from scope_network import Adapter, discover, open_transport, wired_adapters


MODEL = re.compile(r"SDS1[12]0([24])X\s*HD", re.IGNORECASE)
FRAME_POINTS = 40000
MAX_BLOCK_BYTES = 4 * 1024 * 1024
TIMEBASE_STEPS = tuple(m * 10.0**n for n in range(-9, 3) for m in (1, 2, 5)) + (1000.0,)
INPUT_SCALE_STEPS = (0.0005,) + tuple(m * 10.0**n for n in range(-3, 1) for m in (1, 2, 5)) + (10.0,)


class ScopeError(Exception):
    pass


class ScpiProtocolError(ScopeError):
    """The response stream cannot safely be reused."""


class Scpi:
    def __init__(self, transport):
        self.transport = transport
        self.buffer = bytearray()

    def send(self, command: str) -> None:
        self.transport.sendall(command.encode("ascii") + b"\n")

    def fill(self, deadline: float) -> None:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("等待示波器响应超时")
        self.buffer.extend(self.transport.receive(remaining))

    def query(self, command: str, timeout: float = 1.5) -> str:
        self.send(command)
        deadline = time.monotonic() + timeout
        while True:
            self.buffer[:] = self.buffer.lstrip(b"\r\n")
            end = self.buffer.find(b"\n")
            if end >= 0:
                response = bytes(self.buffer[:end]).decode("ascii").strip()
                del self.buffer[:end + 1]
                return response
            if len(self.buffer) > 2048:
                raise ScpiProtocolError("收到无效的 SCPI 文本响应")
            self.fill(deadline)

    def binary(self, command: str) -> bytes:
        self.send(command)
        deadline = time.monotonic() + 4
        while True:
            marker = self.buffer.find(b"#")
            if marker >= 0 and len(self.buffer) >= marker + 2:
                break
            if len(self.buffer) > 256:
                raise ScpiProtocolError("示波器返回的波形块缺少长度头")
            self.fill(deadline)
        digits = self.buffer[marker + 1] - ord("0")
        if not 1 <= digits <= 9:
            raise ScpiProtocolError("示波器返回的波形块长度头无效")
        start = marker + 2 + digits
        while len(self.buffer) < start:
            self.fill(deadline)
        size = self.buffer[marker + 2:start]
        if not size.isdigit() or int(size) > MAX_BLOCK_BYTES:
            raise ScpiProtocolError("示波器返回的波形数据长度超出预期")
        end = start + int(size)
        while len(self.buffer) < end:
            self.fill(deadline)
        result = bytes(self.buffer[start:end])
        del self.buffer[:end]
        return result


@dataclass(frozen=True)
class Channel:
    enabled: bool
    scale: float
    offset: float
    unit: str


@dataclass(frozen=True)
class Settings:
    timebase: float
    sample_rate: float
    trigger_status: str
    trigger_mode: str
    trigger_type: str
    trigger_source: str
    trigger_level: float | None
    channels: dict[int, Channel]

    @property
    def analog_trigger_channel(self) -> Channel | None:
        if self.trigger_type == "EDGE":
            return next((channel for index, channel in self.channels.items()
                         if self.trigger_source == f"C{index}"), None)
        return None


@dataclass(frozen=True)
class Waveform:
    channel: int
    seconds: np.ndarray
    volts: np.ndarray
    record_points: int
    sample_step: int
    interval: float
    unit: str
    minimum: float
    maximum: float
    mean: float
    rms: float
    frequency: float | None


def waveform_from_blocks(channel: int, preamble: bytes, data: bytes, unit: str) -> Waveform:
    if len(preamble) < 332 or not preamble.startswith(b"WAVEDESC"):
        raise ScopeError("示波器的波形描述格式无效")
    order = ">" if preamble[34:36] in (b"\x00\x01", b"\x01\x00") else "<"
    comm_type = struct.unpack_from(order + "h", preamble, 32)[0]
    if comm_type not in (0, 1) or len(data) % (comm_type + 1):
        raise ScopeError("示波器的采样格式无效")
    points = struct.unpack_from(order + "i", preamble, 116)[0]
    first, step = struct.unpack_from(order + "ii", preamble, 132)
    scale, offset, codes_per_division = struct.unpack_from(order + "fff", preamble, 156)
    interval = struct.unpack_from(order + "f", preamble, 176)[0]
    probe = struct.unpack_from(order + "f", preamble, 328)[0]
    if min(scale, codes_per_division, interval, probe) <= 0 or not all(
        math.isfinite(value) for value in (scale, offset, codes_per_division, interval, probe)
    ) or points < 1 or step < 1 or first < 0:
        raise ScopeError("示波器的波形标定参数无效")
    codes = np.frombuffer(data, dtype=order + "i2" if comm_type else "i1")
    if codes.size == 0:
        raise ScopeError("示波器暂时没有可读取的波形")
    volts = (codes.astype(float) * (scale / codes_per_division) - offset) * probe
    seconds = (first + np.arange(codes.size) * step) * interval
    return Waveform(
        channel, seconds, volts, points, step, interval, unit,
        float(volts.min()), float(volts.max()), float(volts.mean()),
        float(np.sqrt(np.mean(volts * volts))), estimate_frequency(volts, step * interval),
    )


def estimate_frequency(volts: np.ndarray, interval: float) -> float | None:
    low, high = np.quantile(volts, (0.05, 0.95))
    span = high - low
    if span <= 0:
        return None
    center = (high + low) / 2
    distance = 0.17 * span
    outside = np.flatnonzero(np.abs(volts - center) > distance)
    upper = volts[outside] > center
    rising = outside[1:][~upper[:-1] & upper[1:]]
    periods = np.diff(rising)
    if periods.size < 2:
        return None
    period = np.median(periods)
    if period < 12 or np.max(np.abs(periods - period)) > max(2, period * 0.04):
        return None
    return float(1 / (period * interval))


class SiglentScope:
    def __init__(self, adapter: Adapter, ip: str, mac: bytes | None = None):
        self.ip = ip
        self.adapter = adapter
        self.transport, self.transport_name = open_transport(adapter, ip, mac)
        self.scpi = Scpi(self.transport)
        self.transfer_original: dict[str, str] = {}
        self.transfer_current: dict[str, str] = {}
        try:
            response = self.scpi.query("*IDN?", timeout=1.0)
            fields = response.split(",")
            if len(fields) < 4 or "SIGLENT" not in fields[0].upper():
                raise ScopeError(f"{ip} 未返回可识别的 SIGLENT 示波器型号")
            self.model = fields[1].strip()
            match = MODEL.fullmatch(self.model)
            if not match:
                raise ScopeError(f"发现 {self.model}，此版本支持 SIGLENT SDS1000X HD 系列")
            self.channel_count = int(match[1])
            self.firmware = fields[3].strip()
        except Exception:
            self.transport.close()
            raise

    def settings(self) -> Settings:
        query = self.scpi.query
        timebase = float(query(":TIM:SCAL?"))
        sample_rate = float(query(":ACQ:SRAT?"))
        status = query(":TRIG:STAT?")
        mode = query(":TRIG:MODE?").upper()
        kind = query(":TRIG:TYPE?").upper()
        source = query(":TRIG:EDGE:SOUR?").upper() if kind == "EDGE" else ""
        level = float(query(":TRIG:EDGE:LEV?")) if kind == "EDGE" else None
        channels = {}
        for index in range(1, self.channel_count + 1):
            prefix = f":CHAN{index}:"
            channels[index] = Channel(
                query(prefix + "SWIT?").upper() == "ON",
                float(query(prefix + "SCAL?")),
                float(query(prefix + "OFFS?")),
                query(prefix + "UNIT?"),
            )
        return Settings(timebase, sample_rate, status, mode, kind, source, level, channels)

    def trigger_status(self) -> str:
        return self.scpi.query(":TRIG:STAT?")

    def set_transfer(self, key: str, value: str) -> None:
        if self.transfer_current[key] != value:
            self.scpi.send(f":WAV:{key} {value}")
            actual = self.scpi.query(f":WAV:{key}?").upper()
            self.transfer_current[key] = actual
            if actual != value:
                raise ScopeError(f"示波器未接受波形传输设置 {key} {value}（实际 {actual}）")

    def read_waveform(self, index: int, unit: str, *, still_requested=lambda: True) -> Waveform | None:
        points = int(float(self.scpi.query(":ACQ:POIN?")))
        if points <= 0:
            return None
        if not self.transfer_original:
            self.transfer_original = {
                key: self.scpi.query(f":WAV:{key}?").upper()
                for key in ("SOUR", "WIDT", "STAR", "POIN", "INT")
            }
            self.transfer_current = self.transfer_original.copy()
        step = max(1, math.ceil(points / FRAME_POINTS))
        self.set_transfer("SOUR", f"C{index}")
        self.set_transfer("WIDT", "WORD")
        self.set_transfer("STAR", "0")
        self.set_transfer("POIN", "0")
        self.set_transfer("INT", str(step))
        if not still_requested():
            return None
        preamble = self.scpi.binary(":WAV:PRE?")
        if not preamble or not still_requested():
            return None
        data = self.scpi.binary(":WAV:DATA?")
        if not data:
            return None
        return waveform_from_blocks(index, preamble, data, unit)

    def set_channel_enabled(self, index: int, enabled: bool) -> Settings:
        state = "ON" if enabled else "OFF"
        self.scpi.send(f":CHAN{index}:SWIT {state}")
        self.scpi.query("*OPC?")
        return self.settings()

    def step_target(self, settings: Settings, index: int, field: str, direction: int) -> float | None:
        channel = settings.channels[index]
        if field == "timebase":
            return next_step(TIMEBASE_STEPS, settings.timebase, direction)
        if field == "scale":
            prefix = f":CHAN{index}:"
            probe = float(self.scpi.query(prefix + "PROB?"))
            is_50_ohm = self.scpi.query(prefix + "IMP?").upper().startswith("FIFT")
            steps = tuple(scale * probe for scale in INPUT_SCALE_STEPS if not is_50_ohm or scale <= 1)
            return next_step(steps, channel.scale, direction)
        if field == "offset":
            return channel.offset + direction * channel.scale / 10
        source = settings.analog_trigger_channel
        if source is None or settings.trigger_level is None:
            return None
        excursion = 4.1 * source.scale
        target = settings.trigger_level + direction * source.scale / 10
        return max(-excursion - source.offset, min(excursion - source.offset, target))

    def apply(
        self, index: int, changes: dict[str, float | str], *, step: tuple[str, int] | None = None,
    ) -> tuple[Settings, list[str]]:
        before = self.settings()
        channel = before.channels[index]
        prefix = f":CHAN{index}:"
        commands = {
            "timebase": (":TIM:SCAL", "水平时基", before.timebase),
            "scale": (prefix + "SCAL", "电压档位", channel.scale),
            "offset": (prefix + "OFFS", "垂直偏移", channel.offset),
            "enabled": (prefix + "SWIT", "通道开关", "ON" if channel.enabled else "OFF"),
            "trigger_source": (":TRIG:EDGE:SOUR", "触发源", before.trigger_source),
            "trigger_level": (":TRIG:EDGE:LEV", "触发电平", before.trigger_level),
            "trigger_mode": (":TRIG:MODE", "触发模式", before.trigger_mode),
        }
        if step is not None:
            field, direction = step
            _, label, current = commands[field]
            target = self.step_target(before, index, field, direction)
            if target is None or same_setting(current, target):
                return before, [f"{label}没有可继续调节的档位"]
            changes = {field: target}
        errors = []
        pending = {}
        for key, (command, label, original) in commands.items():
            if key not in changes:
                continue
            target = changes[key]
            if isinstance(target, (float, int)):
                if not math.isfinite(target) or (key in ("timebase", "scale") and target <= 0):
                    errors.append(f"{label}数值无效")
                    continue
                argument = f"{target:.9E}"
            else:
                allowed = {
                    "enabled": {"ON", "OFF"},
                    "trigger_mode": {"AUTO", "NORM", "SING"},
                    "trigger_source": {f"C{i}" for i in before.channels},
                }
                if target not in allowed.get(key, ()):
                    errors.append(f"{label}选项无效")
                    continue
                argument = target
            if key in ("trigger_source", "trigger_level") and before.trigger_type != "EDGE":
                errors.append(f"{label}只能在边沿触发模式下修改")
                continue
            if same_setting(original, target):
                continue
            self.scpi.send(f"{command} {argument}")
            self.scpi.query("*OPC?")
            pending[key] = (label, target)
        after = self.settings()
        actual_channel = after.channels[index]
        actual = {
            "timebase": after.timebase,
            "scale": actual_channel.scale,
            "offset": actual_channel.offset,
            "enabled": "ON" if actual_channel.enabled else "OFF",
            "trigger_source": after.trigger_source,
            "trigger_level": after.trigger_level,
            "trigger_mode": after.trigger_mode,
        }
        for key, (label, target) in pending.items():
            if not same_setting(actual[key], target):
                errors.append(f"{label}实际为 {actual[key]}，目标为 {target}")
        return after, errors

    def close(self, restore: bool = True) -> None:
        try:
            if restore and self.transfer_original:
                # Restore the source before its selection and transfer width.
                for key, value in self.transfer_original.items():
                    self.set_transfer(key, value)
        finally:
            self.transport.close()


def same_setting(actual, target) -> bool:
    if isinstance(target, (float, int)):
        return actual is not None and math.isclose(actual, target, rel_tol=0.001, abs_tol=1e-15)
    if target in ("NORM", "SING"):
        return str(actual).startswith(target)
    return actual == target


def next_step(steps: tuple[float, ...], current: float, direction: int) -> float | None:
    candidates = steps if direction > 0 else reversed(steps)
    return next((value for value in candidates
                 if (value - current) * direction > 0 and not same_setting(current, value)), None)


def connect_scope(address: str | None, previous: str | None = None, notify=lambda _: None) -> SiglentScope:
    adapters = wired_adapters()
    if not adapters:
        raise OSError("没有检测到已接通的物理有线网口")
    details = []
    for candidate in dict.fromkeys(ip for ip in (address, previous) if ip):
        for adapter in adapters:
            notify(f"正在通过 {adapter.name} 连接 {candidate}")
            try:
                return SiglentScope(adapter, candidate)
            except ScopeError:
                if address:
                    raise
            except (OSError, ValueError) as error:
                details.append(str(error))
        if address:
            raise OSError(details[-1] if details else f"无法连接 {address}")
    for adapter in adapters:
        notify(f"正在发现 {adapter.name} 上的仪器")
        for candidate, mac in discover(adapter, seconds=5):
            try:
                return SiglentScope(adapter, candidate, mac)
            except (OSError, ScopeError, ValueError):
                continue
    raise OSError("未发现兼容的示波器。可输入示波器 LAN 页面上的 IPv4 地址后连接。")


class WaveformNotReady(ScopeError):
    """The enabled channel did not return a captured waveform."""


def acquire_waveform(scope: SiglentScope, channel: int, wait_seconds: float = 3.0) -> Waveform:
    """Read a captured frame from an enabled channel, without arming a new acquisition."""
    if not math.isfinite(wait_seconds) or wait_seconds < 0:
        raise ValueError("等待时间必须是有限的非负数")
    current = scope.settings().channels.get(channel)
    if current is None:
        raise ValueError(f"示波器没有 C{channel} 通道")
    if not current.enabled:
        raise ScopeError(f"C{channel} 已关闭")

    deadline = time.monotonic() + wait_seconds
    while True:
        frame = scope.read_waveform(channel, current.unit)
        if frame is not None:
            return frame
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise WaveformNotReady(f"C{channel} 在等待时间内未返回采集数据")
        time.sleep(min(0.15, remaining))
