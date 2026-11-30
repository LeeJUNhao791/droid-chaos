"""End-to-end CLI tests for `python -m droid_chaos`."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def _run_cli(*args: str, cwd: Path = ROOT) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "droid_chaos", *args],
        cwd=cwd,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )


class CliTests(unittest.TestCase):
    def test_validate_success_and_schema_failure_exit_codes(self):
        scenario_path = ROOT / "examples" / "upgrade-and-airgap.json"
        before_sha = hashlib.sha256(scenario_path.read_bytes()).hexdigest()

        ok = _run_cli("validate", str(scenario_path))
        self.assertEqual(ok.returncode, 0, ok.stderr)
        self.assertFalse(ok.stderr)
        payload = json.loads(ok.stdout)
        self.assertTrue(payload["valid"])
        self.assertEqual(payload["sha256"], before_sha)
        self.assertEqual(payload["step_count"], 11)

        with tempfile.TemporaryDirectory() as tmp:
            bad_file = Path(tmp) / "bad.json"
            bad_file.write_text('{"schema_version": 1, "scenario_id": "x"}', encoding="utf-8")
            bad = _run_cli("validate", str(bad_file))
            self.assertEqual(bad.returncode, 2)
            self.assertFalse(bad.stdout)
            err = json.loads(bad.stderr)
            self.assertEqual(err["error"]["code"], "E_SCHEMA")

    def test_run_mock_pass_and_fail_and_refuse_overwrite(self):
        scenario = ROOT / "examples" / "upgrade-and-airgap.json"
        pass_fix = ROOT / "examples" / "mock-device-pass.json"
        fail_fix = ROOT / "examples" / "mock-device-fail.json"

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            out_pass = base / "pass-out"
            res_pass = _run_cli(
                "run", str(scenario), "--mock-fixture", str(pass_fix), "--out", str(out_pass)
            )
            self.assertEqual(res_pass.returncode, 0, res_pass.stderr)
            self.assertFalse(res_pass.stderr)
            summary_pass = json.loads(res_pass.stdout)
            self.assertEqual(summary_pass["status"], "passed")
            self.assertEqual(summary_pass["execution_mode"], "mock_simulation")
            self.assertFalse(summary_pass["is_real_device_evidence"])

            original_json = (out_pass / "report.json").read_bytes()
            original_html = (out_pass / "report.html").read_bytes()
            self.assertIn(b"MOCK SIMULATION", original_html)

            # Collision refuses overwrite with exit 2 and preserves bytes.
            res_dup = _run_cli(
                "run", str(scenario), "--mock-fixture", str(pass_fix), "--out", str(out_pass)
            )
            self.assertEqual(res_dup.returncode, 2)
            self.assertFalse(res_dup.stdout)
            self.assertEqual(json.loads(res_dup.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
            self.assertEqual((out_pass / "report.json").read_bytes(), original_json)
            self.assertEqual((out_pass / "report.html").read_bytes(), original_html)

            out_fail = base / "fail-out"
            res_fail = _run_cli(
                "run", str(scenario), "--mock-fixture", str(fail_fix), "--out", str(out_fail)
            )
            self.assertEqual(res_fail.returncode, 1, res_fail.stderr)
            summary_fail = json.loads(res_fail.stdout)
            self.assertEqual(summary_fail["status"], "failed")
            self.assertTrue((out_fail / "report.json").is_file())
            self.assertTrue((out_fail / "report.html").is_file())

    def test_missing_adb_binary_returns_exit_2_without_creating_out_dir(self):
        scenario = ROOT / "examples" / "upgrade-and-airgap.json"
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "should-not-exist"
            res = _run_cli(
                "run",
                str(scenario),
                "--serial",
                "emulator-5554",
                "--adb",
                "nonexistent-adb-binary-droid-chaos-test",
                "--out",
                str(out_dir),
            )
            self.assertEqual(res.returncode, 2)
            self.assertFalse(res.stdout)
            self.assertEqual(json.loads(res.stderr)["error"]["code"], "E_ADB_MISSING")
            self.assertFalse(out_dir.exists())

    def test_argument_validation_rejects_conflicting_flags(self):
        scenario = ROOT / "examples" / "upgrade-and-airgap.json"
        fixture = ROOT / "examples" / "mock-device-pass.json"
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp) / "unused"
            both = _run_cli(
                "run", str(scenario), "--serial", "emu-1", "--mock-fixture", str(fixture), "--out", str(out_dir)
            )
            self.assertEqual(both.returncode, 2)
            self.assertEqual(json.loads(both.stderr)["error"]["code"], "E_ARGUMENT")

            adb_with_mock = _run_cli(
                "run", str(scenario), "--mock-fixture", str(fixture), "--adb", "adb", "--out", str(out_dir)
            )
            self.assertEqual(adb_with_mock.returncode, 2)
            self.assertEqual(json.loads(adb_with_mock.stderr)["error"]["code"], "E_ARGUMENT")
