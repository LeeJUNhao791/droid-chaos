"""Tests for strict JSON v1 scenario loading and validation."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from droid_chaos.errors import DroidChaosError
from droid_chaos.scenario import MAX_STEPS, load_scenario_bytes, load_scenario_file

ROOT = Path(__file__).resolve().parents[1]


def _minimal_scenario(**overrides) -> dict:
    base = {
        "schema_version": 1,
        "scenario_id": "minimal-check",
        "package_name": "com.example.demo",
        "steps": [{"action": "assert_airgap"}],
    }
    base.update(overrides)
    return base


class ScenarioValidationTests(unittest.TestCase):
    def test_example_scenario_loads_and_hashes_cleanly(self):
        scenario, info = load_scenario_file(ROOT / "examples" / "upgrade-and-airgap.json")
        self.assertEqual(scenario["schema_version"], 1)
        self.assertEqual(scenario["scenario_id"], "synthetic-upgrade-and-airgap-v1")
        self.assertEqual(len(scenario["steps"]), 11)
        self.assertEqual(len(info["sha256"]), 64)

    def test_auto_assigns_unique_step_ids_and_defaults(self):
        raw = json.dumps(_minimal_scenario()).encode("utf-8")
        scenario = load_scenario_bytes(raw)
        self.assertEqual(scenario["steps"][0]["step_id"], "step-01")
        self.assertEqual(scenario["steps"][0]["expected"], "enabled")
        self.assertEqual(scenario["steps"][0]["timeout_ms"], 15_000)

    def test_rejects_unknown_top_level_and_step_fields(self):
        for bad in (
            _minimal_scenario(extra_field=True),
            _minimal_scenario(steps=[{"action": "assert_airgap", "extra": 1}]),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(DroidChaosError) as ctx:
                    load_scenario_bytes(json.dumps(bad).encode("utf-8"))
                self.assertEqual(ctx.exception.code, "E_SCHEMA")

    def test_rejects_non_integer_one_or_bool_schema_version(self):
        for version in (1.0, True, "1", 2, 0):
            with self.subTest(version=version):
                payload = _minimal_scenario(schema_version=version)
                with self.assertRaises(DroidChaosError) as ctx:
                    load_scenario_bytes(json.dumps(payload).encode("utf-8"))
                self.assertEqual(ctx.exception.code, "E_SCHEMA")

    def test_rejects_invalid_package_names_and_activities(self):
        for bad_pkg in ("singleword", "123.bad", "com.example;rm -rf /", "com..app", "com.app "):
            with self.subTest(pkg=bad_pkg):
                with self.assertRaises(DroidChaosError) as ctx:
                    load_scenario_bytes(json.dumps(_minimal_scenario(package_name=bad_pkg)).encode("utf-8"))
                self.assertEqual(ctx.exception.code, "E_SCHEMA")

        for bad_act in ("com.other/.Main", "com.example.demo/", ".Main;id", ""):
            with self.subTest(act=bad_act):
                payload = _minimal_scenario(steps=[{"action": "launch_activity", "activity": bad_act}])
                with self.assertRaises(DroidChaosError) as ctx:
                    load_scenario_bytes(json.dumps(payload).encode("utf-8"))
                self.assertEqual(ctx.exception.code, "E_SCHEMA")

    def test_launch_activity_requires_activity_somewhere(self):
        payload = _minimal_scenario(steps=[{"action": "launch_activity"}])
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(json.dumps(payload).encode("utf-8"))
        self.assertEqual(ctx.exception.code, "E_SCHEMA")

        ok_payload = _minimal_scenario(activity=".MainActivity", steps=[{"action": "launch_activity"}])
        parsed = load_scenario_bytes(json.dumps(ok_payload).encode("utf-8"))
        self.assertEqual(parsed["steps"][0]["activity"], ".MainActivity")

    def test_rejects_duplicate_step_ids_and_unsupported_actions_or_enums(self):
        dup = _minimal_scenario(steps=[
            {"step_id": "s1", "action": "airgap_enable"},
            {"step_id": "s1", "action": "airgap_disable"},
        ])
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(json.dumps(dup).encode("utf-8"))
        self.assertEqual(ctx.exception.code, "E_SCHEMA")

        for bad_step in (
            {"action": "reboot_device"},
            {"action": "trim_memory", "level": "MAX_POWER"},
            {"action": "process_kill", "method": "sigkill_9"},
            {"action": "assert_airgap", "expected": "maybe"},
            {"action": "logcat_wait", "pattern": "[unclosed", "match_mode": "regex"},
            {"action": "apk_upgrade", "apk_path": "-evil.apk"},
            {"action": "airgap_enable", "timeout_ms": 50},
            {"action": "airgap_enable", "timeout_ms": True},
        ):
            with self.subTest(bad_step=bad_step):
                with self.assertRaises(DroidChaosError) as err:
                    load_scenario_bytes(json.dumps(_minimal_scenario(steps=[bad_step])).encode("utf-8"))
                self.assertEqual(err.exception.code, "E_SCHEMA")

    def test_enforces_step_count_byte_depth_bom_and_duplicate_key_limits(self):
        empty = _minimal_scenario(steps=[])
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(json.dumps(empty).encode("utf-8"))
        self.assertEqual(ctx.exception.code, "E_SCHEMA")

        too_many = _minimal_scenario(steps=[{"action": "assert_airgap"} for _ in range(MAX_STEPS + 1)])
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(json.dumps(too_many).encode("utf-8"))
        self.assertEqual(ctx.exception.code, "E_LIMIT")

        bom = b"\xef\xbb\xbf" + json.dumps(_minimal_scenario()).encode("utf-8")
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(bom)
        self.assertEqual(ctx.exception.code, "E_JSON")

        dup_keys = b'{"schema_version":1,"schema_version":1,"scenario_id":"a","package_name":"com.a.b","steps":[{"action":"assert_airgap"}]}'
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(dup_keys)
        self.assertEqual(ctx.exception.code, "E_JSON")

        nan_const = b'{"schema_version":1,"scenario_id":"a","package_name":"com.a.b","recovery_budget_ms":NaN,"steps":[{"action":"assert_airgap"}]}'
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(nan_const)
        self.assertEqual(ctx.exception.code, "E_JSON")

        deep = b"[" * 33 + b"]" * 33
        with self.assertRaises(DroidChaosError) as ctx:
            load_scenario_bytes(deep)
        self.assertEqual(ctx.exception.code, "E_LIMIT")

        with tempfile.TemporaryDirectory() as tmp:
            oversized = Path(tmp) / "huge.json"
            oversized.write_bytes(b" " * (1024 * 1024 + 5))
            with self.assertRaises(DroidChaosError) as ctx:
                load_scenario_file(oversized)
            self.assertEqual(ctx.exception.code, "E_LIMIT")
