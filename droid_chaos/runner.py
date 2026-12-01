"""Deterministic chaos and recovery scenario execution engine."""

from __future__ import annotations

from pathlib import Path
import re
from typing import Any

from . import __version__
from .errors import DroidChaosError
from .transport import AdbTransport, CommandResult

MAX_OUTPUT_EXCERPT = 4096
MAX_ANOMALY_LINES = 20

INSTALL_HINTS: dict[str, str] = {
    "INSTALL_FAILED_VERSION_DOWNGRADE": "Build with a versionCode greater than the installed version.",
    "INSTALL_FAILED_UPDATE_INCOMPATIBLE": "Compare signing certificates of the installed and candidate APKs.",
    "INSTALL_FAILED_INSUFFICIENT_STORAGE": "Free storage on the target device and retry.",
    "INSTALL_FAILED_OLDER_SDK": "Compare APK minSdkVersion with the target device API level.",
    "INSTALL_FAILED_USER_RESTRICTED": "Enable USB installation permissions on the target device.",
}

INSTALL_DIAG_RE = re.compile(
    r"Failure\s*\[\s*((?:INSTALL_FAILED|INSTALL_PARSE_FAILED)_[A-Z0-9_]+)\b"
)
TOTAL_TIME_RE = re.compile(r"^\s*(?:TotalTime|WaitTime):\s*(\d+)\b", re.MULTILINE)
ACTIVE_DEFAULT_NET_RE = re.compile(r"Active\s+default\s+network:\s*(\S+)", re.IGNORECASE)
CONNECTED_LINE_RE = re.compile(r"\b(?:CONNECTED/CONNECTED|state:\s*CONNECTED\b|VALIDATED)\b", re.IGNORECASE)
DISCONNECTED_HINT_RE = re.compile(r"\b(?:DISCONNECTED|SUSPENDED|CONNECTING|UNKNOWN)\b", re.IGNORECASE)
TRANSPORT_TOKEN_RE = re.compile(r"\b(WIFI|CELLULAR|MOBILE|ETHERNET|VPN|BLUETOOTH)\b", re.IGNORECASE)

FATAL_EXCEPTION_RE = re.compile(r"\bFATAL EXCEPTION\b")
FATAL_SIGNAL_RE = re.compile(r"\bFatal signal\s+\d+\b")
PROCESS_LINE_RE = re.compile(r"\bProcess:\s*([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)")
TOMBSTONE_PKG_RE = re.compile(r">>>\s*([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)\s*<<<")
FORCE_FINISH_RE = re.compile(r"Force finishing activity\s+([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)/")
ANR_IN_RE = re.compile(r"\bANR in\s+([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)")
INPUT_TIMEOUT_RE = re.compile(r"Input dispatching timed out", re.IGNORECASE)
LMK_RE = re.compile(r"\b(?:lowmemorykiller|lmkd|am_kill)\b|\bKilling\s+\d+:|OutOfMemoryError", re.IGNORECASE)

DISRUPTION_ACTIONS = frozenset({"airgap_enable", "process_kill", "trim_memory"})
RECOVERY_ACTIONS = frozenset({"launch_activity", "logcat_wait"})


def _excerpt(text: str, limit: int = MAX_OUTPUT_EXCERPT) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _cmd_record(result: CommandResult) -> dict[str, Any]:
    return {
        "args": list(result.args),
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "duration_ms": result.duration_ms,
        "stdout_excerpt": _excerpt(result.stdout),
        "stderr_excerpt": _excerpt(result.stderr),
    }


def diagnose_install_output(output: str) -> dict[str, Any]:
    """Classify adb install failure tokens without inferring from filenames."""
    match = INSTALL_DIAG_RE.search(output)
    code = match.group(1) if match else None
    return {
        "code": code,
        "next_step": INSTALL_HINTS.get(code or "", "Inspect the full adb install output and target state."),
        "output_excerpt": _excerpt(output),
    }


def parse_airgap_state(airplane_stdout: str, dumpsys_stdout: str) -> dict[str, Any]:
    """Parse `settings get global airplane_mode_on` and `dumpsys connectivity` outputs."""
    raw_flag = airplane_stdout.strip()
    if raw_flag == "1":
        airplane_mode_on: bool | None = True
    elif raw_flag == "0":
        airplane_mode_on = False
    else:
        airplane_mode_on = None

    active_default: str | None = None
    default_match = ACTIVE_DEFAULT_NET_RE.search(dumpsys_stdout)
    if default_match:
        active_default = default_match.group(1)

    has_active_default = active_default is not None and active_default.lower() not in ("none", "null", "(none)")
    transports: list[str] = []
    seen_transports: set[str] = set()
    for line in dumpsys_stdout.splitlines():
        if CONNECTED_LINE_RE.search(line) and not DISCONNECTED_HINT_RE.search(line):
            found = [tok.upper() for tok in TRANSPORT_TOKEN_RE.findall(line)]
            if not found:
                found = ["ACTIVE_NETWORK"]
            for tok in found:
                if tok not in seen_transports:
                    seen_transports.add(tok)
                    transports.append(tok)

    airgap_isolated = (
        airplane_mode_on is True
        and not has_active_default
        and not transports
    )
    return {
        "airplane_mode_raw": raw_flag,
        "airplane_mode_on": airplane_mode_on,
        "active_default_network": active_default,
        "connected_transports": transports,
        "airgap_isolated": airgap_isolated,
    }


def detect_logcat_anomalies(logcat_text: str, package_name: str) -> dict[str, Any]:
    """Detect Crash, ANR, and LMK/OOM events scoped to package_name (or unattributed lines)."""
    lines = logcat_text.splitlines()
    crashes: list[str] = []
    anrs: list[str] = []
    lmks: list[str] = []
    crash_count = 0
    anr_count = 0
    lmk_count = 0

    for idx, line in enumerate(lines):
        # Bound forward window for multi-line blocks and stop at the next crash header.
        fwd_lines = [line]
        for nxt in lines[idx + 1 : min(idx + 4, len(lines))]:
            if FATAL_EXCEPTION_RE.search(nxt) or FATAL_SIGNAL_RE.search(nxt):
                break
            fwd_lines.append(nxt)
        window = "\n".join(fwd_lines)
        context = "\n".join(lines[max(0, idx - 3) : min(idx + 4, len(lines))])

        # Crash detection
        is_crash = False
        if FATAL_EXCEPTION_RE.search(line):
            proc_match = PROCESS_LINE_RE.search(window)
            if proc_match is not None:
                is_crash = proc_match.group(1) == package_name
            else:
                is_crash = True
        elif FATAL_SIGNAL_RE.search(line):
            tomb_match = TOMBSTONE_PKG_RE.search(window)
            if tomb_match is not None:
                is_crash = tomb_match.group(1) == package_name
            else:
                is_crash = True
        else:
            ff_match = FORCE_FINISH_RE.search(line)
            if ff_match and ff_match.group(1) == package_name:
                is_crash = True
        if is_crash:
            crash_count += 1
            if len(crashes) < MAX_ANOMALY_LINES:
                crashes.append(_excerpt(line, 256))

        # ANR detection
        is_anr = False
        anr_match = ANR_IN_RE.search(line)
        if anr_match:
            if anr_match.group(1) == package_name:
                is_anr = True
        elif "ANR in" in line and package_name in line:
            is_anr = True
        elif INPUT_TIMEOUT_RE.search(line) and package_name in context:
            is_anr = True
        if is_anr:
            anr_count += 1
            if len(anrs) < MAX_ANOMALY_LINES:
                anrs.append(_excerpt(line, 256))

        # LMK / OOM detection
        if LMK_RE.search(line):
            proc_match = PROCESS_LINE_RE.search(context)
            has_other_pkg = bool(proc_match and proc_match.group(1) != package_name)
            if package_name in context or ("OutOfMemoryError" in line and not has_other_pkg):
                lmk_count += 1
                if len(lmks) < MAX_ANOMALY_LINES:
                    lmks.append(_excerpt(line, 256))

    return {
        "crashes": crashes,
        "anrs": anrs,
        "lmks": lmks,
        "crash_count": crash_count,
        "anr_count": anr_count,
        "lmk_count": lmk_count,
        "total_anomalies": crash_count + anr_count + lmk_count,
    }


def _resolve_component(package_name: str, activity: str) -> str:
    if "/" in activity:
        return activity
    if activity.startswith(".") or "." not in activity:
        suffix = activity if activity.startswith(".") else "." + activity
        return f"{package_name}/{suffix}"
    return f"{package_name}/{activity}"


def _resolve_apk_path(apk_path: str, transport: AdbTransport) -> str:
    if transport.execution_mode == "real_adb":
        resolved = Path(apk_path).resolve()
        if not resolved.is_file():
            raise DroidChaosError("E_IO", f"APK file not found: {resolved}", apk_path)
        return str(resolved)
    return apk_path


def _check_version_code(
    transport: AdbTransport,
    package_name: str,
    expected_version_code: int,
    timeout_ms: int,
    commands: list[dict[str, Any]],
) -> tuple[bool, int | None, str | None]:
    res = transport.run(("shell", "dumpsys", "package", package_name), timeout_ms=timeout_ms)
    commands.append(_cmd_record(res))
    if res.timed_out or res.returncode != 0:
        return False, None, "dumpsys_package_failed"
    found_match = re.search(r"^\s*versionCode=(\d+)(?:\s|$)", res.stdout, re.MULTILINE)
    observed = int(found_match.group(1)) if found_match else None
    if observed != expected_version_code:
        return False, observed, "version_code_mismatch"
    return True, observed, None


def _probe_airgap(
    transport: AdbTransport,
    timeout_ms: int,
    commands: list[dict[str, Any]],
) -> tuple[bool, dict[str, Any]]:
    ap_res = transport.run(("shell", "settings", "get", "global", "airplane_mode_on"), timeout_ms=timeout_ms)
    commands.append(_cmd_record(ap_res))
    conn_res = transport.run(("shell", "dumpsys", "connectivity"), timeout_ms=timeout_ms)
    commands.append(_cmd_record(conn_res))
    probe_ok = (not ap_res.timed_out and ap_res.returncode == 0 and not conn_res.timed_out and conn_res.returncode == 0)
    state = parse_airgap_state(ap_res.stdout, conn_res.stdout)
    state["probe_ok"] = probe_ok
    return probe_ok, state


def _passive_logcat_scan(
    transport: AdbTransport,
    package_name: str,
    timeout_ms: int,
    commands: list[dict[str, Any]],
) -> dict[str, Any]:
    res = transport.run(("shell", "logcat", "-d", "-t", "200"), timeout_ms=timeout_ms)
    commands.append(_cmd_record(res))
    if res.timed_out or res.returncode != 0:
        return {
            "crashes": [],
            "anrs": [],
            "lmks": [],
            "crash_count": 0,
            "anr_count": 0,
            "lmk_count": 0,
            "total_anomalies": 0,
            "logcat_ok": False,
        }
    anomalies = detect_logcat_anomalies(res.stdout, package_name)
    anomalies["logcat_ok"] = True
    return anomalies


def _anomaly_failure_reason(anomalies: dict[str, Any], *, check_crash: bool = True, check_anr: bool = True, check_lmk: bool = True) -> str | None:
    if anomalies.get("logcat_ok") is False:
        return "logcat_read_failed"
    if check_crash and anomalies["crash_count"] > 0:
        return "crash_detected"
    if check_anr and anomalies["anr_count"] > 0:
        return "anr_detected"
    if check_lmk and anomalies["lmk_count"] > 0:
        return "lmk_detected"
    return None


def _run_airgap_toggle(
    step: dict[str, Any],
    transport: AdbTransport,
    *,
    enable: bool,
) -> tuple[bool, list[dict[str, Any]], dict[str, Any] | None, dict[str, Any]]:
    commands: list[dict[str, Any]] = []
    timeout_ms = step["timeout_ms"]
    mode_arg = "enable" if enable else "disable"
    flag_val = "1" if enable else "0"
    bcast_val = "true" if enable else "false"

    cmd_res = transport.run(("shell", "cmd", "connectivity", "airplane-mode", mode_arg), timeout_ms=timeout_ms)
    commands.append(_cmd_record(cmd_res))
    if cmd_res.timed_out:
        return False, commands, None, {"failure_reason": "command_timeout"}
    if cmd_res.returncode != 0:
        put_res = transport.run(("shell", "settings", "put", "global", "airplane_mode_on", flag_val), timeout_ms=timeout_ms)
        commands.append(_cmd_record(put_res))
        bcast_res = transport.run(
            ("shell", "am", "broadcast", "-a", "android.intent.action.AIRPLANE_MODE", "--ez", "state", bcast_val),
            timeout_ms=timeout_ms,
        )
        commands.append(_cmd_record(bcast_res))
        if put_res.timed_out or put_res.returncode != 0 or bcast_res.timed_out or bcast_res.returncode != 0:
            return False, commands, None, {"failure_reason": "airgap_toggle_failed"}

    if step.get("settle_ms", 0) > 0:
        transport.advance_ms(step["settle_ms"])

    return True, commands, None, {"requested_mode": mode_arg}


def _execute_step(
    step: dict[str, Any],
    package_name: str,
    transport: AdbTransport,
) -> tuple[bool, list[dict[str, Any]], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any]]:
    action = step["action"]
    timeout_ms = step["timeout_ms"]
    commands: list[dict[str, Any]] = []
    airgap_state: dict[str, Any] | None = None
    anomalies: dict[str, Any] | None = None
    details: dict[str, Any] = {}

    if action == "airgap_enable":
        ok, commands, airgap_state, details = _run_airgap_toggle(step, transport, enable=True)
        return ok, commands, airgap_state, anomalies, details

    if action == "airgap_disable":
        ok, commands, airgap_state, details = _run_airgap_toggle(step, transport, enable=False)
        return ok, commands, airgap_state, anomalies, details

    if action == "assert_airgap":
        probe_ok, airgap_state = _probe_airgap(transport, timeout_ms, commands)
        expected = step["expected"]
        if not probe_ok:
            return False, commands, airgap_state, anomalies, {"expected": expected, "failure_reason": "airgap_probe_failed"}
        if expected == "enabled":
            if airgap_state["airplane_mode_on"] is not True:
                return False, commands, airgap_state, anomalies, {
                    "expected": expected,
                    "failure_reason": "airplane_mode_not_enabled",
                }
            if not airgap_state["airgap_isolated"]:
                return False, commands, airgap_state, anomalies, {
                    "expected": expected,
                    "failure_reason": "airgap_leak_active_network",
                }
            return True, commands, airgap_state, anomalies, {"expected": expected}
        # expected == "disabled"
        if airgap_state["airplane_mode_on"] is not False:
            return False, commands, airgap_state, anomalies, {
                "expected": expected,
                "failure_reason": "airplane_mode_still_enabled",
            }
        has_network = bool(airgap_state["connected_transports"]) or (
            airgap_state["active_default_network"] not in (None, "none", "null", "(none)")
        )
        if step["require_validated_network"] and not has_network:
            return False, commands, airgap_state, anomalies, {
                "expected": expected,
                "failure_reason": "network_not_restored",
            }
        return True, commands, airgap_state, anomalies, {"expected": expected}

    if action == "process_kill":
        method_flag = {"am_force_stop": "force-stop", "am_kill": "kill", "am_crash": "crash"}[step["method"]]
        res = transport.run(("shell", "am", method_flag, package_name), timeout_ms=timeout_ms)
        commands.append(_cmd_record(res))
        details["method"] = step["method"]
        if res.timed_out or res.returncode != 0:
            details["failure_reason"] = "command_timeout" if res.timed_out else "process_kill_failed"
            return False, commands, airgap_state, anomalies, details
        if step["capture_logcat"]:
            anomalies = _passive_logcat_scan(transport, package_name, timeout_ms, commands)
            check_anomalies = step["method"] != "am_crash"
            reason = _anomaly_failure_reason(
                anomalies, check_crash=check_anomalies, check_anr=check_anomalies, check_lmk=check_anomalies
            )
            if reason:
                details["failure_reason"] = reason
                return False, commands, airgap_state, anomalies, details
        return True, commands, airgap_state, anomalies, details

    if action == "trim_memory":
        res = transport.run(("shell", "am", "send-trim-memory", package_name, step["level"]), timeout_ms=timeout_ms)
        commands.append(_cmd_record(res))
        details["level"] = step["level"]
        if res.timed_out or res.returncode != 0:
            details["failure_reason"] = "command_timeout" if res.timed_out else "trim_memory_failed"
            return False, commands, airgap_state, anomalies, details
        if step["capture_logcat"]:
            anomalies = _passive_logcat_scan(transport, package_name, timeout_ms, commands)
            reason = _anomaly_failure_reason(anomalies)
            if reason:
                details["failure_reason"] = reason
                return False, commands, airgap_state, anomalies, details
        return True, commands, airgap_state, anomalies, details

    if action == "apk_upgrade":
        apk = _resolve_apk_path(step["apk_path"], transport)
        args = ["install"]
        if step["replace"]:
            args.append("-r")
        if step["allow_test"]:
            args.append("-t")
        args.append(apk)
        res = transport.run(args, timeout_ms=timeout_ms)
        commands.append(_cmd_record(res))
        combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
        details["apk_path"] = step["apk_path"]
        if res.timed_out or res.returncode != 0 or "Success" not in res.stdout.splitlines():
            details["install_diagnosis"] = diagnose_install_output(combined)
            details["failure_reason"] = "command_timeout" if res.timed_out else "apk_upgrade_failed"
            return False, commands, airgap_state, anomalies, details
        if "expected_version_code" in step:
            v_ok, observed, v_reason = _check_version_code(
                transport, package_name, step["expected_version_code"], timeout_ms, commands
            )
            details["expected_version_code"] = step["expected_version_code"]
            details["observed_version_code"] = observed
            if not v_ok:
                details["failure_reason"] = v_reason
                return False, commands, airgap_state, anomalies, details
        if step["capture_logcat"]:
            anomalies = _passive_logcat_scan(transport, package_name, timeout_ms, commands)
            reason = _anomaly_failure_reason(anomalies)
            if reason:
                details["failure_reason"] = reason
                return False, commands, airgap_state, anomalies, details
        return True, commands, airgap_state, anomalies, details

    if action == "apk_downgrade_expect_reject":
        if "expected_version_code" in step:
            v_ok, observed, v_reason = _check_version_code(
                transport, package_name, step["expected_version_code"], timeout_ms, commands
            )
            details["expected_version_code"] = step["expected_version_code"]
            details["observed_version_code"] = observed
            if not v_ok:
                details["failure_reason"] = v_reason
                return False, commands, airgap_state, anomalies, details
        apk = _resolve_apk_path(step["apk_path"], transport)
        args = ["install", "-r"]
        if step["allow_test"]:
            args.append("-t")
        args.append(apk)
        res = transport.run(args, timeout_ms=timeout_ms)
        commands.append(_cmd_record(res))
        combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
        diagnosis = diagnose_install_output(combined)
        details["apk_path"] = step["apk_path"]
        details["expected_error_code"] = step["expected_error_code"]
        details["install_diagnosis"] = diagnosis
        if res.timed_out:
            details["failure_reason"] = "command_timeout"
            return False, commands, airgap_state, anomalies, details
        if res.returncode == 0 or "Success" in res.stdout.splitlines():
            details["failure_reason"] = "downgrade_unexpectedly_allowed"
            return False, commands, airgap_state, anomalies, details
        if diagnosis["code"] != step["expected_error_code"]:
            details["failure_reason"] = "unexpected_downgrade_error_code"
            return False, commands, airgap_state, anomalies, details
        if "expected_version_code" in step:
            v_ok, observed, v_reason = _check_version_code(
                transport, package_name, step["expected_version_code"], timeout_ms, commands
            )
            details["expected_version_code"] = step["expected_version_code"]
            details["observed_version_code"] = observed
            if not v_ok:
                details["failure_reason"] = v_reason
                return False, commands, airgap_state, anomalies, details
        return True, commands, airgap_state, anomalies, details

    if action == "launch_activity":
        if step.get("clear_logcat_before", False):
            cleared = transport.run(("shell", "logcat", "-c"), timeout_ms=timeout_ms)
            commands.append(_cmd_record(cleared))
            if cleared.timed_out or cleared.returncode != 0:
                return False, commands, airgap_state, anomalies, {"failure_reason": "logcat_clear_failed"}
        component = _resolve_component(package_name, step["activity"])
        args = ["shell", "am", "start"]
        if step["wait_for_launch"]:
            args.append("-W")
        if step["force_stop_first"]:
            args.append("-S")
        args.extend(["-n", component])
        res = transport.run(args, timeout_ms=timeout_ms)
        commands.append(_cmd_record(res))
        combined = "\n".join(part for part in (res.stdout, res.stderr) if part)
        details["component"] = component
        if res.timed_out or res.returncode != 0 or "Error:" in combined:
            details["failure_reason"] = "command_timeout" if res.timed_out else "launch_activity_failed"
            return False, commands, airgap_state, anomalies, details
        if step["wait_for_launch"] and "Status: ok" not in res.stdout:
            details["failure_reason"] = "launch_status_not_ok"
            return False, commands, airgap_state, anomalies, details
        time_match = TOTAL_TIME_RE.search(res.stdout)
        if time_match:
            launch_ms = int(time_match.group(1))
            details["launch_total_time_ms"] = launch_ms
            if "max_launch_ms" in step and launch_ms > step["max_launch_ms"]:
                details["max_launch_ms"] = step["max_launch_ms"]
                details["failure_reason"] = "launch_time_exceeded"
                return False, commands, airgap_state, anomalies, details
        if step["capture_logcat"]:
            anomalies = _passive_logcat_scan(transport, package_name, timeout_ms, commands)
            reason = _anomaly_failure_reason(anomalies)
            if reason:
                details["failure_reason"] = reason
                return False, commands, airgap_state, anomalies, details
        return True, commands, airgap_state, anomalies, details

    # action == "logcat_wait"
    start_ms = transport.now_ms()
    deadline_ms = start_ms + timeout_ms
    poll_interval_ms = step["poll_interval_ms"]
    pattern = step["pattern"]
    regex_obj = re.compile(pattern) if step["match_mode"] == "regex" else None
    cmd_args = ["shell", "logcat", "-d", "-v", "time"]
    if "tag_filter" in step:
        cmd_args.extend(["-s", step["tag_filter"]])

    details["pattern"] = pattern
    details["match_mode"] = step["match_mode"]
    details["matched"] = False

    while True:
        remaining = max(1, int(round(deadline_ms - transport.now_ms())))
        res = transport.run(cmd_args, timeout_ms=remaining)
        commands.append(_cmd_record(res))
        if res.timed_out or res.returncode != 0:
            details["failure_reason"] = "logcat_read_failed"
            return False, commands, airgap_state, anomalies, details
        anomalies = detect_logcat_anomalies(res.stdout, package_name)

        reason = _anomaly_failure_reason(
            anomalies,
            check_crash=step["fail_on_crash"],
            check_anr=step["fail_on_anr"],
            check_lmk=step["fail_on_lmk"],
        )
        if reason is not None:
            details["wait_elapsed_ms"] = round(transport.now_ms() - start_ms, 3)
            details["failure_reason"] = reason
            return False, commands, airgap_state, anomalies, details

        matched_line: str | None = None
        for line in res.stdout.splitlines():
            if regex_obj is not None:
                if regex_obj.search(line):
                    matched_line = line
                    break
            elif pattern in line:
                matched_line = line
                break

        if matched_line is not None:
            elapsed = round(transport.now_ms() - start_ms, 3)
            details["matched"] = True
            details["matched_line"] = _excerpt(matched_line, 256)
            details["wait_elapsed_ms"] = elapsed
            if "max_recovery_ms" in step and elapsed > step["max_recovery_ms"]:
                details["max_recovery_ms"] = step["max_recovery_ms"]
                details["failure_reason"] = "recovery_latency_exceeded"
                return False, commands, airgap_state, anomalies, details
            return True, commands, airgap_state, anomalies, details

        now_ms = transport.now_ms()
        if res.timed_out or now_ms >= deadline_ms:
            details["wait_elapsed_ms"] = round(now_ms - start_ms, 3)
            details["failure_reason"] = "logcat_wait_timeout"
            return False, commands, airgap_state, anomalies, details

        sleep_ms = min(poll_interval_ms, deadline_ms - now_ms)
        if sleep_ms > 0:
            transport.advance_ms(sleep_ms)


def run_scenario(
    scenario: dict[str, Any],
    transport: AdbTransport,
    *,
    scenario_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run steps, optionally restoring the initial airplane-mode flag even on failure."""
    if not scenario.get("restore_airplane_mode", False):
        return _run_scenario(scenario, transport, scenario_info=scenario_info)
    transport.check_device()
    probe_args = ("shell", "settings", "get", "global", "airplane_mode_on")
    before = transport.run(probe_args, timeout_ms=15_000)
    if before.timed_out or before.returncode != 0 or before.stdout.strip() not in ("0", "1"):
        raise DroidChaosError("E_ADB_STATE", "Cannot snapshot airplane mode; no scenario steps executed", "adb")
    initial = before.stdout.strip() == "1"
    cleanup: dict[str, Any] = {"initial_airplane_mode_on": initial, "status": "failed"}
    try:
        report = _run_scenario(scenario, transport, scenario_info=scenario_info)
    finally:
        try:
            ok, commands, _, details = _run_airgap_toggle(
                {"timeout_ms": 15_000}, transport, enable=initial
            )
            after = transport.run(probe_args, timeout_ms=15_000)
            commands.append(_cmd_record(after))
            restored = ok and not after.timed_out and after.returncode == 0 and after.stdout.strip() == ("1" if initial else "0")
            cleanup.update(status="passed" if restored else "failed", commands=commands, details=details)
        except DroidChaosError as exc:
            cleanup["error"] = exc.to_dict()
        if cleanup["status"] != "passed":
            # Preserve both errors if cleanup failed while unwinding an operational error.
            import sys
            pending = sys.exc_info()[1]
            if isinstance(pending, DroidChaosError):
                pending.message += "; airplane-mode restoration also failed; inspect device state"
    report["cleanup"] = cleanup
    report["limitations"].append(
        "Airplane-mode restoration: " + cleanup["status"] +
        ". Only the global airplane-mode flag was checked; individual radios, app data and process state are not restored."
    )
    if cleanup["status"] != "passed":
        report["status"] = "failed"
        report["exit_code"] = 1
        report["summary"]["failure_reason"] = "airplane_mode_restore_failed"
    return report


def _run_scenario(
    scenario: dict[str, Any],
    transport: AdbTransport,
    *,
    scenario_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Execute a validated scenario against the provided AdbTransport."""
    transport.check_device()

    # Pre-validate real APK file presence before running mutating steps on real devices.
    if transport.execution_mode == "real_adb":
        for step in scenario["steps"]:
            if step["action"] in ("apk_upgrade", "apk_downgrade_expect_reject"):
                _resolve_apk_path(step["apk_path"], transport)

    run_start_ms = transport.now_ms()
    step_records: list[dict[str, Any]] = []
    failed_already = False
    disruption_start_ms: float | None = None
    recovery_end_ms: float | None = None
    total_crashes = 0
    total_anrs = 0
    total_lmks = 0

    for index, step in enumerate(scenario["steps"], start=1):
        if failed_already:
            step_records.append(
                {
                    "step_index": index,
                    "step_id": step["step_id"],
                    "action": step["action"],
                    "status": "skipped",
                    "start_ms": None,
                    "end_ms": None,
                    "latency_ms": None,
                    "command_exit_code": None,
                    "commands": [],
                    "airgap_state": None,
                    "logcat_anomalies": None,
                    "details": {"reason": "skipped_after_prior_failure"},
                }
            )
            continue

        start_ms = transport.now_ms()
        passed, commands, airgap_state, anomalies, details = _execute_step(
            step, scenario["package_name"], transport
        )
        end_ms = transport.now_ms()
        latency_ms = round(max(end_ms - start_ms, 0.0), 3)

        if anomalies is not None:
            total_crashes += anomalies["crash_count"]
            total_anrs += anomalies["anr_count"]
            total_lmks += anomalies["lmk_count"]

        if step["action"] in DISRUPTION_ACTIONS and disruption_start_ms is None:
            disruption_start_ms = start_ms
        if passed and disruption_start_ms is not None and step["action"] in RECOVERY_ACTIONS:
            recovery_end_ms = end_ms

        last_exit = commands[-1]["returncode"] if commands else None
        step_records.append(
            {
                "step_index": index,
                "step_id": step["step_id"],
                "action": step["action"],
                "status": "passed" if passed else "failed",
                "start_ms": round(start_ms - run_start_ms, 3),
                "end_ms": round(end_ms - run_start_ms, 3),
                "latency_ms": latency_ms,
                "command_exit_code": last_exit,
                "commands": commands,
                "airgap_state": airgap_state,
                "logcat_anomalies": anomalies,
                "details": details,
            }
        )
        if not passed:
            failed_already = True

    run_end_ms = transport.now_ms()
    total_duration_ms = round(max(run_end_ms - run_start_ms, 0.0), 3)

    steps_passed = sum(1 for item in step_records if item["status"] == "passed")
    steps_failed = sum(1 for item in step_records if item["status"] == "failed")
    steps_skipped = sum(1 for item in step_records if item["status"] == "skipped")

    recovery_timing_ms: float | None = None
    if not failed_already and disruption_start_ms is not None and recovery_end_ms is not None:
        recovery_timing_ms = round(max(recovery_end_ms - disruption_start_ms, 0.0), 3)

    recovery_budget_ms = scenario.get("recovery_budget_ms")
    recovery_within_budget: bool | None = None
    scenario_failure_reason: str | None = None
    if recovery_budget_ms is not None and recovery_timing_ms is not None:
        recovery_within_budget = recovery_timing_ms <= recovery_budget_ms
        if not recovery_within_budget:
            scenario_failure_reason = "recovery_budget_exceeded"

    overall_passed = (steps_failed == 0) and (recovery_within_budget is not False)
    execution_mode = transport.execution_mode
    is_mock = execution_mode == "mock_simulation"

    honesty_banner = (
        "MOCK SIMULATION — NOT REAL DEVICE PROOF"
        if is_mock
        else "REAL ADB RUN — VERIFY TARGET DEVICE & CONDITIONS"
    )
    limitations = (
        [
            "Executed via MockAdbTransport (mock_simulation) against a synthetic fixture.",
            "Simulated timing and outputs do NOT prove physical Android device behavior, network isolation, or upgrade safety.",
        ]
        if is_mock
        else [
            "Executed via SubprocessAdbTransport (real_adb) against the specified ADB target.",
            "Results reflect observed ADB command outputs only; review device state, network hardware, and full logcat separately.",
        ]
    )

    target_info: dict[str, Any] = {"serial": transport.serial}
    fixture_info = getattr(transport, "fixture_info", None)
    if is_mock:
        target_info["fixture_kind"] = "synthetic_mock_device"
        if fixture_info is not None:
            target_info["fixture_path"] = fixture_info["path"]
            target_info["fixture_sha256"] = fixture_info["sha256"]

    scenario_meta: dict[str, Any] = {
        "schema_version": scenario["schema_version"],
        "scenario_id": scenario["scenario_id"],
        "package_name": scenario["package_name"],
        "step_count": len(scenario["steps"]),
    }
    if scenario_info is not None:
        scenario_meta["path"] = scenario_info["path"]
        scenario_meta["sha256"] = scenario_info["sha256"]

    summary: dict[str, Any] = {
        "steps_total": len(scenario["steps"]),
        "steps_executed": steps_passed + steps_failed,
        "steps_passed": steps_passed,
        "steps_failed": steps_failed,
        "steps_skipped": steps_skipped,
        "total_duration_ms": total_duration_ms,
        "recovery_timing_ms": recovery_timing_ms,
        "recovery_budget_ms": recovery_budget_ms,
        "recovery_within_budget": recovery_within_budget,
        "anomaly_counts": {
            "crashes": total_crashes,
            "anrs": total_anrs,
            "lmks": total_lmks,
        },
    }
    if scenario_failure_reason is not None:
        summary["failure_reason"] = scenario_failure_reason

    return {
        "report_schema_version": 1,
        "tool": "droid-chaos",
        "tool_version": __version__,
        "execution_mode": execution_mode,
        "timing_source": transport.timing_source,
        "is_real_device_evidence": not is_mock,
        "honesty_banner": honesty_banner,
        "status": "passed" if overall_passed else "failed",
        "exit_code": 0 if overall_passed else 1,
        "scenario": scenario_meta,
        "target": target_info,
        "summary": summary,
        "steps": step_records,
        "limitations": limitations,
    }
