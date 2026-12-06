"""Unit tests for device lease locking, crash-safe teardown, and 16 KB/JNI tombstone capture."""

from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from droid_chaos import cli
from droid_chaos import lease as lease_module
from droid_chaos.errors import DroidChaosError
from droid_chaos.lease import (
    EXIT_DEVICE_BUSY,
    acquire_lease,
    lease_exec,
    parse_crash_tombstones,
    release_lease,
)
from droid_chaos.report import CSP
from droid_chaos.transport import MockAdbTransport


def _make_mock_transport(
    serial: str = "emulator-5554",
    *,
    airplane_mode: str = "0",
    cmd_connectivity_rc: int = 0,
    crash_logcat: str = "",
) -> MockAdbTransport:
    fixture = {
        "schema_version": 1,
        "fixture_kind": "synthetic_mock_device",
        "serial": serial,
        "command_rules": [
            {
                "match_args": ["shell", "settings", "get", "global", "airplane_mode_on"],
                "responses": [{"returncode": 0, "stdout": airplane_mode, "stderr": "", "latency_ms": 1}],
            },
            {
                "match_prefix": ["shell", "cmd", "connectivity", "airplane-mode"],
                "responses": [
                    {
                        "returncode": cmd_connectivity_rc,
                        "stdout": "ok" if cmd_connectivity_rc == 0 else "",
                        "stderr": "" if cmd_connectivity_rc == 0 else "cmd connectivity unavailable",
                        "latency_ms": 1,
                    }
                ],
            },
            {
                "match_args": ["logcat", "-d", "-b", "crash"],
                "responses": [{"returncode": 0, "stdout": crash_logcat, "stderr": "", "latency_ms": 1}],
            },
        ],
    }
    return MockAdbTransport(fixture)


class LeaseLockTests(unittest.TestCase):
    def test_owner_release_waits_for_acquirer_inspection_guard(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            acquire_lease("mock-review", agent_id="holder", ttl=60, lock_dir=tmp)
            inspecting, proceed = threading.Event(), threading.Event()
            releasing, released = threading.Event(), threading.Event()
            outcomes = {}
            original_read = lease_module._read_lease_meta

            def paused_read(path):
                if threading.current_thread().name == "lease-waiter" and not inspecting.is_set():
                    inspecting.set()
                    if not proceed.wait(2):
                        raise AssertionError("Timed out waiting to finish metadata inspection")
                return original_read(path)

            def wait_for_lease():
                try:
                    outcomes["waiter"] = acquire_lease("mock-review", agent_id="waiter", wait_timeout=1, lock_dir=tmp)
                except DroidChaosError as exc:
                    outcomes["waiter_error"] = exc.code

            def release_holder():
                releasing.set()
                try:
                    outcomes["release"] = release_lease("mock-review", agent_id="holder", lock_dir=tmp)
                except DroidChaosError as exc:
                    outcomes["release_error"] = exc.code
                finally:
                    released.set()

            waiter = threading.Thread(target=wait_for_lease, name="lease-waiter")
            releaser = threading.Thread(target=release_holder, name="holder-release")
            with patch("droid_chaos.lease._read_lease_meta", side_effect=paused_read):
                waiter.start()
                try:
                    self.assertTrue(inspecting.wait(1))
                    releaser.start()
                    self.assertTrue(releasing.wait(1))
                    self.assertFalse(released.wait(0.05), f"Owner release failed during temporary inspection: {outcomes}")
                finally:
                    proceed.set()
                    if releaser.ident is not None:
                        releaser.join(2)
                    waiter.join(2)
            self.assertFalse(waiter.is_alive())
            self.assertFalse(releaser.is_alive())
            self.assertNotIn("release_error", outcomes)
            self.assertNotIn("waiter_error", outcomes)
            self.assertTrue(outcomes["release"]["released"])
            self.assertEqual(outcomes["waiter"]["agent_id"], "waiter")

    def test_acquire_and_release_writes_and_clears_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquired = acquire_lease("127.0.0.1:5555", ttl=30, agent_id="agent-a", lock_dir=lock_dir)
            self.assertEqual(acquired["status"], "acquired")
            self.assertEqual(acquired["serial"], "127.0.0.1:5555")
            self.assertEqual(acquired["agent_id"], "agent-a")
            self.assertFalse(acquired["took_over_expired"])

            meta_files = list(lock_dir.glob("*.json"))
            self.assertEqual(len(meta_files), 1)
            meta = json.loads(meta_files[0].read_text(encoding="utf-8"))
            for key in ("serial", "agent_id", "pid", "acquired_at", "expires_at"):
                self.assertIn(key, meta)

            released = release_lease("127.0.0.1:5555", agent_id="agent-a", lock_dir=lock_dir)
            self.assertTrue(released["released"])
            self.assertEqual(list(lock_dir.glob("*.json")), [])

    def test_busy_contention_returns_e_device_busy_exit_5(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lease("emulator-5554", ttl=60, agent_id="agent-a", lock_dir=lock_dir)

            with self.assertRaises(DroidChaosError) as ctx:
                acquire_lease("emulator-5554", ttl=60, wait_timeout=0, agent_id="agent-b", lock_dir=lock_dir)
            self.assertEqual(ctx.exception.code, "E_DEVICE_BUSY")
            self.assertEqual(ctx.exception.exit_code, EXIT_DEVICE_BUSY)

            stderr_buf = io.StringIO()
            with redirect_stderr(stderr_buf):
                rc = cli.main(
                    [
                        "lease",
                        "acquire",
                        "--serial",
                        "emulator-5554",
                        "--wait-timeout",
                        "0",
                        "--agent-id",
                        "agent-b",
                        "--lock-dir",
                        str(lock_dir),
                    ]
                )
            self.assertEqual(rc, 5)
            err_payload = json.loads(stderr_buf.getvalue())
            self.assertEqual(err_payload["error"]["code"], "E_DEVICE_BUSY")

            with self.assertRaises(DroidChaosError) as rel_ctx:
                release_lease("emulator-5554", agent_id="agent-b", lock_dir=lock_dir)
            self.assertEqual(rel_ctx.exception.code, "E_DEVICE_BUSY")

    def test_expired_ttl_takeover_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lease("emulator-5554", ttl=0.05, agent_id="agent-a", lock_dir=lock_dir)
            time.sleep(0.12)
            taken = acquire_lease("emulator-5554", ttl=30, agent_id="agent-b", lock_dir=lock_dir)
            self.assertTrue(taken["took_over_expired"])
            self.assertEqual(taken["agent_id"], "agent-b")

    def test_wait_timeout_succeeds_when_holder_releases_in_time(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            acquire_lease("emulator-5554", ttl=30, agent_id="agent-a", lock_dir=lock_dir)

            def _release_soon() -> None:
                time.sleep(0.12)
                release_lease("emulator-5554", agent_id="agent-a", lock_dir=lock_dir)

            worker = threading.Thread(target=_release_soon, daemon=True)
            worker.start()
            acquired = acquire_lease(
                "emulator-5554",
                ttl=30,
                wait_timeout=2.0,
                agent_id="agent-b",
                lock_dir=lock_dir,
            )
            worker.join(timeout=2.0)
            self.assertEqual(acquired["agent_id"], "agent-b")

    def test_serial_and_package_validation_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(DroidChaosError) as s_ctx:
                acquire_lease("-bad-serial", lock_dir=tmp)
            self.assertEqual(s_ctx.exception.code, "E_ARGUMENT")

            transport = _make_mock_transport()
            with self.assertRaises(DroidChaosError) as p_ctx:
                lease_exec(
                    "emulator-5554",
                    [sys.executable, "-c", "print('ok')"],
                    transport=transport,
                    package_name="not_a_package",
                    lock_dir=tmp,
                )
            self.assertEqual(p_ctx.exception.code, "E_ARGUMENT")


class LeaseExecTeardownAndCrashTests(unittest.TestCase):
    def test_waiting_exec_allows_existing_holder_to_release(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            acquire_lease("mock-soak", agent_id="first", lock_dir=tmp)
            errors = []

            def release_first():
                time.sleep(0.08)
                try:
                    release_lease("mock-soak", agent_id="first", lock_dir=tmp)
                except Exception as exc:
                    errors.append(str(exc))

            thread = threading.Thread(target=release_first)
            thread.start()
            self.addCleanup(thread.join)
            try:
                result = lease_exec("mock-soak", [sys.executable, "-c", "pass"], transport=_make_mock_transport("mock-soak"),
                                    agent_id="second", lock_dir=tmp, wait_timeout=0.5)
            except DroidChaosError as exc:
                self.fail(f"Waiting exec prevented the existing owner releasing: {exc}; {errors}")
            self.assertTrue(result["lease_released"])
            self.assertEqual(errors, [])

    def test_exec_owner_cannot_be_replaced_or_released_during_command(self) -> None:
        for forged_hint in (False, True):
            with self.subTest(forged_hint=forged_hint), tempfile.TemporaryDirectory() as tmp:
                def check_owner(*args, **kwargs):
                    for metadata in Path(tmp).glob("*.json"):
                        content = json.loads(metadata.read_text())
                        content["expires_at"] = "2000-01-01T00:00:00.000Z"
                        if forged_hint:
                            content["exec_owner"] = False
                        metadata.write_text(json.dumps(content))
                    for agent in ("owner", "other"):
                        with self.assertRaises(DroidChaosError) as ctx:
                            acquire_lease("mock-soak", agent_id=agent, lock_dir=tmp)
                        self.assertEqual(ctx.exception.code, "E_DEVICE_BUSY")
                    started = time.monotonic()
                    with self.assertRaises(DroidChaosError) as ctx:
                        release_lease("mock-soak", agent_id="owner", lock_dir=tmp)
                    self.assertEqual(ctx.exception.code, "E_DEVICE_BUSY")
                    self.assertLess(time.monotonic() - started, 2.5)
                    wrong_token = release_lease("mock-soak", agent_id="owner", lock_dir=tmp, lease_token="wrong-token")
                    self.assertFalse(wrong_token["released"])
                    return type("Completed", (), {"returncode": 0})()

                with patch("droid_chaos.lease.subprocess.run", side_effect=check_owner):
                    result = lease_exec("mock-soak", [sys.executable, "-c", "pass"],
                                        transport=_make_mock_transport("mock-soak"), agent_id="owner",
                                        session_id="owner-session", duration_seconds=300, cmd_timeout=345, ttl=420,
                                        lock_dir=tmp)
                self.assertTrue(result["lease_released"])

    def test_initial_probe_exception_and_spawn_error_leave_failure_reports(self) -> None:
        for stage in ("initial", "spawn"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as tmp:
                target = "droid_chaos.lease._probe_airplane_mode" if stage == "initial" else "droid_chaos.lease.subprocess.run"
                error = DroidChaosError("E_IO", "initial probe failed", "airgap") if stage == "initial" else OSError("spawn failed")
                with patch(target, side_effect=error):
                    try:
                        result = lease_exec("mock-soak", [sys.executable, "-c", "pass"],
                                            transport=_make_mock_transport("mock-soak"), restore_airgap=stage == "initial",
                                            session_id="failure-session", lock_dir=Path(tmp) / "locks", out_dir=Path(tmp) / "out")
                    except Exception as exc:
                        self.fail(f"Expected retained failure report and cleanup, got {exc}")
                self.assertNotEqual(result["exit_code"], 0)
                self.assertTrue(result["lease_released"])
                report = json.loads((Path(tmp) / "out" / "lease-report.json").read_text())
                self.assertEqual(report["session_id"], "failure-session")
                self.assertIn("failed", report["exec_error"])

    def test_cleanup_exception_still_releases_and_records_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with patch("droid_chaos.lease._capture_crash_tombstones", side_effect=DroidChaosError("E_IO", "capture failed", "crash")):
                result = lease_exec("mock-soak", [sys.executable, "-c", "pass"],
                                    transport=_make_mock_transport("mock-soak"), capture_crash=True,
                                    session_id="cleanup-session", lock_dir=Path(tmp) / "locks", out_dir=Path(tmp) / "out")
            self.assertEqual(result["exit_code"], 1)
            self.assertTrue(result["lease_released"])
            report = json.loads((Path(tmp) / "out" / "lease-report.json").read_text())
            self.assertEqual(report["cleanup"]["session_id"], "cleanup-session")
            self.assertFalse(report["cleanup"]["ok"])
            self.assertIn("capture failed", report["cleanup"]["errors"][0]["error"])

    def test_sustained_cli_session_env_report_and_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            fixture = root / "fixture.json"
            fixture.write_text(json.dumps({"schema_version": 1, "fixture_kind": "synthetic_mock_device",
                                           "serial": "mock-soak", "command_rules": []}), encoding="utf-8")
            child = root / "child.json"
            stdout, stderr = io.StringIO(), io.StringIO()
            with redirect_stdout(stdout), redirect_stderr(stderr):
                rc = cli.main(["lease", "exec", "--serial", "mock-soak", "--mock-fixture", str(fixture),
                               "--duration-seconds", "300", "--cmd-timeout", "345", "--ttl", "420",
                               "--session-id", "soak-session", "--lock-dir", str(root / "locks"),
                               "--out", str(root / "out"), "--", sys.executable, "-c",
                               "import os,json,pathlib,sys; pathlib.Path(sys.argv[1]).write_text(json.dumps(dict(session_id=os.environ['DROID_CHAOS_SESSION_ID'])))",
                               str(child)])
            self.assertEqual(rc, 0, stderr.getvalue())
            self.assertEqual(json.loads(child.read_text())["session_id"], "soak-session")
            report = json.loads((root / "out" / "lease-report.json").read_text())
            self.assertEqual(report["session_id"], "soak-session")
            self.assertEqual(report["cleanup"]["session_id"], "soak-session")
            self.assertTrue(report["cleanup"]["lease_released"])
            self.assertEqual(report["lease"]["cleanup_reserve_seconds"], 75)
            self.assertEqual(list((root / "locks").glob("*.json")), [])

    def test_sustained_budget_rejects_before_child_and_finite_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "ran"
            command = [sys.executable, "-c", "import pathlib,sys; pathlib.Path(sys.argv[1]).touch()", str(marker)]
            for opts in ({"duration_seconds": 300, "ttl": 60, "cmd_timeout": 345},
                         {"duration_seconds": 300, "ttl": 420, "cmd_timeout": 299},
                         {"duration_seconds": 300, "ttl": 420},
                         {"duration_seconds": float("nan")},
                         {"duration_seconds": True},
                         {"ttl": float("nan")},
                         {"cmd_timeout": float("inf")}):
                with self.subTest(opts=opts), self.assertRaises(DroidChaosError):
                    lease_exec("mock-soak", command, transport=_make_mock_transport("mock-soak"),
                               lock_dir=Path(tmp) / "locks", **opts)
            self.assertFalse(marker.exists())
            for bad_id in ("", False, "bad id"):
                with self.subTest(session_id=bad_id), self.assertRaises(DroidChaosError):
                    lease_exec("mock-soak", command, transport=_make_mock_transport("mock-soak"),
                               session_id=bad_id, lock_dir=Path(tmp) / "locks")

    def test_crash_safe_teardown_restores_airgap_on_failing_subprocess(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            transport = _make_mock_transport(airplane_mode="0", cmd_connectivity_rc=1)
            res = lease_exec(
                "emulator-5554",
                [sys.executable, "-c", "import sys; sys.exit(7)"],
                transport=transport,
                agent_id="runner-1",
                lock_dir=lock_dir,
                restore_airgap=True,
            )
            self.assertEqual(res["exit_code"], 7)
            self.assertTrue(res["airgap_restored"])
            self.assertTrue(res["lease_released"])
            executed_args = [entry.args for entry in transport.command_log]
            self.assertIn(("shell", "cmd", "connectivity", "airplane-mode", "disable"), executed_args)
            self.assertIn(("shell", "settings", "put", "global", "airplane_mode_on", "0"), executed_args)

    def test_crash_safe_teardown_restores_airgap_on_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_dir = Path(tmp) / "locks"
            transport = _make_mock_transport(airplane_mode="1", cmd_connectivity_rc=0)
            res = lease_exec(
                "emulator-5554",
                [sys.executable, "-c", "import time; time.sleep(2)"],
                transport=transport,
                agent_id="runner-timeout",
                lock_dir=lock_dir,
                restore_airgap=True,
                cmd_timeout=0.1,
            )
            self.assertEqual(res["exit_code"], 124)
            self.assertTrue(res["command_timed_out"])
            self.assertTrue(res["airgap_restored"])
            self.assertTrue(res["lease_released"])
            executed_args = [entry.args for entry in transport.command_log]
            self.assertIn(("shell", "cmd", "connectivity", "airplane-mode", "enable"), executed_args)

    def test_capture_crash_extracts_sigsegv_dlopen_16kb_and_writes_csp_reports(self) -> None:
        crash_log = "\n".join(
            [
                "12-04 10:00:00.100  1234  1234 F DEBUG   : Process: com.example.app, PID: 1234",
                "12-04 10:00:00.101  1234  1234 F libc    : Fatal signal 11 (SIGSEGV), code 1 (SEGV_MAPERR)",
                "12-04 10:00:00.200  1234  1234 E AndroidRuntime: java.lang.UnsatisfiedLinkError: dlopen failed: library \"libfoo.so\" not 16 KB aligned",
                "12-04 10:00:00.300  1234  1234 E linker  : ELF load segment alignment check failed for 16384 page size <script>alert(1)</script>",
                "12-04 10:00:00.400  9999  9999 F DEBUG   : Process: com.other.app, PID: 9999",
                "12-04 10:00:00.401  9999  9999 F libc    : Fatal signal 6 (SIGABRT), code -1",
            ]
        )
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            lock_dir = tmp_path / "locks"
            out_dir = tmp_path / "lease-out"
            transport = _make_mock_transport(crash_logcat=crash_log)

            res = lease_exec(
                "emulator-5554",
                [sys.executable, "-c", "print('probe done')"],
                transport=transport,
                package_name="com.example.app",
                agent_id="probe-agent",
                lock_dir=lock_dir,
                restore_airgap=True,
                capture_crash=True,
                out_dir=out_dir,
            )
            self.assertEqual(res["exit_code"], 1)
            self.assertTrue(res["crash_detected"])
            self.assertTrue(res["lease_released"])

            report_json_path = out_dir / "lease-report.json"
            report_html_path = out_dir / "lease-report.html"
            self.assertTrue(report_json_path.is_file())
            self.assertTrue(report_html_path.is_file())

            report_raw = report_json_path.read_text(encoding="utf-8")
            report_data = json.loads(report_raw)
            self.assertEqual(report_data["crash_capture"]["finding_count"], 3)
            counts = report_data["crash_capture"]["category_counts"]
            self.assertEqual(counts["sigsegv"], 1)
            self.assertEqual(counts["elf_16kb_alignment"], 2)
            self.assertEqual(counts["sigabrt"], 0)

            html_raw = report_html_path.read_text(encoding="utf-8")
            self.assertIn(CSP, html_raw)
            self.assertNotIn("<script>alert(1)</script>", html_raw)
            self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_raw)
            # Ensure no host absolute paths leak into report JSON or HTML.
            self.assertNotIn(str(tmp_path), report_raw)
            self.assertNotIn(str(tmp_path), html_raw)

            # Refuses existing --out directory with E_OUTPUT_EXISTS.
            with self.assertRaises(DroidChaosError) as out_ctx:
                lease_exec(
                    "emulator-5554",
                    [sys.executable, "-c", "print('x')"],
                    transport=transport,
                    lock_dir=lock_dir,
                    out_dir=out_dir,
                )
            self.assertEqual(out_ctx.exception.code, "E_OUTPUT_EXISTS")

    def test_parse_crash_tombstones_detects_dlopen_and_sigabrt(self) -> None:
        log = "\n".join(
            [
                "F libc    : Fatal signal 6 (SIGABRT), code -1 (SI_QUEUE)",
                "E linker  : dlopen failed: library \"libbar.so\" not found",
            ]
        )
        parsed = parse_crash_tombstones(log)
        self.assertTrue(parsed["crash_detected"])
        self.assertEqual(parsed["category_counts"]["sigabrt"], 1)
        self.assertEqual(parsed["category_counts"]["dlopen_failed"], 1)

    def test_cli_lease_exec_missing_initial_state_fails_with_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            fixture_path = tmp_path / "mock.json"
            fixture_path.write_text(
                json.dumps(
                    {
                        "schema_version": 1,
                        "fixture_kind": "synthetic_mock_device",
                        "serial": "emulator-5554",
                        "command_rules": [],
                    }
                ),
                encoding="utf-8",
            )
            stdout_buf = io.StringIO()
            with redirect_stdout(stdout_buf):
                rc = cli.main(
                    [
                        "lease",
                        "exec",
                        "--serial",
                        "emulator-5554",
                        "--mock-fixture",
                        str(fixture_path),
                        "--lock-dir",
                        str(tmp_path / "locks"),
                        "--restore-airgap",
                        "--",
                        sys.executable,
                        "-c",
                        "print('ok')",
                    ]
                )
            self.assertEqual(rc, 2)
            payload = json.loads(stdout_buf.getvalue())
            self.assertEqual(payload["status"], "failed")
            self.assertTrue(payload["lease_released"])
            self.assertFalse(payload["airgap_restored"])
            self.assertFalse(payload["cleanup_ok"])


if __name__ == "__main__":
    unittest.main()
