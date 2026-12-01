"""Static APK boundary checks using synthetic manifests only; no ADB calls."""

import json
from pathlib import Path
import struct
import tempfile
import unittest

from droid_chaos.apk_manifest import ANDROID_NS, inspect_apk_manifest
from test_scaffold import _build_axml, _run_cli, _sample_manifest_tree, _write_apk


def _activity(name, categories=("LAUNCHER",), *, enabled=True, exported=True):
    return ("activity", [(ANDROID_NS, "name", 0x03, name),
                         (ANDROID_NS, "enabled", 0x12, enabled),
                         (ANDROID_NS, "exported", 0x12, exported)],
            [("intent-filter", [], [
                ("action", [(ANDROID_NS, "name", 0x03, "android.intent.action.MAIN")], []),
                *[("category", [(ANDROID_NS, "name", 0x03, "android.intent.category." + cat)], [])
                  for cat in categories]])])


def _manifest(activities):
    return _build_axml(("manifest", [(None, "package", 0x03, "com.example.boundary")],
                        [("application", [], activities)]))


class ApkBoundaryTests(unittest.TestCase):
    def assert_scaffold_rejected(self, manifest, message):
        with tempfile.TemporaryDirectory() as tmp:
            apk = _write_apk(Path(tmp) / "app.apk", manifest)
            out = Path(tmp) / "scenario.json"
            result = _run_cli("scaffold", str(apk), "--out", str(out))
            self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
            self.assertFalse(out.exists())
            self.assertEqual(result.stdout, "")
            error = json.loads(result.stderr)["error"]
            self.assertEqual(error["code"], "E_SCHEMA")
            self.assertIn(message, error["message"])
            if "launcher" in message:
                self.assertIn("manually author a Scenario v1", error["message"])
                self.assertIn("validate", error["message"])

    def test_no_launcher_does_not_guess_exported_or_main_only_activity(self):
        for activities in ([], [("activity", [(ANDROID_NS, "name", 0x03, ".DeepLink"),
                                                (ANDROID_NS, "exported", 0x12, True)], [])],
                           [_activity(".MainOnly", ())], [_activity(".Default", ("DEFAULT",))]):
            with self.subTest(activities=activities):
                self.assert_scaffold_rejected(_manifest(activities), "No launcher activity")

    def test_multiple_launchers_require_manual_target_selection(self):
        for categories in (("LAUNCHER",), ("LEANBACK_LAUNCHER",)):
            for names in ((".First", ".Second"), (".Second", ".First")):
                with self.subTest(categories=categories, names=names):
                    self.assert_scaffold_rejected(
                        _manifest([_activity(name, categories) for name in names]),
                        "Multiple launcher activities")

    def test_disabled_private_and_split_filters_are_not_candidates(self):
        split = ("activity", [(ANDROID_NS, "name", 0x03, ".Split"),
                              (ANDROID_NS, "exported", 0x12, True)],
                 [("intent-filter", [], [("action", [(ANDROID_NS, "name", 0x03,
                     "android.intent.action.MAIN")], [])]),
                  ("intent-filter", [], [("category", [(ANDROID_NS, "name", 0x03,
                     "android.intent.category.LAUNCHER")], [])])])
        with tempfile.TemporaryDirectory() as tmp:
            apk = _write_apk(Path(tmp) / "app.apk", _manifest([
                _activity(".Disabled", enabled=False), _activity(".Private", exported=False),
                split, _activity(".Chosen")]))
            info = inspect_apk_manifest(apk, require_launcher=True)
            self.assertEqual(info.launcher_activity, "com.example.boundary.Chosen")

    def test_inspection_exposes_no_target_instead_of_guessing(self):
        for activities, resolution in (([], None),
                                       ([_activity(".First"), _activity(".Second")], "ambiguous")):
            with self.subTest(resolution=resolution), tempfile.TemporaryDirectory() as tmp:
                apk = _write_apk(Path(tmp) / "app.apk", _manifest(activities))
                info = inspect_apk_manifest(apk)
                self.assertIsNone(info.launcher_activity)
                self.assertEqual(info.launcher_resolution, resolution)
                self.assertEqual(len(info.activities), len(activities))

    def test_single_tv_launcher_and_phone_priority_are_preserved(self):
        for activities, name, resolution in (
            ([_activity(".Tv", ("LEANBACK_LAUNCHER",))], "Tv", "main_fallback"),
            ([_activity(".Tv", ("LEANBACK_LAUNCHER",)), _activity(".Phone")], "Phone", "main_launcher"),
        ):
            with self.subTest(name=name), tempfile.TemporaryDirectory() as tmp:
                apk = _write_apk(Path(tmp) / "app.apk", _manifest(activities))
                info = inspect_apk_manifest(apk, require_launcher=True)
                self.assertEqual(info.launcher_activity, "com.example.boundary." + name)
                self.assertEqual(info.launcher_resolution, resolution)

    def test_disabled_alias_does_not_create_ambiguity(self):
        alias = _activity(".Alias", enabled=False)
        alias = ("activity-alias", alias[1] + [(ANDROID_NS, "targetActivity", 0x03, ".Chosen")], alias[2])
        with tempfile.TemporaryDirectory() as tmp:
            apk = _write_apk(Path(tmp) / "app.apk", _manifest([alias, _activity(".Chosen")]))
            self.assertEqual(inspect_apk_manifest(apk, require_launcher=True).launcher_activity,
                             "com.example.boundary.Chosen")

    def test_text_xml_multiple_launchers_also_refuse_selection(self):
        manifest = ('<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
                    'package="com.example.boundary"><application>')
        for name in (".First", ".Second"):
            manifest += (f'<activity android:name="{name}" android:exported="true"><intent-filter>'
                         '<action android:name="android.intent.action.MAIN"/>'
                         '<category android:name="android.intent.category.LAUNCHER"/>'
                         '</intent-filter></activity>')
        self.assert_scaffold_rejected((manifest + '</application></manifest>').encode(),
                                      "Multiple launcher activities")

    def test_invalid_axml_attribute_name_cannot_erase_exported_false(self):
        data = bytearray(_manifest([_activity(".Private", exported=False)]))
        cursor = 8 + struct.unpack_from("<I", data, 12)[0]
        while cursor < len(data):
            kind, _, size = struct.unpack_from("<HHI", data, cursor)
            if kind == 0x0102 and struct.unpack_from("<H", data, cursor + 28)[0] == 3:
                # Corrupt the third attribute's name index (android:exported).
                struct.pack_into("<I", data, cursor + 36 + 2 * 20 + 4, 0xFFFFFFFE)
                break
            cursor += size
        else:
            self.fail("fixture activity not found")
        self.assert_scaffold_rejected(bytes(data), "Invalid AXML attribute name")

    def test_truncated_binary_manifest_and_damaged_archive_fail_explicitly(self):
        self.assert_scaffold_rejected(_build_axml(_sample_manifest_tree())[:-1], "AXML")
        with tempfile.TemporaryDirectory() as tmp:
            apk = Path(tmp) / "damaged.apk"
            apk.write_bytes(b"PK\x03\x04truncated")
            out = Path(tmp) / "scenario.json"
            result = _run_cli("scaffold", str(apk), "--out", str(out))
            self.assertEqual(result.returncode, 2)
            self.assertEqual(json.loads(result.stderr)["error"]["code"], "E_IO")
            self.assertFalse(out.exists())
