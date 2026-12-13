"""JSON command line interface for ScopeWorkbench."""

from __future__ import annotations

import argparse
from contextlib import closing
from dataclasses import asdict
import json
import math
import sys
from ipaddress import IPv4Address
from pathlib import Path

from siglent_scope import ScopeError, acquire_waveform, connect_scope


SCHEMA_VERSION = 1
SCOPE_FIELDS = ("timebase", "scale", "offset", "trigger_mode", "trigger_source", "trigger_level")


class UsageError(Exception):
    pass


class JsonArgumentParser(argparse.ArgumentParser):
    def error(self, message):
        raise UsageError(message)


def numeric(text: str) -> float:
    try:
        value = float(text)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected a number") from error
    if not math.isfinite(value):
        raise argparse.ArgumentTypeError("expected a finite number")
    return value


def ipv4(text: str) -> str:
    try:
        address = IPv4Address(text)
        if address.is_unspecified or address.is_multicast or address.is_loopback or int(address) == 0xffffffff:
            raise ValueError
        return str(address)
    except ValueError as error:
        raise argparse.ArgumentTypeError("expected the oscilloscope's unicast IPv4 address") from error


def parse_args(argv):
    parser = JsonArgumentParser(description="Control a SIGLENT SDS1000X HD scope and return JSON.")
    parser.add_argument("--ip", type=ipv4, help="Scope IPv4 address. Omit to discover on the wired link.")
    scope_ops = parser.add_subparsers(dest="operation", required=True)
    scope_ops.add_parser("status", help="Read scope and channel settings")
    scope_set = scope_ops.add_parser("set", help="Write settings and read them back")
    scope_set.add_argument("--channel", type=int, choices=range(1, 5), default=1)
    scope_set.add_argument("--timebase", type=numeric, metavar="SECONDS_PER_DIV")
    scope_set.add_argument("--scale", type=numeric, metavar="UNITS_PER_DIV")
    scope_set.add_argument("--offset", type=numeric)
    scope_set.add_argument("--trigger-mode", type=str.upper, choices=("AUTO", "NORM", "SING"))
    scope_set.add_argument("--trigger-source", type=str.upper, choices=("C1", "C2", "C3", "C4"))
    scope_set.add_argument("--trigger-level", type=numeric)
    switch = scope_ops.add_parser("channel", help="Turn a scope input on or off")
    switch.add_argument("channel", type=int, choices=range(1, 5))
    switch.add_argument("state", choices=("on", "off"))
    step = scope_ops.add_parser("step", help="Step a numeric setting up or down")
    step.add_argument("channel", type=int, choices=range(1, 5))
    step.add_argument("field", choices=("timebase", "scale", "offset", "trigger_level"))
    step.add_argument("direction", choices=("up", "down"))
    capture = scope_ops.add_parser("capture", help="Read the current frame, with optional sample export")
    capture.add_argument("--channel", type=int, choices=range(1, 5), default=1)
    capture.add_argument("--wait", type=numeric, default=3.0, metavar="SECONDS")
    capture.add_argument("--out", type=Path, metavar="NEW_JSON_FILE")
    return parser.parse_args(argv)


def specified(args, fields):
    return {field: getattr(args, field) for field in fields if getattr(args, field) is not None}


def export_capture(path, metadata, frame):
    target = path.absolute()
    payload = {
        "schema_version": SCHEMA_VERSION,
        **metadata,
        "time_s": frame.seconds.tolist(),
        "values": frame.volts.tolist(),
    }
    encoded = json.dumps(payload, separators=(",", ":"), allow_nan=False)
    with target.open("x", encoding="utf-8") as output:
        try:
            output.write(encoded)
            output.flush()
        except OSError:
            output.close()
            target.unlink(missing_ok=True)
            raise
    return str(target)


def run(args):
    changes = specified(args, SCOPE_FIELDS) if args.operation == "set" else {}
    if args.operation == "set" and not changes:
        raise UsageError("scope set requires at least one setting")
    if args.operation == "capture" and args.wait < 0:
        raise UsageError("--wait must be nonnegative")
    if args.operation == "capture" and args.out is not None and (args.out.exists() or args.out.is_symlink()):
        raise FileExistsError(f"波形文件已存在 {args.out.absolute()}")
    with closing(connect_scope(args.ip)) as scope:
        device = {"type": "scope", "model": scope.model, "ip": scope.ip, "firmware": scope.firmware}
        channel = getattr(args, "channel", 1)
        if channel > scope.channel_count:
            raise UsageError(f"{scope.model} has {scope.channel_count} analog channels")
        errors = []
        if args.operation == "status":
            result = asdict(scope.settings())
        elif args.operation == "set":
            settings, errors = scope.apply(channel, changes)
            result = asdict(settings)
        elif args.operation == "step":
            direction = 1 if args.direction == "up" else -1
            settings, errors = scope.apply(channel, {}, step=(args.field, direction))
            result = asdict(settings)
        elif args.operation == "channel":
            enabled = args.state == "on"
            settings = scope.set_channel_enabled(channel, enabled)
            result = asdict(settings)
            if settings.channels[channel].enabled != enabled:
                errors.append(f"C{channel} 通道状态与请求不同")
        else:
            frame = acquire_waveform(scope, channel, args.wait)
            result = {
                "channel": channel,
                "unit": frame.unit,
                "record_points": frame.record_points,
                "returned_points": int(frame.volts.size),
                "sample_step": frame.sample_step,
                "native_interval_s": frame.interval,
                "minimum": frame.minimum,
                "maximum": frame.maximum,
                "peak_to_peak": frame.maximum - frame.minimum,
                "mean": frame.mean,
                "rms": frame.rms,
                "frequency_hz": frame.frequency,
            }
    if args.operation == "capture" and args.out is not None:
        result["samples_file"] = export_capture(args.out, {**device, **result}, frame)
    return device, result, errors


def main(argv=None) -> int:
    response = {"schema_version": SCHEMA_VERSION}
    try:
        args = parse_args(argv)
        device, result, errors = run(args)
        response.update(ok=not errors, device=device, result=result)
        if errors:
            response.update(error={"kind": "readback_mismatch", "messages": errors})
    except UsageError as error:
        response.update(ok=False, error={"kind": "usage", "message": str(error)})
    except (ScopeError, OSError, ValueError) as error:
        response.update(ok=False, error={"kind": type(error).__name__, "message": str(error)})
    try:
        payload = json.dumps(response, ensure_ascii=True, allow_nan=False)
    except ValueError:
        response = {"schema_version": SCHEMA_VERSION, "ok": False,
                    "error": {"kind": "invalid_readback", "message": "仪器读回了非有限数值"}}
        payload = json.dumps(response, ensure_ascii=True)
    print(payload)
    if response["ok"]:
        return 0
    return 2 if response["error"]["kind"] == "usage" else 1


if __name__ == "__main__":
    sys.exit(main())
