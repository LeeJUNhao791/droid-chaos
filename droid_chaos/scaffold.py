"""Deterministic Scenario v1 scaffolding from local APK manifests."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from ._json import require_int, require_text
from .apk_manifest import ApkManifest, inspect_apk_manifest
from .errors import DroidChaosError, reject
from .scenario import (
    MAX_RECOVERY_BUDGET_MS,
    MAX_TIMEOUT_MS,
    load_scenario_bytes,
    validate_activity,
    validate_scenario,
)

DEFAULT_MAX_RECOVERY_MS = 5_000


def check_scaffold_output_target(out_file: str | Path) -> Path:
    """Validate that --out does not exist yet and its parent directory exists."""
    raw = str(out_file)
    if not raw or not raw.strip() or "\0" in raw:
        reject("E_ARGUMENT", "Invalid --out scenario file path", "out")
    try:
        out = Path(raw).absolute()
    except (OSError, RuntimeError) as exc:
        raise DroidChaosError("E_IO", str(exc), raw) from exc
    if out.exists() or out.is_symlink():
        reject(
            "E_OUTPUT_EXISTS",
            f"Output file already exists; choose a new path: {out}",
            str(out),
        )
    if not out.parent.is_dir():
        reject("E_IO", f"Output parent directory does not exist: {out.parent}", str(out.parent))
    return out


def _format_activity_ref(package_name: str, launcher_activity: str) -> str:
    prefix = f"{package_name}."
    if launcher_activity.startswith(prefix):
        candidate = launcher_activity[len(package_name) :]
        return validate_activity(candidate, package_name, "$.activity")
    return validate_activity(launcher_activity, package_name, "$.activity")


def build_scaffold_scenario(
    apk_path: str | Path,
    *,
    downgrade_apk_path: str | Path | None = None,
    recovery_marker: str | None = None,
    max_recovery_ms: int | None = None,
) -> tuple[dict[str, Any], ApkManifest, ApkManifest | None]:
    """Inspect APK(s) and synthesize a validated Scenario v1 dictionary."""
    effective_max_recovery_ms = DEFAULT_MAX_RECOVERY_MS
    if max_recovery_ms is not None:
        effective_max_recovery_ms = require_int(
            max_recovery_ms,
            "max_recovery_ms",
            minimum=1,
            maximum=MAX_TIMEOUT_MS,
        )

    app_manifest = inspect_apk_manifest(apk_path, require_launcher=True)
    assert app_manifest.launcher_activity is not None
    package_name = app_manifest.package
    activity_ref = _format_activity_ref(package_name, app_manifest.launcher_activity)

    if recovery_marker is None:
        pattern = f"Displayed {package_name}/"
    else:
        pattern = require_text(recovery_marker, "recovery_marker", max_len=256)

    old_manifest: ApkManifest | None = None
    if downgrade_apk_path is not None:
        old_manifest = inspect_apk_manifest(downgrade_apk_path, require_launcher=False)
        if old_manifest.package != app_manifest.package:
            reject(
                "E_SCHEMA",
                f"Downgrade APK package {old_manifest.package!r} does not match candidate APK package {app_manifest.package!r}",
                old_manifest.apk_path,
            )
        if app_manifest.version_code is None or not (1 <= app_manifest.version_code <= 2_147_483_647):
            reject(
                "E_SCHEMA",
                "Candidate APK must declare an integer android:versionCode in [1, 2147483647] when --downgrade-apk is used",
                app_manifest.apk_path,
            )
        if old_manifest.version_code is None or not (1 <= old_manifest.version_code <= 2_147_483_647):
            reject(
                "E_SCHEMA",
                "Downgrade APK must declare an integer android:versionCode in [1, 2147483647]",
                old_manifest.apk_path,
            )
        assert app_manifest.version_code is not None and old_manifest.version_code is not None
        if old_manifest.version_code >= app_manifest.version_code:
            reject(
                "E_SCHEMA",
                f"Downgrade APK versionCode ({old_manifest.version_code}) must be strictly less than candidate APK versionCode ({app_manifest.version_code})",
                old_manifest.apk_path,
            )
        if old_manifest.apk_path.startswith("-") or len(old_manifest.apk_path) > 512:
            reject(
                "E_SCHEMA",
                "Resolved downgrade APK path is invalid for Scenario v1 apk_path constraints",
                old_manifest.apk_path,
            )

    steps: list[dict[str, Any]] = []
    if old_manifest is not None:
        steps.append(
            {
                "step_id": "reject-downgrade",
                "action": "apk_downgrade_expect_reject",
                "description": (
                    f"Attempt downgrade from versionCode {app_manifest.version_code} to "
                    f"{old_manifest.version_code} and expect INSTALL_FAILED_VERSION_DOWNGRADE"
                ),
                "apk_path": old_manifest.apk_path,
                "expected_error_code": "INSTALL_FAILED_VERSION_DOWNGRADE",
                "expected_version_code": app_manifest.version_code,
                "allow_test": False,
                "timeout_ms": 120_000,
            }
        )

    steps.extend(
        [
            {
                "step_id": "launch-app",
                "action": "launch_activity",
                "description": f"Launch {activity_ref} and verify clean startup",
                "activity": activity_ref,
                "wait_for_launch": True,
                "force_stop_first": False,
                "max_launch_ms": 5_000,
                "capture_logcat": True,
                "timeout_ms": 30_000,
            },
            {
                "step_id": "enable-airgap",
                "action": "airgap_enable",
                "description": "Enable airplane mode to isolate network connectivity",
                "settle_ms": 100,
                "timeout_ms": 15_000,
            },
            {
                "step_id": "verify-airgap",
                "action": "assert_airgap",
                "description": "Verify airplane mode is enabled with zero active connected transports",
                "expected": "enabled",
                "require_validated_network": False,
                "timeout_ms": 15_000,
            },
            {
                "step_id": "trim-memory",
                "action": "trim_memory",
                "description": "Dispatch RUNNING_CRITICAL memory trim pressure",
                "level": "RUNNING_CRITICAL",
                "capture_logcat": True,
                "timeout_ms": 15_000,
            },
            {
                "step_id": "kill-process",
                "action": "process_kill",
                "description": "Force-stop app process under airgap and memory pressure",
                "method": "am_force_stop",
                "capture_logcat": True,
                "timeout_ms": 15_000,
            },
            {
                "step_id": "relaunch-app",
                "action": "launch_activity",
                "description": "Explicitly relaunch after force-stop; startup is not business recovery proof",
                "activity": activity_ref,
                "wait_for_launch": True,
                "force_stop_first": False,
                "max_launch_ms": effective_max_recovery_ms,
                "clear_logcat_before": True,
                "capture_logcat": True,
                "timeout_ms": max(30_000, effective_max_recovery_ms),
            },
            {
                "step_id": "wait-recovery",
                "action": "logcat_wait",
                "description": "Check fresh app marker" if recovery_marker is not None else "Check fresh Displayed log (startup only, not business recovery)",
                "pattern": pattern,
                "match_mode": "substring",
                "poll_interval_ms": 250,
                "max_recovery_ms": effective_max_recovery_ms,
                "fail_on_crash": True,
                "fail_on_anr": True,
                "fail_on_lmk": True,
                "timeout_ms": max(30_000, effective_max_recovery_ms),
            },
        ]
    )

    recovery_budget_ms = min(
        MAX_RECOVERY_BUDGET_MS,
        max(effective_max_recovery_ms * 2, effective_max_recovery_ms + 5_000),
    )
    scenario_id = f"scaffold-{package_name}"[:128]
    desc_parts = [f"Scaffolded chaos-recovery scenario for {package_name}"]
    if app_manifest.version_code is not None:
        desc_parts.append(f"versionCode={app_manifest.version_code}")
    if app_manifest.version_name is not None:
        desc_parts.append(f"versionName={app_manifest.version_name}")
    description = ", ".join(desc_parts)[:512]

    raw_scenario: dict[str, Any] = {
        "schema_version": 1,
        "scenario_id": scenario_id,
        "package_name": package_name,
        "activity": activity_ref,
        "description": description,
        "recovery_budget_ms": recovery_budget_ms,
        "restore_airplane_mode": True,
        "steps": steps,
    }
    validated = validate_scenario(raw_scenario)
    return validated, app_manifest, old_manifest


def scaffold_scenario_file(
    apk_path: str | Path,
    out_path: str | Path,
    *,
    downgrade_apk_path: str | Path | None = None,
    recovery_marker: str | None = None,
    max_recovery_ms: int | None = None,
) -> dict[str, Any]:
    """Synthesize a Scenario v1 JSON file from an APK and write it exclusively (no overwrite)."""
    out = check_scaffold_output_target(out_path)
    scenario, app_manifest, old_manifest = build_scaffold_scenario(
        apk_path,
        downgrade_apk_path=downgrade_apk_path,
        recovery_marker=recovery_marker,
        max_recovery_ms=max_recovery_ms,
    )
    rendered = json.dumps(scenario, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    raw_bytes = rendered.encode("utf-8")
    load_scenario_bytes(raw_bytes, str(out))

    try:
        with out.open("x", encoding="utf-8", newline="\n") as handle:
            handle.write(rendered)
    except FileExistsError as exc:
        raise DroidChaosError(
            "E_OUTPUT_EXISTS",
            f"Output file already exists; choose a new path: {out}",
            str(out),
        ) from exc
    except OSError as exc:
        raise DroidChaosError("E_IO", str(exc), str(out)) from exc

    summary: dict[str, Any] = {
        "scaffolded": True,
        "schema_version": scenario["schema_version"],
        "scenario_id": scenario["scenario_id"],
        "package_name": scenario["package_name"],
        "version_code": app_manifest.version_code,
        "version_name": app_manifest.version_name,
        "launcher_activity": app_manifest.launcher_activity,
        "launcher_resolution": app_manifest.launcher_resolution,
        "step_count": len(scenario["steps"]),
        "actions": [step["action"] for step in scenario["steps"]],
        "out": str(out),
        "sha256": hashlib.sha256(raw_bytes).hexdigest(),
        "apk_sha256": app_manifest.apk_sha256,
        "limitations": [
            "Static manifest scaffold only; no APK installation or device validation performed.",
            "Candidate APK must already be installed; signatures, split dependencies and downgrade policy are not verified.",
            "Relaunch clears logcat; default Displayed marker proves startup only. Supply an app-specific marker for business recovery.",
            "Runner attempts airplane-mode restoration on completion/failure; individual radios, app data and process state are not restored.",
        ],
    }
    if old_manifest is not None:
        summary["downgrade_apk"] = old_manifest.apk_path
        summary["downgrade_version_code"] = old_manifest.version_code
    return summary
