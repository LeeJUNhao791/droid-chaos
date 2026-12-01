"""Synthetic acceptance checks; no ADB executable or device is used."""

import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from droid_chaos.apk_manifest import inspect_apk_manifest, parse_manifest_bytes
from droid_chaos.errors import DroidChaosError
from droid_chaos.runner import run_scenario
from droid_chaos.scaffold import build_scaffold_scenario
from droid_chaos.scenario import validate_scenario
from droid_chaos.transport import MockAdbTransport
from test_scaffold import _build_axml, _sample_manifest_tree, _write_apk


class StatefulMock(MockAdbTransport):
    def __init__(self, *, fresh=True, fail_trim=False, fail_restore=False, initial="0"):
        super().__init__({"schema_version": 1, "fixture_kind": "synthetic_mock_device",
                         "serial": "mock-acceptance", "device_state": "device", "command_rules": []})
        self.airplane = initial
        self.logs = "Displayed com.example.chaosdemo/ OLD_READY"
        self.fresh = fresh
        self.fail_trim = fail_trim
        self.fail_restore = fail_restore
        self.launches = 0

    def _select_response(self, args):
        output, code = "", 0
        if args == ("shell", "settings", "get", "global", "airplane_mode_on"):
            output = self.airplane
        elif args[:4] == ("shell", "cmd", "connectivity", "airplane-mode"):
            if args[-1] == "disable" and self.fail_restore:
                code = 1
            else:
                self.airplane = "1" if args[-1] == "enable" else "0"
        elif args[:3] == ("shell", "settings", "put") and self.fail_restore:
            code = 1
        elif args[:3] == ("shell", "dumpsys", "connectivity"):
            output = "Active default network: none"
        elif args == ("shell", "logcat", "-c"):
            self.logs = ""
        elif args[:2] == ("shell", "logcat"):
            output = self.logs
        elif args[:3] == ("shell", "am", "start"):
            self.launches += 1
            output = "Status: ok\nTotalTime: 10"
            if self.launches > 1 and self.fresh:
                self.logs += "\nDisplayed com.example.chaosdemo/ NEW_READY"
        elif args[:3] == ("shell", "am", "send-trim-memory") and self.fail_trim:
            code = 1
        return {"returncode": code, "stdout": output, "stderr": "", "latency_ms": 10, "timed_out": False}


class ScaffoldAcceptanceTests(unittest.TestCase):
    def scenario(self, marker=None):
        with tempfile.TemporaryDirectory() as tmp:
            apk = _write_apk(Path(tmp) / "app.apk", _build_axml(_sample_manifest_tree()))
            return build_scaffold_scenario(apk, recovery_marker=marker)[0]

    def test_generated_default_relaunches_and_restores_with_mock_banner(self):
        transport = StatefulMock()
        report = run_scenario(self.scenario(), transport)
        self.assertEqual(report["status"], "passed")
        self.assertEqual(transport.launches, 2)
        self.assertEqual(transport.airplane, "0")
        self.assertFalse(report["is_real_device_evidence"])
        self.assertEqual(report, run_scenario(self.scenario(), StatefulMock()))

    def test_old_marker_cannot_pass_after_force_stop(self):
        report = run_scenario(self.scenario("OLD_READY"), StatefulMock(fresh=False))
        self.assertEqual(report["status"], "failed")

    def test_each_requested_logcat_capture_failure_fails_generated_scenario(self):
        for failed_capture in (1, 2, 3, 4):
            for timed_out in (False, True):
                with self.subTest(capture=failed_capture, timed_out=timed_out):
                    transport = StatefulMock()
                    select = transport._select_response
                    captures = 0
                    def response(args):
                        nonlocal captures
                        result = select(args)
                        if args == ("shell", "logcat", "-d", "-t", "200"):
                            captures += 1
                            if captures == failed_capture:
                                result.update(returncode=1, timed_out=timed_out)
                        return result
                    with patch.object(transport, "_select_response", side_effect=response):
                        report = run_scenario(self.scenario("NEW_READY"), transport)
                    self.assertEqual(report["status"], "failed")
                    failed = next(step for step in report["steps"] if step["status"] == "failed")
                    self.assertEqual(failed["details"]["failure_reason"], "logcat_read_failed")
                    self.assertEqual(report["steps"][-1]["status"], "skipped")
                    self.assertEqual(transport.airplane, "0")

    def test_crash_injection_and_upgrade_still_require_requested_logcat(self):
        for step in ({"action": "process_kill", "method": "am_crash"},
                     {"action": "apk_upgrade", "apk_path": "synthetic.apk"}):
            with self.subTest(action=step["action"]):
                scenario = validate_scenario({"schema_version": 1, "scenario_id": "capture",
                    "package_name": "com.example.app", "steps": [step]})
                transport = StatefulMock()
                select = transport._select_response
                def response(args):
                    result = select(args)
                    if args[0] == "install":
                        result["stdout"] = "Success"
                    if args == ("shell", "logcat", "-d", "-t", "200"):
                        result["returncode"] = 1
                    return result
                with patch.object(transport, "_select_response", side_effect=response):
                    report = run_scenario(scenario, transport)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(report["steps"][0]["details"]["failure_reason"], "logcat_read_failed")

    def test_new_marker_is_distinct_recovery_assertion(self):
        report = run_scenario(self.scenario("NEW_READY"), StatefulMock())
        self.assertEqual(report["status"], "passed")
        self.assertTrue(report["steps"][-1]["details"]["matched"])

    def test_failure_restores_initial_airplane_mode(self):
        for initial in ("0", "1"):
            with self.subTest(initial=initial):
                transport = StatefulMock(fail_trim=True, initial=initial)
                report = run_scenario(self.scenario(), transport)
                self.assertEqual(report["status"], "failed")
                self.assertEqual(transport.airplane, initial)

    def test_cleanup_failure_cannot_report_pass(self):
        report = run_scenario(self.scenario(), StatefulMock(fail_restore=True))
        self.assertEqual(report["status"], "failed")
        self.assertEqual(report["cleanup"]["status"], "failed")

    def test_exception_still_restores(self):
        transport = StatefulMock()
        from droid_chaos import runner
        execute = runner._execute_step
        def fail(step, package, adb):
            if step["action"] == "trim_memory":
                raise DroidChaosError("E_TEST", "synthetic failure")
            return execute(step, package, adb)
        with patch.object(runner, "_execute_step", side_effect=fail):
            with self.assertRaises(DroidChaosError):
                run_scenario(self.scenario(), transport)
        self.assertEqual(transport.airplane, "0")

    def test_unknown_boolean_and_nonzero_version_major_fail_closed(self):
        for attr in ('enabled="@bool/enabled"', 'exported="@bool/exported"'):
            xml = f'<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.app"><application><activity android:name=".Main" android:{attr}/></application></manifest>'
            with self.subTest(attr=attr), self.assertRaises(DroidChaosError):
                parse_manifest_bytes(xml.encode())
        xml = b'<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.app" android:versionCodeMajor="1"/>'
        with self.assertRaises(DroidChaosError):
            parse_manifest_bytes(xml)

    def test_disabled_application_and_private_activity_are_not_launchers(self):
        for app, activity in [('android:enabled="false"', 'android:exported="true"'), ('', '')]:
            xml = f'<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.app"><application {app}><activity android:name=".Main" {activity}/></application></manifest>'
            with tempfile.TemporaryDirectory() as tmp:
                apk = _write_apk(Path(tmp) / "app.apk", xml.encode())
                with self.subTest(app=app), self.assertRaises(DroidChaosError):
                    inspect_apk_manifest(apk, require_launcher=True)

    def test_axml_rejects_second_root_and_trailing_data(self):
        data = _build_axml(_sample_manifest_tree())
        pool_size = struct.unpack_from("<I", data, 12)[0]
        nodes = data[8 + pool_size:]
        doubled = bytearray(data + nodes)
        struct.pack_into("<I", doubled, 4, len(doubled))
        for malformed in (bytes(doubled), data + b"trailing"):
            with self.subTest(length=len(malformed)), self.assertRaises(DroidChaosError):
                parse_manifest_bytes(malformed)

    def test_large_numeric_attribute_returns_structured_error(self):
        xml = '<manifest xmlns:android="http://schemas.android.com/apk/res/android" package="com.example.app" android:versionCode="' + '1' * 5000 + '"/>'
        with self.assertRaises(DroidChaosError):
            parse_manifest_bytes(xml.encode())

    def test_downgrade_checks_installed_candidate_before_install(self):
        scenario = validate_scenario({"schema_version": 1, "scenario_id": "precondition",
            "package_name": "com.example.app", "steps": [{"action": "apk_downgrade_expect_reject",
            "apk_path": "old.apk", "expected_version_code": 42}]})
        transport = StatefulMock()
        report = run_scenario(scenario, transport)
        self.assertEqual(report["status"], "failed")
        self.assertFalse(any(command.args[0] == "install" for command in transport.command_log))

    def test_axml_bad_attribute_stride_and_string_terminator_rejected(self):
        data = _build_axml(_sample_manifest_tree())
        pool_size = struct.unpack_from("<I", data, 12)[0]
        start = 8 + pool_size + 24  # namespace chunk precedes manifest start
        bad_stride = bytearray(data)
        struct.pack_into("<H", bad_stride, start + 24, 0)
        bad_string = bytearray(data)
        strings_start = struct.unpack_from("<I", data, 28)[0] + 8
        terminator = strings_start + 2 + len("manifest")
        bad_string[terminator] = 1
        for malformed in (bad_stride, bad_string):
            with self.assertRaises(DroidChaosError):
                parse_manifest_bytes(bytes(malformed))

    def test_apk_size_limit_checked_before_hashing(self):
        with tempfile.TemporaryDirectory() as tmp:
            apk = _write_apk(Path(tmp) / "app.apk", _build_axml(_sample_manifest_tree()))
            with patch("droid_chaos.apk_manifest.MAX_APK_BYTES", 1):
                with patch("droid_chaos.apk_manifest._sha256_file", side_effect=AssertionError("must not hash")):
                    with self.assertRaises(DroidChaosError) as error:
                        inspect_apk_manifest(apk)
                self.assertEqual(error.exception.code, "E_LIMIT")
