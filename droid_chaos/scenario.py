"""Strict JSON v1 scenario loader and validator."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re
from typing import Any

from ._json import (
    parse_strict_json_bytes,
    read_json_snapshot,
    require_bool,
    require_int,
    require_object_fields,
    require_text,
)
from .errors import reject

MAX_STEPS = 64
MAX_TIMEOUT_MS = 300_000
MIN_TIMEOUT_MS = 100
MAX_RECOVERY_BUDGET_MS = 600_000

PACKAGE_NAME_RE = re.compile(
    r"[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+",
    re.ASCII,
)
ACTIVITY_RE = re.compile(
    r"(?:[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+/)?"
    r"\.?[A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)*",
    re.ASCII,
)
INSTALL_CODE_RE = re.compile(r"INSTALL_(?:FAILED|PARSE_FAILED)_[A-Z0-9_]+", re.ASCII)
TAG_FILTER_RE = re.compile(r"[A-Za-z0-9_.*:-]{1,128}", re.ASCII)

TRIM_LEVELS = (
    "RUNNING_MODERATE",
    "RUNNING_LOW",
    "RUNNING_CRITICAL",
    "UI_HIDDEN",
    "BACKGROUND",
    "MODERATE",
    "COMPLETE",
)
KILL_METHODS = ("am_force_stop", "am_kill", "am_crash")
AIRGAP_EXPECTATIONS = ("enabled", "disabled")
MATCH_MODES = ("substring", "regex")


@dataclass(frozen=True)
class ActionSpec:
    required: tuple[str, ...]
    optional: tuple[str, ...]
    default_timeout_ms: int


ACTION_SPECS: dict[str, ActionSpec] = {
    "airgap_enable": ActionSpec(required=(), optional=("settle_ms",), default_timeout_ms=15_000),
    "airgap_disable": ActionSpec(required=(), optional=("settle_ms",), default_timeout_ms=15_000),
    "assert_airgap": ActionSpec(
        required=(),
        optional=("expected", "require_validated_network"),
        default_timeout_ms=15_000,
    ),
    "process_kill": ActionSpec(
        required=(),
        optional=("method", "capture_logcat"),
        default_timeout_ms=15_000,
    ),
    "trim_memory": ActionSpec(
        required=(),
        optional=("level", "capture_logcat"),
        default_timeout_ms=15_000,
    ),
    "apk_upgrade": ActionSpec(
        required=("apk_path",),
        optional=("expected_version_code", "allow_test", "replace", "capture_logcat"),
        default_timeout_ms=120_000,
    ),
    "apk_downgrade_expect_reject": ActionSpec(
        required=("apk_path",),
        optional=("expected_error_code", "expected_version_code", "allow_test"),
        default_timeout_ms=120_000,
    ),
    "launch_activity": ActionSpec(
        required=(),
        optional=("activity", "wait_for_launch", "force_stop_first", "max_launch_ms", "capture_logcat", "clear_logcat_before"),
        default_timeout_ms=30_000,
    ),
    "logcat_wait": ActionSpec(
        required=("pattern",),
        optional=(
            "match_mode",
            "poll_interval_ms",
            "max_recovery_ms",
            "fail_on_crash",
            "fail_on_anr",
            "fail_on_lmk",
            "tag_filter",
        ),
        default_timeout_ms=30_000,
    ),
}

COMMON_STEP_REQUIRED = ("action",)
COMMON_STEP_OPTIONAL = ("step_id", "description", "timeout_ms")


def validate_package_name(value: Any, path: str) -> str:
    """Validate an Android application package name (at least two segments)."""
    text = require_text(value, path, max_len=255)
    if PACKAGE_NAME_RE.fullmatch(text) is None:
        reject(
            "E_SCHEMA",
            "Invalid Android package_name (expected dot-separated Java identifiers, e.g. com.example.app)",
            path,
        )
    return text


def validate_activity(value: Any, package_name: str, path: str) -> str:
    """Validate an Android activity name and ensure any explicit package prefix matches package_name."""
    text = require_text(value, path, max_len=256)
    if ACTIVITY_RE.fullmatch(text) is None:
        reject("E_SCHEMA", "Invalid Android activity/component name", path)
    if "/" in text:
        pkg, component = text.split("/", 1)
        if pkg != package_name:
            reject(
                "E_SCHEMA",
                f"Activity component package {pkg!r} must match package_name {package_name!r}",
                path,
            )
        if not component:
            reject("E_SCHEMA", "Activity component after '/' must not be empty", path)
    return text


def _validate_enum(value: Any, choices: tuple[str, ...], path: str) -> str:
    text = require_text(value, path, max_len=64)
    if text not in choices:
        reject("E_SCHEMA", f"Value must be one of {list(choices)}", path)
    return text


def _validate_step(
    raw_step: Any,
    index: int,
    package_name: str,
    default_activity: str | None,
    seen_step_ids: set[str],
) -> dict[str, Any]:
    path = f"$.steps[{index}]"
    if not isinstance(raw_step, dict):
        reject("E_SCHEMA", "Expected step object", path)
    if "action" not in raw_step:
        reject("E_SCHEMA", "Missing required field 'action'", path + ".action")
    action = require_text(raw_step["action"], path + ".action", max_len=64)
    if action not in ACTION_SPECS:
        reject(
            "E_SCHEMA",
            f"Unsupported action {action!r}; allowed: {sorted(ACTION_SPECS)}",
            path + ".action",
        )
    spec = ACTION_SPECS[action]
    required = COMMON_STEP_REQUIRED + spec.required
    optional = COMMON_STEP_OPTIONAL + spec.optional
    require_object_fields(raw_step, required, optional, path)

    if "step_id" in raw_step:
        step_id = require_text(raw_step["step_id"], path + ".step_id", identifier=True, max_len=128)
    else:
        step_id = f"step-{index + 1:02d}"
    if step_id in seen_step_ids:
        reject("E_SCHEMA", f"Duplicate step_id {step_id!r}", path + ".step_id")
    seen_step_ids.add(step_id)

    timeout_ms = (
        require_int(raw_step["timeout_ms"], path + ".timeout_ms", minimum=MIN_TIMEOUT_MS, maximum=MAX_TIMEOUT_MS)
        if "timeout_ms" in raw_step
        else spec.default_timeout_ms
    )
    normalized: dict[str, Any] = {
        "step_id": step_id,
        "action": action,
        "timeout_ms": timeout_ms,
    }
    if "description" in raw_step:
        normalized["description"] = require_text(raw_step["description"], path + ".description", max_len=512)

    if action in ("airgap_enable", "airgap_disable"):
        normalized["settle_ms"] = (
            require_int(raw_step["settle_ms"], path + ".settle_ms", minimum=0, maximum=30_000)
            if "settle_ms" in raw_step
            else 0
        )
    elif action == "assert_airgap":
        normalized["expected"] = (
            _validate_enum(raw_step["expected"], AIRGAP_EXPECTATIONS, path + ".expected")
            if "expected" in raw_step
            else "enabled"
        )
        normalized["require_validated_network"] = (
            require_bool(raw_step["require_validated_network"], path + ".require_validated_network")
            if "require_validated_network" in raw_step
            else False
        )
    elif action == "process_kill":
        normalized["method"] = (
            _validate_enum(raw_step["method"], KILL_METHODS, path + ".method")
            if "method" in raw_step
            else "am_force_stop"
        )
        normalized["capture_logcat"] = (
            require_bool(raw_step["capture_logcat"], path + ".capture_logcat")
            if "capture_logcat" in raw_step
            else True
        )
    elif action == "trim_memory":
        normalized["level"] = (
            _validate_enum(raw_step["level"], TRIM_LEVELS, path + ".level")
            if "level" in raw_step
            else "RUNNING_CRITICAL"
        )
        normalized["capture_logcat"] = (
            require_bool(raw_step["capture_logcat"], path + ".capture_logcat")
            if "capture_logcat" in raw_step
            else True
        )
    elif action == "apk_upgrade":
        apk_path = require_text(raw_step["apk_path"], path + ".apk_path", max_len=512)
        if apk_path.startswith("-"):
            reject("E_SCHEMA", "apk_path must not start with '-'", path + ".apk_path")
        normalized["apk_path"] = apk_path
        if "expected_version_code" in raw_step:
            normalized["expected_version_code"] = require_int(
                raw_step["expected_version_code"], path + ".expected_version_code", minimum=1, maximum=2_147_483_647
            )
        normalized["allow_test"] = (
            require_bool(raw_step["allow_test"], path + ".allow_test")
            if "allow_test" in raw_step
            else False
        )
        normalized["replace"] = (
            require_bool(raw_step["replace"], path + ".replace")
            if "replace" in raw_step
            else True
        )
        normalized["capture_logcat"] = (
            require_bool(raw_step["capture_logcat"], path + ".capture_logcat")
            if "capture_logcat" in raw_step
            else True
        )
    elif action == "apk_downgrade_expect_reject":
        apk_path = require_text(raw_step["apk_path"], path + ".apk_path", max_len=512)
        if apk_path.startswith("-"):
            reject("E_SCHEMA", "apk_path must not start with '-'", path + ".apk_path")
        normalized["apk_path"] = apk_path
        code = (
            require_text(raw_step["expected_error_code"], path + ".expected_error_code", max_len=128)
            if "expected_error_code" in raw_step
            else "INSTALL_FAILED_VERSION_DOWNGRADE"
        )
        if INSTALL_CODE_RE.fullmatch(code) is None:
            reject("E_SCHEMA", "expected_error_code must match INSTALL_(FAILED|PARSE_FAILED)_*", path + ".expected_error_code")
        normalized["expected_error_code"] = code
        if "expected_version_code" in raw_step:
            normalized["expected_version_code"] = require_int(
                raw_step["expected_version_code"], path + ".expected_version_code", minimum=1, maximum=2_147_483_647
            )
        normalized["allow_test"] = (
            require_bool(raw_step["allow_test"], path + ".allow_test")
            if "allow_test" in raw_step
            else False
        )
    elif action == "launch_activity":
        if "clear_logcat_before" in raw_step:
            normalized["clear_logcat_before"] = require_bool(raw_step["clear_logcat_before"], path + ".clear_logcat_before")
        raw_act = raw_step["activity"] if "activity" in raw_step else default_activity
        if raw_act is None:
            reject(
                "E_SCHEMA",
                "launch_activity requires 'activity' on the step or at the top level",
                path + ".activity",
            )
        normalized["activity"] = validate_activity(raw_act, package_name, path + ".activity")
        normalized["wait_for_launch"] = (
            require_bool(raw_step["wait_for_launch"], path + ".wait_for_launch")
            if "wait_for_launch" in raw_step
            else True
        )
        normalized["force_stop_first"] = (
            require_bool(raw_step["force_stop_first"], path + ".force_stop_first")
            if "force_stop_first" in raw_step
            else False
        )
        if "max_launch_ms" in raw_step:
            normalized["max_launch_ms"] = require_int(
                raw_step["max_launch_ms"], path + ".max_launch_ms", minimum=1, maximum=MAX_TIMEOUT_MS
            )
        normalized["capture_logcat"] = (
            require_bool(raw_step["capture_logcat"], path + ".capture_logcat")
            if "capture_logcat" in raw_step
            else True
        )
    elif action == "logcat_wait":
        pattern = require_text(raw_step["pattern"], path + ".pattern", max_len=256)
        match_mode = (
            _validate_enum(raw_step["match_mode"], MATCH_MODES, path + ".match_mode")
            if "match_mode" in raw_step
            else "substring"
        )
        if match_mode == "regex":
            try:
                re.compile(pattern)
            except re.error as exc:
                reject("E_SCHEMA", f"Invalid regex pattern: {exc}", path + ".pattern")
        normalized["pattern"] = pattern
        normalized["match_mode"] = match_mode
        normalized["poll_interval_ms"] = (
            require_int(raw_step["poll_interval_ms"], path + ".poll_interval_ms", minimum=50, maximum=10_000)
            if "poll_interval_ms" in raw_step
            else 250
        )
        if "max_recovery_ms" in raw_step:
            normalized["max_recovery_ms"] = require_int(
                raw_step["max_recovery_ms"], path + ".max_recovery_ms", minimum=1, maximum=MAX_TIMEOUT_MS
            )
        normalized["fail_on_crash"] = (
            require_bool(raw_step["fail_on_crash"], path + ".fail_on_crash")
            if "fail_on_crash" in raw_step
            else True
        )
        normalized["fail_on_anr"] = (
            require_bool(raw_step["fail_on_anr"], path + ".fail_on_anr")
            if "fail_on_anr" in raw_step
            else True
        )
        normalized["fail_on_lmk"] = (
            require_bool(raw_step["fail_on_lmk"], path + ".fail_on_lmk")
            if "fail_on_lmk" in raw_step
            else True
        )
        if "tag_filter" in raw_step:
            tag = require_text(raw_step["tag_filter"], path + ".tag_filter", max_len=128)
            if TAG_FILTER_RE.fullmatch(tag) is None:
                reject("E_SCHEMA", "Invalid logcat tag_filter", path + ".tag_filter")
            normalized["tag_filter"] = tag

    return normalized


def validate_scenario(raw: Any) -> dict[str, Any]:
    """Validate and normalize a decoded scenario JSON object against schema v1."""
    require_object_fields(
        raw,
        required=("schema_version", "scenario_id", "package_name", "steps"),
        optional=("description", "activity", "recovery_budget_ms", "restore_airplane_mode"),
        path="$",
    )
    if type(raw["schema_version"]) is not int or raw["schema_version"] != 1:
        reject("E_SCHEMA", "schema_version must be integer 1", "$.schema_version")
    scenario_id = require_text(raw["scenario_id"], "$.scenario_id", identifier=True, max_len=128)
    package_name = validate_package_name(raw["package_name"], "$.package_name")
    default_activity = (
        validate_activity(raw["activity"], package_name, "$.activity")
        if "activity" in raw
        else None
    )

    steps = raw["steps"]
    if not isinstance(steps, list) or not steps:
        reject("E_SCHEMA", "steps must be a non-empty list", "$.steps")
    if len(steps) > MAX_STEPS:
        reject("E_LIMIT", f"Step count exceeds maximum {MAX_STEPS}", "$.steps")

    normalized: dict[str, Any] = {
        "schema_version": 1,
        "scenario_id": scenario_id,
        "package_name": package_name,
    }
    if "description" in raw:
        normalized["description"] = require_text(raw["description"], "$.description", max_len=512)
    if "restore_airplane_mode" in raw:
        normalized["restore_airplane_mode"] = require_bool(raw["restore_airplane_mode"], "$.restore_airplane_mode")
    if default_activity is not None:
        normalized["activity"] = default_activity
    if "recovery_budget_ms" in raw:
        normalized["recovery_budget_ms"] = require_int(
            raw["recovery_budget_ms"],
            "$.recovery_budget_ms",
            minimum=1,
            maximum=MAX_RECOVERY_BUDGET_MS,
        )

    seen_step_ids: set[str] = set()
    normalized["steps"] = [
        _validate_step(step, idx, package_name, default_activity, seen_step_ids)
        for idx, step in enumerate(steps)
    ]
    return normalized


def load_scenario_bytes(raw: bytes, location: str = "$") -> dict[str, Any]:
    """Parse strict JSON bytes and validate as a v1 scenario."""
    decoded = parse_strict_json_bytes(raw, location)
    return validate_scenario(decoded)


def load_scenario_file(path: str | Path) -> tuple[dict[str, Any], dict[str, Any]]:
    """Load, hash, and strictly validate a scenario JSON file."""
    decoded, file_info = read_json_snapshot(path)
    return validate_scenario(decoded), file_info
