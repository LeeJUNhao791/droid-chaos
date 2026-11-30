"""ADB transport abstraction: safe subprocess execution and deterministic mock simulation."""

from __future__ import annotations

from dataclasses import dataclass
import re
import subprocess
import time
from pathlib import Path
from typing import Any, Literal, Protocol, Sequence

from ._json import (
    parse_strict_json_bytes,
    read_json_snapshot,
    require_bool,
    require_int,
    require_object_fields,
    require_text,
)
from .errors import DroidChaosError, reject

MAX_MOCK_RULES = 256
MAX_MOCK_RESPONSES = 64
MAX_MOCK_OUTPUT_CHARS = 65_536
SERIAL_RE = re.compile(r"[A-Za-z0-9._:-]{1,128}", re.ASCII)


@dataclass(frozen=True)
class CommandResult:
    """Single executed ADB command result."""

    args: tuple[str, ...]
    full_command: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool
    start_ms: float
    end_ms: float
    duration_ms: float


class AdbTransport(Protocol):
    """Transport protocol implemented by SubprocessAdbTransport and MockAdbTransport."""

    execution_mode: Literal["real_adb", "mock_simulation"]
    timing_source: Literal["wall_clock", "simulated_clock"]
    serial: str

    def now_ms(self) -> float: ...

    def advance_ms(self, delta_ms: float) -> None: ...

    def check_device(self) -> CommandResult: ...

    def run(self, args: Sequence[str], *, timeout_ms: int) -> CommandResult: ...


def validate_serial(serial: str, *, error_code: str = "E_ARGUMENT") -> str:
    """Validate ADB device serial to prevent whitespace, NUL, or option-flag injection."""
    if not isinstance(serial, str) or not serial.strip() or "\0" in serial:
        reject(error_code, f"Invalid ADB serial {serial!r}", "serial")
    if serial.startswith("-") or SERIAL_RE.fullmatch(serial) is None:
        reject(error_code, f"Invalid ADB serial {serial!r}", "serial")
    return serial


def _validate_args(args: Sequence[str]) -> tuple[str, ...]:
    if not args:
        reject("E_ARGUMENT", "ADB command arguments must not be empty", "adb")
    cleaned: list[str] = []
    for index, item in enumerate(args):
        if not isinstance(item, str) or "\0" in item:
            reject("E_ARGUMENT", f"Invalid ADB argument at index {index}", "adb")
        cleaned.append(item)
    return tuple(cleaned)


class SubprocessAdbTransport:
    """Physical/emulator ADB transport invoking `adb -s <serial>` with shell=False."""

    execution_mode: Literal["real_adb", "mock_simulation"] = "real_adb"
    timing_source: Literal["wall_clock", "simulated_clock"] = "wall_clock"

    def __init__(self, serial: str, *, adb_bin: str = "adb") -> None:
        self.serial = validate_serial(serial)
        if not isinstance(adb_bin, str) or not adb_bin.strip() or "\0" in adb_bin:
            reject("E_ARGUMENT", "Invalid ADB executable path", "adb_bin")
        self.adb_bin = adb_bin
        self._origin_ns = time.monotonic_ns()
        self.command_log: list[CommandResult] = []

    def now_ms(self) -> float:
        return round((time.monotonic_ns() - self._origin_ns) / 1_000_000.0, 3)

    def advance_ms(self, delta_ms: float) -> None:
        if delta_ms > 0:
            time.sleep(delta_ms / 1000.0)

    def run(self, args: Sequence[str], *, timeout_ms: int) -> CommandResult:
        cmd_args = _validate_args(args)
        argv = (self.adb_bin, "-s", self.serial, *cmd_args)
        start_ms = self.now_ms()
        try:
            completed = subprocess.run(
                argv,
                shell=False,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(timeout_ms, 1) / 1000.0,
                check=False,
            )
            end_ms = self.now_ms()
            result = CommandResult(
                args=cmd_args,
                full_command=argv,
                returncode=completed.returncode,
                stdout=completed.stdout.strip(),
                stderr=completed.stderr.strip(),
                timed_out=False,
                start_ms=start_ms,
                end_ms=end_ms,
                duration_ms=round(max(end_ms - start_ms, 0.0), 3),
            )
        except subprocess.TimeoutExpired as exc:
            end_ms = self.now_ms()
            stdout = exc.stdout if isinstance(exc.stdout, str) else (
                exc.stdout.decode("utf-8", errors="replace") if exc.stdout else ""
            )
            stderr = exc.stderr if isinstance(exc.stderr, str) else (
                exc.stderr.decode("utf-8", errors="replace") if exc.stderr else ""
            )
            result = CommandResult(
                args=cmd_args,
                full_command=argv,
                returncode=-1,
                stdout=stdout.strip(),
                stderr=stderr.strip(),
                timed_out=True,
                start_ms=start_ms,
                end_ms=end_ms,
                duration_ms=round(max(end_ms - start_ms, 0.0), 3),
            )
        except OSError as exc:
            raise DroidChaosError(
                "E_ADB_MISSING",
                f"Failed to launch ADB executable {self.adb_bin!r}: {exc}",
                "adb",
            ) from exc
        self.command_log.append(result)
        return result

    def check_device(self) -> CommandResult:
        result = self.run(("get-state",), timeout_ms=10_000)
        if result.timed_out or result.returncode != 0 or result.stdout.strip() != "device":
            detail = result.stdout.strip() or result.stderr.strip() or "unknown state"
            raise DroidChaosError(
                "E_ADB_UNAVAILABLE",
                f"ADB target {self.serial!r} is unavailable (state={detail!r})",
                "adb",
            )
        return result


def _validate_mock_response(raw: Any, path: str) -> dict[str, Any]:
    require_object_fields(
        raw,
        required=("returncode", "stdout", "stderr"),
        optional=("latency_ms", "timed_out"),
        path=path,
    )
    returncode = require_int(raw["returncode"], path + ".returncode", minimum=-255, maximum=255)
    stdout = raw["stdout"]
    stderr = raw["stderr"]
    for field_name, text in (("stdout", stdout), ("stderr", stderr)):
        if not isinstance(text, str) or "\0" in text:
            reject("E_SCHEMA", f"{field_name} must be a string without NUL bytes", f"{path}.{field_name}")
        if len(text) > MAX_MOCK_OUTPUT_CHARS:
            reject("E_LIMIT", f"{field_name} exceeds {MAX_MOCK_OUTPUT_CHARS} chars", f"{path}.{field_name}")
    latency_ms = (
        require_int(raw["latency_ms"], path + ".latency_ms", minimum=0, maximum=600_000)
        if "latency_ms" in raw
        else 10
    )
    timed_out = require_bool(raw["timed_out"], path + ".timed_out") if "timed_out" in raw else False
    return {
        "returncode": returncode,
        "stdout": stdout,
        "stderr": stderr,
        "latency_ms": latency_ms,
        "timed_out": timed_out,
    }


def _validate_arg_list(value: Any, path: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not value:
        reject("E_SCHEMA", "Expected non-empty argument string array", path)
    if len(value) > 64:
        reject("E_LIMIT", "Argument list exceeds 64 items", path)
    items: list[str] = []
    for idx, item in enumerate(value):
        if not isinstance(item, str) or not item or "\0" in item:
            reject("E_SCHEMA", "Argument token must be a non-empty string without NUL", f"{path}[{idx}]")
        items.append(item)
    return tuple(items)


def validate_mock_fixture(raw: Any) -> dict[str, Any]:
    """Validate a deterministic synthetic mock-device fixture JSON v1."""
    require_object_fields(
        raw,
        required=("schema_version", "fixture_kind", "serial", "command_rules"),
        optional=("description", "device_state", "default_response"),
        path="$",
    )
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        reject("E_SCHEMA", "schema_version must be integer 1", "$.schema_version")
    fixture_kind = require_text(raw["fixture_kind"], "$.fixture_kind", max_len=64)
    if fixture_kind != "synthetic_mock_device":
        reject("E_SCHEMA", "fixture_kind must be 'synthetic_mock_device'", "$.fixture_kind")
    serial = validate_serial(raw["serial"], error_code="E_SCHEMA")
    device_state = (
        require_text(raw["device_state"], "$.device_state", max_len=64)
        if "device_state" in raw
        else "device"
    )
    rules_raw = raw["command_rules"]
    if not isinstance(rules_raw, list):
        reject("E_SCHEMA", "command_rules must be an array", "$.command_rules")
    if len(rules_raw) > MAX_MOCK_RULES:
        reject("E_LIMIT", f"command_rules exceeds {MAX_MOCK_RULES}", "$.command_rules")

    default_response = (
        _validate_mock_response(raw["default_response"], "$.default_response")
        if "default_response" in raw
        else {"returncode": 0, "stdout": "", "stderr": "", "latency_ms": 10, "timed_out": False}
    )

    rules: list[dict[str, Any]] = []
    for index, rule in enumerate(rules_raw):
        rpath = f"$.command_rules[{index}]"
        require_object_fields(
            rule,
            required=("responses",),
            optional=("match_args", "match_prefix", "repeat_last"),
            path=rpath,
        )
        has_exact = "match_args" in rule
        has_prefix = "match_prefix" in rule
        if has_exact == has_prefix:
            reject("E_SCHEMA", "Rule requires exactly one of match_args or match_prefix", rpath)
        responses_raw = rule["responses"]
        if not isinstance(responses_raw, list) or not responses_raw:
            reject("E_SCHEMA", "responses must be a non-empty array", rpath + ".responses")
        if len(responses_raw) > MAX_MOCK_RESPONSES:
            reject("E_LIMIT", f"responses exceeds {MAX_MOCK_RESPONSES}", rpath + ".responses")
        normalized_rule: dict[str, Any] = {
            "match_args": _validate_arg_list(rule["match_args"], rpath + ".match_args") if has_exact else None,
            "match_prefix": _validate_arg_list(rule["match_prefix"], rpath + ".match_prefix") if has_prefix else None,
            "responses": [_validate_mock_response(resp, f"{rpath}.responses[{i}]") for i, resp in enumerate(responses_raw)],
            "repeat_last": require_bool(rule["repeat_last"], rpath + ".repeat_last") if "repeat_last" in rule else True,
        }
        rules.append(normalized_rule)

    normalized: dict[str, Any] = {
        "schema_version": 1,
        "fixture_kind": fixture_kind,
        "serial": serial,
        "device_state": device_state,
        "default_response": default_response,
        "command_rules": rules,
    }
    if "description" in raw:
        normalized["description"] = require_text(raw["description"], "$.description", max_len=512)
    return normalized


class MockAdbTransport:
    """Deterministic offline mock ADB transport for simulation and unit tests."""

    execution_mode: Literal["real_adb", "mock_simulation"] = "mock_simulation"
    timing_source: Literal["wall_clock", "simulated_clock"] = "simulated_clock"

    def __init__(self, fixture: dict[str, Any], *, fixture_info: dict[str, Any] | None = None) -> None:
        self.fixture = validate_mock_fixture(fixture)
        self.fixture_info = fixture_info
        self.serial = self.fixture["serial"]
        self._clock_ms: float = 0.0
        self._rule_counts: dict[int, int] = {}
        self.command_log: list[CommandResult] = []

    @classmethod
    def from_file(cls, path: str | Path) -> MockAdbTransport:
        raw, info = read_json_snapshot(path)
        return cls(raw, fixture_info=info)

    @classmethod
    def from_bytes(cls, raw: bytes, location: str = "$") -> MockAdbTransport:
        return cls(parse_strict_json_bytes(raw, location))

    def now_ms(self) -> float:
        return round(self._clock_ms, 3)

    def advance_ms(self, delta_ms: float) -> None:
        if delta_ms > 0:
            self._clock_ms = round(self._clock_ms + delta_ms, 3)

    def _select_response(self, args: tuple[str, ...]) -> dict[str, Any]:
        best_idx: int | None = None
        best_score: tuple[int, int] = (-1, -1)
        for idx, rule in enumerate(self.fixture["command_rules"]):
            if rule["match_args"] is not None and rule["match_args"] == args:
                score = (2, len(args))
                if score > best_score:
                    best_score = score
                    best_idx = idx
            elif rule["match_prefix"] is not None:
                prefix = rule["match_prefix"]
                if len(args) >= len(prefix) and args[: len(prefix)] == prefix:
                    score = (1, len(prefix))
                    if score > best_score:
                        best_score = score
                        best_idx = idx
        if best_idx is None:
            return self.fixture["default_response"]
        rule = self.fixture["command_rules"][best_idx]
        count = self._rule_counts.get(best_idx, 0)
        self._rule_counts[best_idx] = count + 1
        responses = rule["responses"]
        if count < len(responses):
            return responses[count]
        if rule["repeat_last"]:
            return responses[-1]
        return self.fixture["default_response"]

    def run(self, args: Sequence[str], *, timeout_ms: int) -> CommandResult:
        cmd_args = _validate_args(args)
        argv = ("mock-adb", "-s", self.serial, *cmd_args)
        resp = self._select_response(cmd_args)
        start_ms = self.now_ms()
        timed_out = bool(resp["timed_out"]) or resp["latency_ms"] > timeout_ms
        if timed_out:
            duration = float(timeout_ms)
            returncode = -1
        else:
            duration = float(resp["latency_ms"])
            returncode = int(resp["returncode"])
        self.advance_ms(duration)
        end_ms = self.now_ms()
        result = CommandResult(
            args=cmd_args,
            full_command=argv,
            returncode=returncode,
            stdout=resp["stdout"].strip(),
            stderr=resp["stderr"].strip(),
            timed_out=timed_out,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=round(duration, 3),
        )
        self.command_log.append(result)
        return result

    def check_device(self) -> CommandResult:
        state = self.fixture["device_state"]
        start_ms = self.now_ms()
        self.advance_ms(1.0)
        end_ms = self.now_ms()
        result = CommandResult(
            args=("get-state",),
            full_command=("mock-adb", "-s", self.serial, "get-state"),
            returncode=0 if state == "device" else 1,
            stdout=state,
            stderr="" if state == "device" else f"error: device {state}",
            timed_out=False,
            start_ms=start_ms,
            end_ms=end_ms,
            duration_ms=1.0,
        )
        self.command_log.append(result)
        if state != "device":
            raise DroidChaosError(
                "E_ADB_UNAVAILABLE",
                f"Mock ADB target {self.serial!r} is unavailable (state={state!r})",
                "adb",
            )
        return result
