"""Device-level mutual-exclusion lease, crash-safe teardown, and 16 KB/JNI tombstone capture."""

from __future__ import annotations

from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timezone
import errno
import hashlib
import html
import json
import math
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
import time
import uuid
from typing import Any, Iterator, Sequence

from . import __version__
from .errors import DroidChaosError, reject
from .report import CSP, check_output_target
from .scenario import PACKAGE_NAME_RE
from .transport import AdbTransport, CommandResult, validate_serial

if os.name == "nt":
    import msvcrt
else:
    import fcntl

EXIT_DEVICE_BUSY = 5
DEFAULT_TTL_SECONDS = 60.0
MAX_TTL_SECONDS = 86_400.0
MAX_WAIT_TIMEOUT_SECONDS = 3_600.0
MAX_AGENT_ID_LEN = 128
MAX_FINDINGS = 50
MAX_EXCERPT_CHARS = 512
POLL_INTERVAL_SECONDS = 0.05
CLEANUP_RESERVE_SECONDS = 75.0
SESSION_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}", re.ASCII)

SIGSEGV_RE = re.compile(r"\bFatal signal\s+11\b|\bSIGSEGV\b", re.IGNORECASE)
SIGABRT_RE = re.compile(r"\bFatal signal\s+6\b|\bSIGABRT\b|\bAbort message:", re.IGNORECASE)
FATAL_SIGNAL_RE = re.compile(r"\bFatal signal\s+\d+\b", re.IGNORECASE)
DLOPEN_FAILED_RE = re.compile(r"\bdlopen failed\b", re.IGNORECASE)
ELF_16KB_RE = re.compile(
    r"(?:\b16\s*KB\b|\b16384\b|\bELF\b.{0,40}\balign|\bPT_LOAD\b.{0,40}\balign|\bpage\s+size\b.{0,40}\b16)",
    re.IGNORECASE,
)
PROCESS_LINE_RE = re.compile(r"\bProcess:\s*([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)")
TOMBSTONE_PKG_RE = re.compile(r">>>\s*([A-Za-z][A-Za-z0-9_]*(?:\.[A-Za-z][A-Za-z0-9_]*)+)\s*<<<")


def _utc_iso(epoch_seconds: float) -> str:
    dt = datetime.fromtimestamp(epoch_seconds, tz=timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _parse_iso_epoch(value: Any) -> float | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


def validate_package_name(package_name: str | None) -> str | None:
    """Validate optional Android package name against PACKAGE_NAME_RE."""
    if package_name is None:
        return None
    if not isinstance(package_name, str) or not package_name.strip() or "\0" in package_name:
        reject("E_ARGUMENT", f"Invalid package name {package_name!r}", "package")
    if PACKAGE_NAME_RE.fullmatch(package_name) is None:
        reject("E_ARGUMENT", f"Invalid package name {package_name!r}", "package")
    return package_name


def validate_agent_id(agent_id: str | None) -> str:
    """Validate or synthesize a safe agent identifier."""
    if agent_id is None:
        return f"pid-{os.getpid()}"
    if not isinstance(agent_id, str) or not agent_id.strip() or "\0" in agent_id:
        reject("E_ARGUMENT", "Invalid --agent-id", "agent_id")
    if "\n" in agent_id or "\r" in agent_id or len(agent_id) > MAX_AGENT_ID_LEN:
        reject("E_ARGUMENT", f"Invalid --agent-id (max {MAX_AGENT_ID_LEN} chars, single-line)", "agent_id")
    return agent_id


def validate_ttl(ttl: float) -> float:
    """Validate positive lease TTL in seconds."""
    if type(ttl) not in (int, float) or not math.isfinite(ttl) or ttl <= 0 or ttl > MAX_TTL_SECONDS:
        reject("E_ARGUMENT", f"--ttl must be between 0 (exclusive) and {MAX_TTL_SECONDS}", "ttl")
    return float(ttl)


def validate_session_id(session_id: str) -> str:
    if not isinstance(session_id, str) or SESSION_ID_RE.fullmatch(session_id) is None:
        reject("E_ARGUMENT", "--session-id must be an ASCII identifier (1-128 letters/digits/._-)", "session_id")
    return session_id


def validate_wait_timeout(wait_timeout: float) -> float:
    """Validate non-negative wait timeout in seconds."""
    if (
        isinstance(wait_timeout, bool)
        or not isinstance(wait_timeout, (int, float))
        or not math.isfinite(wait_timeout)
        or wait_timeout < 0
        or wait_timeout > MAX_WAIT_TIMEOUT_SECONDS
    ):
        reject("E_ARGUMENT", f"--wait-timeout must be between 0 and {MAX_WAIT_TIMEOUT_SECONDS}", "wait_timeout")
    return float(wait_timeout)


def resolve_lock_dir(lock_dir: str | Path | None) -> Path:
    """Resolve and ensure the lease lock directory exists."""
    if lock_dir is None:
        target = Path(tempfile.gettempdir()) / "droid-chaos-leases"
    else:
        raw = str(lock_dir)
        if not raw.strip() or "\0" in raw:
            reject("E_ARGUMENT", "Invalid --lock-dir path", "lock_dir")
        target = Path(raw)
    if target.exists() and not target.is_dir():
        reject("E_IO", f"--lock-dir is not a directory: {target}", "lock_dir")
    try:
        target.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DroidChaosError("E_IO", f"Failed to create lock directory: {exc}", "lock_dir") from exc
    return target


def _lease_paths(serial: str, lock_dir: Path) -> tuple[Path, Path]:
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", serial)[:48]
    digest = hashlib.sha256(serial.encode("utf-8")).hexdigest()[:12]
    stem = f"lease-{safe}-{digest}"
    return lock_dir / f"{stem}.lock", lock_dir / f"{stem}.json"


def _is_lock_contention(exc: OSError) -> bool:
    if isinstance(exc, (BlockingIOError, PermissionError)):
        return True
    return exc.errno in (errno.EACCES, errno.EAGAIN, getattr(errno, "EDEADLK", 36))


@contextmanager
def _os_file_lock(lock_path: Path, *, retry_seconds: float = 2.0) -> Iterator[None]:
    """Acquire a short-lived exclusive OS file lock around lease metadata operations."""
    deadline = time.monotonic() + max(retry_seconds, 0.0)
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
    locked = False
    try:
        if os.name == "nt" and os.fstat(fd).st_size == 0:
            os.write(fd, b"\0")
        while True:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as exc:
                if not _is_lock_contention(exc):
                    raise DroidChaosError("E_IO", f"OS file lock failed: {exc}", "lock") from exc
                if time.monotonic() >= deadline:
                    raise DroidChaosError(
                        "E_DEVICE_BUSY",
                        "Device lease lock is currently contended",
                        "lease",
                        exit_code=EXIT_DEVICE_BUSY,
                    ) from exc
                time.sleep(0.01)
        yield
    finally:
        if locked:
            try:
                if os.name == "nt":
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)


def _read_lease_meta(meta_path: Path) -> dict[str, Any] | None:
    if not meta_path.exists():
        return None
    try:
        raw = meta_path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _write_lease_meta_atomic(meta_path: Path, payload: dict[str, Any]) -> None:
    serialized = json.dumps(payload, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(prefix=".lease-", suffix=".tmp", dir=str(meta_path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(serialized)
        os.replace(tmp_path, meta_path)
    except OSError as exc:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise DroidChaosError("E_IO", f"Failed to write lease metadata: {exc}", "lease") from exc


def _is_lease_active(meta: dict[str, Any], now_epoch: float) -> bool:
    expires_epoch = _parse_iso_epoch(meta.get("expires_at"))
    if expires_epoch is None:
        return False
    return expires_epoch > now_epoch


def acquire_lease(
    serial: str,
    *,
    ttl: float = DEFAULT_TTL_SECONDS,
    wait_timeout: float = 0.0,
    agent_id: str | None = None,
    lock_dir: str | Path | None = None,
    session_id: str | None = None,
    _execution_guard: ExitStack | None = None,
) -> dict[str, Any]:
    """Acquire a lease; an exec caller retains the OS guard until teardown ends."""
    clean_serial = validate_serial(serial)
    clean_ttl = validate_ttl(ttl)
    clean_wait = validate_wait_timeout(wait_timeout)
    clean_agent = validate_agent_id(agent_id)
    if session_id is not None:
        validate_session_id(session_id)
    resolved_dir = resolve_lock_dir(lock_dir)
    lock_path, meta_path = _lease_paths(clean_serial, resolved_dir)

    deadline = time.monotonic() + clean_wait
    while True:
        with ExitStack() as attempt:
            attempt.enter_context(_os_file_lock(lock_path.with_suffix(".exec.lock"),
                                               retry_seconds=max(deadline - time.monotonic(), 0)))
            with _os_file_lock(lock_path, retry_seconds=max(clean_wait, 0.5)):
                now_epoch = time.time()
                existing = _read_lease_meta(meta_path)
                active = existing is not None and _is_lease_active(existing, now_epoch)
                holder_busy = active and (existing.get("agent_id") != clean_agent or existing.get("exec_owner"))
                if not holder_busy:
                    took_over_expired = existing is not None and not active
                    meta = {
                        "serial": clean_serial, "agent_id": clean_agent, "pid": os.getpid(),
                        "acquired_at": _utc_iso(now_epoch), "expires_at": _utc_iso(now_epoch + clean_ttl),
                        "ttl_seconds": clean_ttl, "lease_token": secrets.token_hex(12),
                        "session_id": session_id, "exec_owner": _execution_guard is not None,
                    }
                    _write_lease_meta_atomic(meta_path, meta)
                    if _execution_guard is not None:
                        _execution_guard.enter_context(attempt.pop_all())
                    return {"status": "acquired", **{k: v for k, v in meta.items() if k != "exec_owner"},
                            "took_over_expired": took_over_expired}
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise DroidChaosError("E_DEVICE_BUSY", f"Device {clean_serial!r} is busy and wait timeout ({clean_wait}s) expired",
                                  "lease", exit_code=EXIT_DEVICE_BUSY)
        time.sleep(min(POLL_INTERVAL_SECONDS, remaining))


def release_lease(
    serial: str,
    *,
    agent_id: str | None = None,
    lock_dir: str | Path | None = None,
    lease_token: str | None = None,
) -> dict[str, Any]:
    """Release a device lease if unowned, expired, or owned by the caller."""
    clean_serial = validate_serial(serial)
    clean_agent = validate_agent_id(agent_id) if agent_id is not None else None
    resolved_dir = resolve_lock_dir(lock_dir)
    lock_path, meta_path = _lease_paths(clean_serial, resolved_dir)

    release_guard = nullcontext()
    if lease_token is None:
        # Metadata is only a retry hint; release authority is rechecked under both locks.
        hint = _read_lease_meta(meta_path)
        retry_seconds = 0 if hint and hint.get("exec_owner") else 2.0
        release_guard = _os_file_lock(lock_path.with_suffix(".exec.lock"), retry_seconds=retry_seconds)
    with release_guard, _os_file_lock(lock_path):
        now_epoch = time.time()
        existing = _read_lease_meta(meta_path)
        if existing is None:
            return {
                "status": "not_held",
                "serial": clean_serial,
                "released": False,
            }

        active = _is_lease_active(existing, now_epoch)
        if lease_token is not None and existing.get("lease_token") != lease_token:
            return {"status": "skipped_different_owner", "serial": clean_serial, "released": False}
        if active and existing.get("exec_owner") and lease_token is None:
            raise DroidChaosError("E_DEVICE_BUSY", "Active lease exec requires its ownership token for release", "lease", exit_code=EXIT_DEVICE_BUSY)
        if active:
            if clean_agent is not None and existing.get("agent_id") != clean_agent:
                raise DroidChaosError(
                    "E_DEVICE_BUSY",
                    (
                        f"Cannot release active lease on {clean_serial!r} owned by "
                        f"{existing.get('agent_id')!r} as {clean_agent!r}"
                    ),
                    "lease",
                    exit_code=EXIT_DEVICE_BUSY,
                )

        try:
            meta_path.unlink(missing_ok=True)
        except OSError as exc:
            raise DroidChaosError("E_IO", f"Failed to remove lease metadata: {exc}", "lease") from exc

        return {
            "status": "released",
            "serial": clean_serial,
            "released": True,
            "previous_agent_id": existing.get("agent_id"),
        }


def _cmd_record(result: CommandResult) -> dict[str, Any]:
    return {
        "args": list(result.args),
        "returncode": result.returncode,
        "timed_out": result.timed_out,
        "duration_ms": result.duration_ms,
    }


def _probe_airplane_mode(transport: AdbTransport) -> tuple[str | None, dict[str, Any]]:
    res = transport.run(("shell", "settings", "get", "global", "airplane_mode_on"), timeout_ms=10_000)
    rec = _cmd_record(res)
    if res.timed_out or res.returncode != 0:
        return None, rec
    raw = res.stdout.strip()
    if raw in ("0", "1"):
        return raw, rec
    return None, rec


def _restore_airgap_state(transport: AdbTransport, *, enable: bool) -> dict[str, Any]:
    mode_arg = "enable" if enable else "disable"
    flag_val = "1" if enable else "0"
    bcast_val = "true" if enable else "false"
    commands: list[dict[str, Any]] = []

    cmd_res = transport.run(("shell", "cmd", "connectivity", "airplane-mode", mode_arg), timeout_ms=15_000)
    commands.append(_cmd_record(cmd_res))
    if cmd_res.timed_out:
        return {
            "restored_mode": mode_arg,
            "restored_ok": False,
            "error": "command_timeout",
            "commands": commands,
        }
    if cmd_res.returncode == 0:
        return {
            "restored_mode": mode_arg,
            "restored_ok": True,
            "commands": commands,
        }

    put_res = transport.run(("shell", "settings", "put", "global", "airplane_mode_on", flag_val), timeout_ms=15_000)
    commands.append(_cmd_record(put_res))
    bcast_res = transport.run(
        ("shell", "am", "broadcast", "-a", "android.intent.action.AIRPLANE_MODE", "--ez", "state", bcast_val),
        timeout_ms=15_000,
    )
    commands.append(_cmd_record(bcast_res))
    ok = not put_res.timed_out and put_res.returncode == 0 and not bcast_res.timed_out and bcast_res.returncode == 0
    return {
        "restored_mode": mode_arg,
        "restored_ok": ok,
        "commands": commands,
    }


def parse_crash_tombstones(logcat_text: str, package_name: str | None = None) -> dict[str, Any]:
    """Extract SIGSEGV, SIGABRT, dlopen failed, and 16 KB/ELF alignment errors from crash logcat."""
    lines = logcat_text.splitlines()
    findings: list[dict[str, Any]] = []
    category_counts = {
        "sigsegv": 0,
        "sigabrt": 0,
        "dlopen_failed": 0,
        "elf_16kb_alignment": 0,
        "other_fatal": 0,
    }

    for idx, line in enumerate(lines):
        category: str | None = None
        signal_label: str | None = None
        if ELF_16KB_RE.search(line):
            category = "elf_16kb_alignment"
            signal_label = "16KB_ELF_ALIGNMENT"
        elif DLOPEN_FAILED_RE.search(line):
            category = "dlopen_failed"
            signal_label = "DLOPEN_FAILED"
        elif SIGSEGV_RE.search(line):
            category = "sigsegv"
            signal_label = "SIGSEGV"
        elif SIGABRT_RE.search(line):
            category = "sigabrt"
            signal_label = "SIGABRT"
        elif FATAL_SIGNAL_RE.search(line):
            category = "other_fatal"
            signal_label = "FATAL_SIGNAL"

        if category is None:
            continue

        window_start = max(0, idx - 3)
        window_end = min(len(lines), idx + 4)
        context = "\n".join(lines[window_start:window_end])

        proc_match = PROCESS_LINE_RE.search(context) or TOMBSTONE_PKG_RE.search(context)
        attributed_pkg = proc_match.group(1) if proc_match else None
        if package_name is not None:
            if attributed_pkg is not None and attributed_pkg != package_name:
                continue
            pkg_matched = (package_name in context) or (attributed_pkg is None)
        else:
            pkg_matched = False

        category_counts[category] += 1
        if len(findings) < MAX_FINDINGS:
            excerpt = line if len(line) <= MAX_EXCERPT_CHARS else line[: MAX_EXCERPT_CHARS - 3] + "..."
            findings.append(
                {
                    "category": category,
                    "signal": signal_label,
                    "line_number": idx + 1,
                    "package_matched": pkg_matched,
                    "excerpt": excerpt,
                }
            )

    total = sum(category_counts.values())
    return {
        "package_name": package_name,
        "crash_detected": total > 0,
        "finding_count": total,
        "category_counts": category_counts,
        "findings": findings,
    }


def _capture_crash_tombstones(transport: AdbTransport, package_name: str | None) -> dict[str, Any]:
    res = transport.run(("logcat", "-d", "-b", "crash"), timeout_ms=15_000)
    if res.timed_out or res.returncode != 0:
        return {
            "captured": False,
            "command_ok": False,
            "package_name": package_name,
            "crash_detected": False,
            "finding_count": 0,
            "category_counts": {
                "sigsegv": 0,
                "sigabrt": 0,
                "dlopen_failed": 0,
                "elf_16kb_alignment": 0,
                "other_fatal": 0,
            },
            "findings": [],
            "command": _cmd_record(res),
        }
    parsed = parse_crash_tombstones(res.stdout, package_name=package_name)
    return {
        "captured": True,
        "command_ok": True,
        **parsed,
        "command": _cmd_record(res),
    }


def render_lease_report_html(report: dict[str, Any]) -> str:
    """Render a zero-script, CSP-hardened static HTML lease execution report."""
    esc = html.escape
    crash = report.get("crash_capture") or {}
    teardown = report.get("airgap_teardown") or {}
    findings = crash.get("findings") or []
    passed = report["exit_code"] == 0
    status_cls = "status-pass" if passed else "status-fail"
    status_txt = "PASSED" if passed else "FAILED / SEE EXECUTION AND CLEANUP"

    finding_rows = []
    for item in findings:
        finding_rows.append(
            "<tr>"
            f"<td>{esc(str(item.get('line_number', '')))}</td>"
            f"<td><code>{esc(str(item.get('category', '')))}</code></td>"
            f"<td><code>{esc(str(item.get('signal', '')))}</code></td>"
            f"<td><code>{esc(str(item.get('excerpt', '')))}</code></td>"
            "</tr>"
        )
    findings_html = (
        "<table><thead><tr><th>Line</th><th>Category</th><th>Signal</th><th>Excerpt</th></tr></thead>"
        f"<tbody>{''.join(finding_rows)}</tbody></table>"
        if finding_rows
        else "<p class='muted'>No SIGSEGV, SIGABRT, dlopen failed, or 16 KB/ELF alignment errors detected.</p>"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        f"<meta http-equiv='Content-Security-Policy' content=\"{CSP}\">"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        "<title>droid-chaos lease report</title>"
        "<style>"
        "body{font-family:system-ui,-apple-system,Segoe UI,Roboto,sans-serif;margin:0;padding:24px;background:#f4f7fb;color:#142130}"
        "main{max-width:1040px;margin:0 auto;background:#fff;border:1px solid #d9e2ec;border-radius:12px;padding:24px}"
        "h1,h2{margin:0 0 12px}.grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(190px,1fr));gap:12px;margin:16px 0}"
        ".card{background:#f8fafc;border:1px solid #dce5ef;border-radius:8px;padding:10px 12px}"
        ".label{font-size:11px;text-transform:uppercase;color:#526477;font-weight:700}"
        ".value{font-size:16px;font-weight:700;margin-top:4px;overflow-wrap:anywhere}"
        ".status-pass{color:#166534}.status-fail{color:#991b1b}"
        "table{border-collapse:collapse;width:100%;font-size:13px;margin-top:10px}"
        "th,td{border:1px solid #dce3eb;padding:8px;text-align:left;vertical-align:top;overflow-wrap:anywhere}"
        "th{background:#eef3f8}code{font-family:ui-monospace,Consolas,monospace;font-size:90%}.muted{color:#64748b}"
        "</style></head><body><main>"
        f"<h1>droid-chaos lease report <span class='{status_cls}'>({esc(status_txt)})</span></h1>"
        f"<p class='muted'>Tool v{esc(str(report['tool_version']))} · Mode: <code>{esc(str(report['execution_mode']))}</code></p>"
        f"<p>Session: <code>{esc(str(report['session_id']))}</code></p>"
        "<div class='grid'>"
        f"<div class='card'><div class='label'>Serial</div><div class='value'>{esc(str(report['serial']))}</div></div>"
        f"<div class='card'><div class='label'>Agent ID</div><div class='value'>{esc(str(report['agent_id']))}</div></div>"
        f"<div class='card'><div class='label'>Package</div><div class='value'>{esc(str(report.get('package_name') or 'N/A'))}</div></div>"
        f"<div class='card'><div class='label'>Command Exit</div><div class='value'>{esc(str(report['command_returncode']))}</div></div>"
        f"<div class='card'><div class='label'>Airgap Teardown</div><div class='value'>{esc(str(teardown.get('restored_mode') if teardown.get('requested') else 'not requested'))}</div></div>"
        f"<div class='card'><div class='label'>Crash Findings</div><div class='value'>{esc(str(crash.get('finding_count', 0)))}</div></div>"
        "</div>"
        "<h2>Crash &amp; 16 KB / JNI Tombstone Findings</h2>"
        f"{findings_html}"
        "<h2>Execution and cleanup evidence</h2>"
        f"<pre style='white-space:pre-wrap;overflow-wrap:anywhere'>{esc(json.dumps({'exec_error': report.get('exec_error'), 'cleanup': report['cleanup']}, indent=2, ensure_ascii=True))}</pre>"
        "</main></body></html>\n"
    )


def _write_lease_reports(out_dir: str | Path, report: dict[str, Any]) -> dict[str, str]:
    out = check_output_target(out_dir)
    json_text = json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False) + "\n"
    html_text = render_lease_report_html(report)
    try:
        out.mkdir()
    except FileExistsError as exc:
        raise DroidChaosError(
            "E_OUTPUT_EXISTS",
            f"Output target already exists; choose a new directory: {out}",
            str(out),
        ) from exc
    except OSError as exc:
        raise DroidChaosError("E_IO", str(exc), str(out)) from exc

    json_path = out / "lease-report.json"
    html_path = out / "lease-report.html"
    try:
        for path, text in ((json_path, json_text), (html_path, html_text)):
            with path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
    except OSError as exc:
        raise DroidChaosError("E_IO", str(exc), str(out)) from exc
    return {
        "lease_report_json": str(json_path),
        "lease_report_html": str(html_path),
    }


def _validate_exec_command(cmd: Sequence[str]) -> tuple[str, ...]:
    tokens = list(cmd)
    if tokens and tokens[0] == "--":
        tokens = tokens[1:]
    if not tokens:
        reject("E_ARGUMENT", "lease exec requires a command after --", "arguments")
    for idx, tok in enumerate(tokens):
        if not isinstance(tok, str) or not tok or "\0" in tok:
            reject("E_ARGUMENT", f"Invalid command token at index {idx}", "arguments")
    return tuple(tokens)


def lease_exec(
    serial: str,
    cmd: Sequence[str],
    *,
    transport: AdbTransport,
    package_name: str | None = None,
    ttl: float = DEFAULT_TTL_SECONDS,
    wait_timeout: float = 10.0,
    agent_id: str | None = None,
    lock_dir: str | Path | None = None,
    restore_airgap: bool = False,
    capture_crash: bool = False,
    out_dir: str | Path | None = None,
    cmd_timeout: float | None = None,
    duration_seconds: float | None = None,
    session_id: str | None = None,
) -> dict[str, Any]:
    """Acquire device lease, run command with shell=False, perform crash-safe teardown, and optionally report."""
    clean_serial = validate_serial(serial)
    clean_pkg = validate_package_name(package_name)
    clean_cmd = _validate_exec_command(cmd)
    clean_ttl = validate_ttl(ttl)
    if cmd_timeout is not None and (type(cmd_timeout) not in (int, float) or not math.isfinite(cmd_timeout) or not 0 < cmd_timeout <= MAX_TTL_SECONDS):
        reject("E_ARGUMENT", "--cmd-timeout must be finite and positive (at most 86400s)", "cmd_timeout")
    if duration_seconds is not None:
        if type(duration_seconds) not in (int, float) or not math.isfinite(duration_seconds) or not 0 < duration_seconds <= 3600:
            reject("E_ARGUMENT", "--duration-seconds must be finite and in (0, 3600]", "duration_seconds")
        if cmd_timeout is None or cmd_timeout < duration_seconds:
            reject("E_ARGUMENT", "Sustained lease exec requires --cmd-timeout >= --duration-seconds", "cmd_timeout")
        if clean_ttl < cmd_timeout + CLEANUP_RESERVE_SECONDS:
            reject("E_ARGUMENT", "Sustained lease TTL must cover --cmd-timeout plus 75s cleanup reserve", "ttl")
    inherited_session = os.environ.get("DROID_CHAOS_SESSION_ID")
    if inherited_session is not None and session_id is not None and inherited_session != session_id:
        reject("E_ARGUMENT", "--session-id differs from the enclosing lease session", "session_id")
    effective_session = validate_session_id(session_id if session_id is not None else (
        inherited_session if inherited_session is not None else f"session-{uuid.uuid4().hex}"))
    if out_dir is not None:
        check_output_target(out_dir)

    resolved_dir = resolve_lock_dir(lock_dir)
    # Keep the OS guard through teardown, including metadata expiry or wall-clock jumps.
    execution_guard = ExitStack()
    try:
        lease_info = acquire_lease(clean_serial, ttl=clean_ttl, wait_timeout=wait_timeout,
                                   agent_id=agent_id, lock_dir=resolved_dir,
                                   session_id=effective_session, _execution_guard=execution_guard)
    except BaseException:
        execution_guard.close()
        raise

    initial_airplane_mode: str | None = None
    initial_probe_cmd: dict[str, Any] | None = None
    cmd_returncode = 1
    cmd_timed_out = False
    exec_error: str | None = None
    exec_failure: dict[str, str] | None = None
    start_ms = time.monotonic() * 1000.0
    crash_capture: dict[str, Any] | None = None
    airgap_teardown: dict[str, Any] = {"requested": bool(restore_airgap)}
    cleanup_errors: list[dict[str, str]] = []
    release_info: dict[str, Any] = {"released": False}
    child_env = dict(os.environ, DROID_CHAOS_SESSION_ID=effective_session)

    try:
        if restore_airgap:
            initial_airplane_mode, initial_probe_cmd = _probe_airplane_mode(transport)
            if initial_airplane_mode is None:
                raise DroidChaosError("E_IO", "Initial airplane-mode state unavailable; command was not started", "airgap")
        completed = subprocess.run(clean_cmd, shell=False, check=False, timeout=cmd_timeout, env=child_env)
        cmd_returncode = int(completed.returncode)
    except subprocess.TimeoutExpired:
        cmd_returncode = 124
        cmd_timed_out = True
        exec_error = "command_timeout"
    except (DroidChaosError, OSError) as exc:
        cmd_returncode = exc.exit_code if isinstance(exc, DroidChaosError) else 2
        exec_error = str(exc)
        exec_failure = {"session_id": effective_session, "code": exc.code if isinstance(exc, DroidChaosError) else "E_IO",
                        "message": str(exc), "location": exc.location if isinstance(exc, DroidChaosError) else "cmd"}
    finally:
        try:
            if capture_crash:
                try:
                    crash_capture = _capture_crash_tombstones(transport, clean_pkg)
                    if not crash_capture.get("command_ok"):
                        cleanup_errors.append({"session_id": effective_session, "stage": "crash_capture", "error": "capture_unavailable"})
                except Exception as exc:
                    cleanup_errors.append({"session_id": effective_session, "stage": "crash_capture", "error": str(exc)})
            if restore_airgap:
                try:
                    if initial_airplane_mode is None:
                        airgap_teardown = {"requested": True, "restored_ok": False, "error": "initial_state_unavailable"}
                    else:
                        airgap_teardown = {"requested": True, "initial_airplane_mode": initial_airplane_mode,
                                           "initial_probe_command": initial_probe_cmd,
                                           **_restore_airgap_state(transport, enable=initial_airplane_mode == "1")}
                    if not airgap_teardown.get("restored_ok"):
                        cleanup_errors.append({"session_id": effective_session, "stage": "airgap_restore", "error": airgap_teardown.get("error", "restore_failed")})
                except Exception as exc:
                    airgap_teardown = {"requested": True, "restored_ok": False, "error": str(exc)}
                    cleanup_errors.append({"session_id": effective_session, "stage": "airgap_restore", "error": str(exc)})
        finally:
            try:
                release_info = release_lease(clean_serial, agent_id=lease_info["agent_id"], lock_dir=lock_dir,
                                             lease_token=lease_info["lease_token"])
                if not release_info.get("released"):
                    cleanup_errors.append({"session_id": effective_session, "stage": "lease_release", "error": release_info.get("status", "release_failed")})
            except Exception as exc:
                cleanup_errors.append({"session_id": effective_session, "stage": "lease_release", "error": str(exc)})
            finally:
                execution_guard.close()

    duration_ms = round(max(time.monotonic() * 1000.0 - start_ms, 0.0), 3)
    crash_detected = bool(crash_capture and crash_capture.get("crash_detected"))
    exit_code = cmd_returncode if cmd_returncode != 0 else (1 if crash_detected or cleanup_errors else 0)

    report: dict[str, Any] = {
        "schema_version": 1,
        "session_id": effective_session,
        "report_kind": "droid_chaos_lease_report",
        "tool_version": __version__,
        "execution_mode": transport.execution_mode,
        "serial": clean_serial,
        "agent_id": lease_info["agent_id"],
        "package_name": clean_pkg,
        "command": list(clean_cmd),
        "command_returncode": cmd_returncode,
        "command_timed_out": cmd_timed_out,
        "duration_ms": duration_ms,
        "exit_code": exit_code,
        "lease": {
            "acquired_at": lease_info["acquired_at"],
            "expires_at": lease_info["expires_at"],
            "ttl_seconds": lease_info["ttl_seconds"],
            "took_over_expired": lease_info["took_over_expired"],
            "released": release_info.get("released", False),
            "declared_duration_seconds": duration_seconds,
            "command_timeout_seconds": cmd_timeout,
            "cleanup_reserve_seconds": CLEANUP_RESERVE_SECONDS if duration_seconds is not None else None,
        },
        "airgap_teardown": airgap_teardown,
        "crash_capture": crash_capture,
        "cleanup": {"session_id": effective_session, "ok": not cleanup_errors,
                    "lease_released": release_info.get("released", False), "errors": cleanup_errors},
        "exec_failure": exec_failure,
    }
    if exec_error is not None:
        report["exec_error"] = exec_error

    written: dict[str, str] = {}
    if out_dir is not None:
        written = _write_lease_reports(out_dir, report)

    return {
        "status": "passed" if exit_code == 0 else "failed",
        "session_id": effective_session,
        "exit_code": exit_code,
        "serial": clean_serial,
        "agent_id": lease_info["agent_id"],
        "command_returncode": cmd_returncode,
        "command_timed_out": cmd_timed_out,
        "crash_detected": crash_detected,
        "airgap_restored": airgap_teardown.get("restored_ok") if restore_airgap else None,
        "lease_released": release_info.get("released", False),
        "cleanup_ok": not cleanup_errors,
        **written,
    }
