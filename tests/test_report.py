"""Tests for deterministic JSON/HTML reporting, banner honesty, XSS escaping, and no-overwrite."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from droid_chaos.errors import DroidChaosError
from droid_chaos.report import render_html, render_json, write_reports
from droid_chaos.runner import run_scenario
from droid_chaos.scenario import validate_scenario
from droid_chaos.transport import MockAdbTransport

ROOT = Path(__file__).resolve().parents[1]


class ReportTests(unittest.TestCase):
    def test_html_banner_honesty_for_mock_vs_real_runs(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "banner-check",
            "package_name": "com.example.app",
            "steps": [{"action": "assert_airgap"}],
        })
        transport = MockAdbTransport({
            "schema_version": 1,
            "fixture_kind": "synthetic_mock_device",
            "serial": "mock-01",
            "command_rules": [
                {"match_args": ["shell", "settings", "get", "global", "airplane_mode_on"], "responses": [{"returncode": 0, "stdout": "1", "stderr": ""}]},
                {"match_args": ["shell", "dumpsys", "connectivity"], "responses": [{"returncode": 0, "stdout": "Active default network: none", "stderr": ""}]},
            ],
        })
        mock_report = run_scenario(scenario, transport)
        mock_html = render_html(mock_report)
        self.assertIn("MOCK SIMULATION — NOT REAL DEVICE PROOF", mock_html)
        self.assertIn("Content-Security-Policy", mock_html)
        self.assertNotIn("<script", mock_html.lower())
        self.assertNotIn("http://", mock_html)
        self.assertNotIn("https://", mock_html)

        real_like_report = {**mock_report, "execution_mode": "real_adb", "timing_source": "wall_clock", "is_real_device_evidence": True}
        real_html = render_html(real_like_report)
        self.assertIn("REAL ADB RUN", real_html)
        self.assertNotIn("MOCK SIMULATION — NOT REAL DEVICE PROOF", real_html)

    def test_html_escapes_xss_payloads_in_logcat_and_metadata(self):
        xss = '<script>alert("xss")</script><img src=x onerror=alert(1)>'
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "xss-safe-id",
            "package_name": "com.example.app",
            "steps": [{"action": "logcat_wait", "pattern": xss}],
        })
        transport = MockAdbTransport({
            "schema_version": 1,
            "fixture_kind": "synthetic_mock_device",
            "serial": "mock-xss",
            "command_rules": [
                {
                    "match_prefix": ["shell", "logcat", "-d", "-v", "time"],
                    "responses": [{"returncode": 0, "stdout": f"I/Tag: {xss}", "stderr": ""}],
                }
            ],
        })
        report = run_scenario(scenario, transport)
        html_out = render_html(report)
        self.assertNotIn("<script>", html_out)
        self.assertNotIn("<img ", html_out)
        self.assertIn("&lt;script&gt;alert(&quot;xss&quot;)&lt;/script&gt;", html_out)

    def test_write_reports_refuses_existing_directory_file_and_missing_parent(self):
        scenario = validate_scenario({
            "schema_version": 1,
            "scenario_id": "write-check",
            "package_name": "com.example.app",
            "steps": [{"action": "airgap_enable"}],
        })
        report = run_scenario(scenario, MockAdbTransport({
            "schema_version": 1,
            "fixture_kind": "synthetic_mock_device",
            "serial": "mock-w",
            "command_rules": [],
        }))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            out = root / "new-run"
            written = write_reports(out, report)
            self.assertTrue(Path(written["report_json"]).is_file())
            self.assertTrue(Path(written["report_html"]).is_file())
            self.assertEqual(Path(written["report_json"]).read_text(encoding="utf-8"), render_json(report))

            # Refuses existing non-empty dir
            with self.assertRaises(DroidChaosError) as ctx:
                write_reports(out, report)
            self.assertEqual(ctx.exception.code, "E_OUTPUT_EXISTS")

            # Refuses existing empty dir
            empty_dir = root / "empty-dir"
            empty_dir.mkdir()
            with self.assertRaises(DroidChaosError) as ctx:
                write_reports(empty_dir, report)
            self.assertEqual(ctx.exception.code, "E_OUTPUT_EXISTS")

            # Refuses existing regular file
            reg_file = root / "existing-file"
            reg_file.write_text("keep", encoding="utf-8")
            with self.assertRaises(DroidChaosError) as ctx:
                write_reports(reg_file, report)
            self.assertEqual(ctx.exception.code, "E_OUTPUT_EXISTS")

            # Refuses missing parent
            with self.assertRaises(DroidChaosError) as ctx:
                write_reports(root / "missing-parent" / "child", report)
            self.assertEqual(ctx.exception.code, "E_IO")
