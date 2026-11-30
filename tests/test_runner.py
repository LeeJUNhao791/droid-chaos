"""Tests for chaos runner execution, airgap checks, logcat detection, and ADB transport safety."""

from __future__ import annotations

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from droid_chaos.errors import DroidChaosError
from droid_chaos.report import render_json
from droid_chaos.runner import detect_logcat_anomalies, parse_airgap_state, run_scenario
from droid_chaos.scenario import load_scenario_file, validate_scenario
from droid_chaos.transport import MockAdbTransport, SubprocessAdbTransport

ROOT = Path(__file__).resolve().parents[1]


def _make_fixture(rules: list[dict], *, device_state: str = "device") -> MockAdbTransport:
    return MockAdbTransport(
        {
            "schema_version": 1,
            "fixture_kind": "synthetic_mock_device",
            "serial": "mock-unit-01",
            "device_state": device_state,
            "command_rules": rules,
        }
    )


class RunnerExecutionTests(unittest.TestCase):
    def test_mock_pass_example_is_deterministic_and_marks_mock_simulation(self):
        scenario, scenario_info = load_scenario_file(ROOT / "examples" / "upgrade-and-airgap.json")
        t1 = MockAdbTransport.from_file(ROOT / "examples" / "mock-device-pass.json")
        t2 = MockAdbTransport.from_file(ROOT / "examples" / "mock-device-pass.json")

        r1 = run_scenario(scenario, t1, scenario_info=scenario_info)
        r2 = run_scenario(scenario, t2, scenario_info=scenario_info)

        self.assertEqual(render_json(r1), render_json(r2))
        self.assertEqual(r1["status"], "passed")
        self.assertEqual(r1["exit_code"], 0)
        self.assertEqual(r1["execution_mode"], "mock_simulation")
        self.assertEqual(r1["timing_source"], "simulated_clock")
        self.assertFalse(r1["is_real_device_evidence"])
        self.assertIn("MOCK SIMULATION", r1["honesty_banner"])
        self.assertEqual(r1["summary"]["steps_passed"], 11)
        self.assertEqual(r1["summary"]["recovery_timing_ms"], 1110.0)
        self.assertTrue(r1["summary"]["recovery_within_budget"])

    def test_mock_fail_example_detects_airgap_leak_and_skips_remaining(self):
        scenario, scenario_info = load_scenario_file(ROOT / "examples" / "upgrade-and-airgap.json")
        transport = MockAdbTransport.from_file(ROOT / "examples" / "mock-device-fail.json")
        report = run_scenario(scenario, transport, scenario_info=scenario_info)

        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["exit_code"], 1)
        self.assertFalse(report["is_real_device_evidence"])
        failed = report["steps"][4]
        self.assertEqual(failed["step_id"], "verify-airgap-isolated")
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["details"]["failure_reason"], "airgap_leak_active_network")
        self.assertEqual(failed["airgap_state"]["connected_transports"], ["WIFI"])
        self.assertEqual(report["summary"]["steps_skipped"], 6)

    def test_airgap_enable_falls_back_to_settings_put_when_cmd_connectivity_fails(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "airgap-fallback",
            "package_name": "com.example.app",
            "steps": [
                {"action": "airgap_enable"},
                {"action": "assert_airgap", "expected": "enabled"},
            ],
        })
        transport = _make_fixture([
            {
                "match_args": ["shell", "cmd", "connectivity", "airplane-mode", "enable"],
                "responses": [{"returncode": 1, "stdout": "", "stderr": "Unknown command"}],
            },
            {
                "match_args": ["shell", "settings", "get", "global", "airplane_mode_on"],
                "responses": [{"returncode": 0, "stdout": "1", "stderr": ""}],
            },
            {
                "match_args": ["shell", "dumpsys", "connectivity"],
                "responses": [{"returncode": 0, "stdout": "Active default network: none", "stderr": ""}],
            },
        ])
        report = run_scenario(scenario, transport)
        self.assertEqual(report["status"], "passed")
        executed_cmds = [cmd.args for cmd in transport.command_log]
        self.assertIn(("shell", "settings", "put", "global", "airplane_mode_on", "1"), executed_cmds)

    def test_downgrade_unexpectedly_allowed_fails(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "downgrade-allowed-bug",
            "package_name": "com.example.app",
            "steps": [{"action": "apk_downgrade_expect_reject", "apk_path": "old.apk"}],
        })
        transport = _make_fixture([
            {
                "match_args": ["install", "-r", "old.apk"],
                "responses": [{"returncode": 0, "stdout": "Success", "stderr": ""}],
            }
        ])
        report = run_scenario(scenario, transport)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["steps"][0]["details"]["failure_reason"], "downgrade_unexpectedly_allowed")

    def test_downgrade_with_wrong_error_code_fails(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "downgrade-wrong-code",
            "package_name": "com.example.app",
            "steps": [{"action": "apk_downgrade_expect_reject", "apk_path": "old.apk"}],
        })
        transport = _make_fixture([
            {
                "match_args": ["install", "-r", "old.apk"],
                "responses": [{
                    "returncode": 1,
                    "stdout": "",
                    "stderr": "Failure [INSTALL_FAILED_UPDATE_INCOMPATIBLE]",
                }],
            }
        ])
        report = run_scenario(scenario, transport)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["steps"][0]["details"]["failure_reason"], "unexpected_downgrade_error_code")

    def test_logcat_wait_timeout_and_latency_budget_failures(self):
        timeout_scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "wait-timeout",
            "package_name": "com.example.app",
            "steps": [{
                "action": "logcat_wait",
                "pattern": "READY",
                "poll_interval_ms": 100,
                "timeout_ms": 350,
            }],
        })
        t_timeout = _make_fixture([
            {
                "match_prefix": ["shell", "logcat", "-d", "-v", "time"],
                "responses": [{"returncode": 0, "stdout": "still booting", "stderr": "", "latency_ms": 50}],
            }
        ])
        r_timeout = run_scenario(timeout_scenario, t_timeout)
        self.assertEqual(r_timeout["status"], "failed")
        self.assertEqual(r_timeout["steps"][0]["details"]["failure_reason"], "logcat_wait_timeout")

        slow_scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "recovery-too-slow",
            "package_name": "com.example.app",
            "recovery_budget_ms": 100,
            "steps": [
                {"action": "process_kill"},
                {
                    "action": "logcat_wait",
                    "pattern": "READY",
                    "max_recovery_ms": 500,
                    "timeout_ms": 5000,
                },
            ],
        })
        t_slow = _make_fixture([
            {
                "match_prefix": ["shell", "am", "force-stop"],
                "responses": [{"returncode": 0, "stdout": "", "stderr": "", "latency_ms": 80}],
            },
            {
                "match_prefix": ["shell", "logcat", "-d", "-v", "time"],
                "responses": [{"returncode": 0, "stdout": "READY", "stderr": "", "latency_ms": 60}],
            },
        ])
        r_slow = run_scenario(slow_scenario, t_slow)
        self.assertEqual(r_slow["status"], "failed")
        self.assertEqual(r_slow["summary"]["failure_reason"], "recovery_budget_exceeded")

    def test_logcat_anomaly_detection_distinguishes_target_vs_unrelated_packages(self):
        text = "\n".join([
            "E AndroidRuntime: FATAL EXCEPTION: main",
            "E AndroidRuntime: Process: com.unrelated.other, PID: 111",
            "E AndroidRuntime: FATAL EXCEPTION: pool-1",
            "E AndroidRuntime: Process: com.example.target, PID: 222",
            "E ActivityManager: ANR in com.example.target (com.example.target/.MainActivity)",
            "W lowmemorykiller: Killing 'com.example.target' (222), adj 200",
        ])
        anomalies = detect_logcat_anomalies(text, "com.example.target")
        self.assertEqual(anomalies["crash_count"], 1)
        self.assertEqual(anomalies["anr_count"], 1)
        self.assertEqual(anomalies["lmk_count"], 1)
        self.assertEqual(anomalies["total_anomalies"], 3)

    def test_logcat_wait_fails_on_anr_even_if_pattern_absent(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "anr-fail",
            "package_name": "com.example.target",
            "steps": [{"action": "logcat_wait", "pattern": "RECOVERED"}],
        })
        transport = _make_fixture([
            {
                "match_prefix": ["shell", "logcat", "-d", "-v", "time"],
                "responses": [{
                    "returncode": 0,
                    "stdout": "E ActivityManager: ANR in com.example.target",
                    "stderr": "",
                }],
            }
        ])
        report = run_scenario(scenario, transport)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["steps"][0]["details"]["failure_reason"], "anr_detected")
        self.assertEqual(report["summary"]["anomaly_counts"]["anrs"], 1)

    def test_parse_airgap_state_handles_disabled_and_unknown(self):
        isolated = parse_airgap_state("1\n", "Active default network: none\n")
        self.assertTrue(isolated["airgap_isolated"])
        leaked = parse_airgap_state("1\n", "NetworkAgentInfo{type: CELLULAR state: CONNECTED/CONNECTED}")
        self.assertFalse(leaked["airgap_isolated"])
        unknown = parse_airgap_state("null\n", "Active default network: none\n")
        self.assertIsNone(unknown["airplane_mode_on"])
        self.assertFalse(unknown["airgap_isolated"])

    def test_downgrade_rejected_but_version_changed_fails_and_regex_logcat_latency_fails(self):
        downgrade_ver_mismatch = validate_scenario({
            "schema_version": 1,
            "scenario_id": "downgrade-ver-mismatch",
            "package_name": "com.example.app",
            "steps": [{
                "action": "apk_downgrade_expect_reject",
                "apk_path": "old.apk",
                "expected_version_code": 2,
            }],
        })
        t_ver = _make_fixture([
            {
                "match_args": ["install", "-r", "old.apk"],
                "responses": [{"returncode": 1, "stdout": "", "stderr": "Failure [INSTALL_FAILED_VERSION_DOWNGRADE]"}],
            },
            {
                "match_args": ["shell", "dumpsys", "package", "com.example.app"],
                "responses": [{"returncode": 0, "stdout": "    versionCode=1 minSdk=23", "stderr": ""}],
            },
        ])
        r_ver = run_scenario(downgrade_ver_mismatch, t_ver)
        self.assertEqual(r_ver["status"], "failed")
        self.assertEqual(r_ver["steps"][0]["details"]["failure_reason"], "version_code_mismatch")

        regex_slow = validate_scenario({
            "schema_version": 1,
            "scenario_id": "regex-max-recovery",
            "package_name": "com.example.app",
            "steps": [{
                "action": "logcat_wait",
                "pattern": r"Synced\s+seq=\d+",
                "match_mode": "regex",
                "max_recovery_ms": 100,
                "timeout_ms": 2000,
            }],
        })
        t_regex = _make_fixture([
            {
                "match_prefix": ["shell", "logcat", "-d", "-v", "time"],
                "responses": [{"returncode": 0, "stdout": "I/App: Synced seq=42", "stderr": "", "latency_ms": 150}],
            }
        ])
        r_regex = run_scenario(regex_slow, t_regex)
        self.assertEqual(r_regex["status"], "failed")
        self.assertEqual(r_regex["steps"][0]["details"]["failure_reason"], "recovery_latency_exceeded")

    def test_assert_airgap_disabled_requires_network_when_configured(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "airgap-disabled-network-check",
            "package_name": "com.example.app",
            "steps": [{"action": "assert_airgap", "expected": "disabled", "require_validated_network": True}],
        })
        transport = _make_fixture([
            {"match_args": ["shell", "settings", "get", "global", "airplane_mode_on"], "responses": [{"returncode": 0, "stdout": "0", "stderr": ""}]},
            {"match_args": ["shell", "dumpsys", "connectivity"], "responses": [{"returncode": 0, "stdout": "Active default network: none", "stderr": ""}]},
        ])
        report = run_scenario(scenario, transport)
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["steps"][0]["details"]["failure_reason"], "network_not_restored")


class SubprocessTransportSafetyTests(unittest.TestCase):
    def test_rejects_unsafe_serials(self):
        for bad in ("-s", "--help", "has space", "bad\0serial", ""):
            with self.subTest(bad=bad):
                with self.assertRaises(DroidChaosError) as ctx:
                    SubprocessAdbTransport(bad)
                self.assertEqual(ctx.exception.code, "E_ARGUMENT")

    def test_uses_shell_false_and_explicit_timeout(self):
        transport = SubprocessAdbTransport("emulator-5554", adb_bin="adb")
        completed = subprocess.CompletedProcess(
            args=("adb", "-s", "emulator-5554", "get-state"),
            returncode=0,
            stdout="device\n",
            stderr="",
        )
        with patch("droid_chaos.transport.subprocess.run", return_value=completed) as mock_run:
            res = transport.check_device()
        self.assertEqual(res.stdout, "device")
        mock_run.assert_called_once()
        argv, kwargs = mock_run.call_args[0][0], mock_run.call_args[1]
        self.assertEqual(argv, ("adb", "-s", "emulator-5554", "get-state"))
        self.assertIs(kwargs["shell"], False)
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)
        self.assertEqual(kwargs["timeout"], 10.0)

    def test_missing_adb_binary_raises_e_adb_missing(self):
        transport = SubprocessAdbTransport("emulator-5554", adb_bin="adb")
        with patch("droid_chaos.transport.subprocess.run", side_effect=FileNotFoundError("no adb")):
            with self.assertRaises(DroidChaosError) as ctx:
                transport.check_device()
        self.assertEqual(ctx.exception.code, "E_ADB_MISSING")

    def test_real_adb_checks_apk_file_exists_before_executing(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "missing-apk-preflight",
            "package_name": "com.example.app",
            "steps": [{"action": "apk_upgrade", "apk_path": "does-not-exist-anywhere.apk"}],
        })
        transport = SubprocessAdbTransport("emulator-5554", adb_bin="adb")
        completed = subprocess.CompletedProcess(
            args=("adb", "-s", "emulator-5554", "get-state"),
            returncode=0,
            stdout="device\n",
            stderr="",
        )
        with patch("droid_chaos.transport.subprocess.run", return_value=completed):
            with self.assertRaises(DroidChaosError) as ctx:
                run_scenario(scenario, transport)
        self.assertEqual(ctx.exception.code, "E_IO")

    def test_mock_unavailable_device_raises_e_adb_unavailable(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "offline-dev",
            "package_name": "com.example.app",
            "steps": [{"action": "assert_airgap"}],
        })
        transport = _make_fixture([], device_state="offline")
        with self.assertRaises(DroidChaosError) as ctx:
            run_scenario(scenario, transport)
        self.assertEqual(ctx.exception.code, "E_ADB_UNAVAILABLE")

    def test_timeout_expired_marks_timed_out(self):
        transport = SubprocessAdbTransport("emulator-5554", adb_bin="adb")
        with patch(
            "droid_chaos.transport.subprocess.run",
            side_effect=subprocess.TimeoutExpired(cmd="adb", timeout=1.0, output="partial", stderr="err"),
        ):
            res = transport.run(("shell", "sleep", "5"), timeout_ms=1000)
        self.assertTrue(res.timed_out)
        self.assertEqual(res.returncode, -1)
        self.assertEqual(res.stdout, "partial")
