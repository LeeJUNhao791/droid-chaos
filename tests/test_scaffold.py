"""Tests for pure-Python APK manifest parsing and `python -m droid_chaos scaffold`."""

from __future__ import annotations

import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile

from droid_chaos.apk_manifest import ANDROID_NS, MAX_MANIFEST_BYTES, inspect_apk_manifest
from droid_chaos.errors import DroidChaosError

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


def _encode_utf8_len(val: int) -> bytes:
    if val < 0x80:
        return bytes([val])
    return bytes([0x80 | (val >> 8), val & 0xFF])


def _encode_utf16_len(val: int) -> bytes:
    if val < 0x8000:
        return struct.pack("<H", val)
    return struct.pack("<HH", 0x8000 | (val >> 16), val & 0xFFFF)


def _build_string_pool(strings: list[str], *, utf8: bool = True) -> bytes:
    offsets: list[int] = []
    blob = bytearray()
    for text in strings:
        offsets.append(len(blob))
        if utf8:
            encoded = text.encode("utf-8")
            blob.extend(_encode_utf8_len(len(text)))
            blob.extend(_encode_utf8_len(len(encoded)))
            blob.extend(encoded)
            blob.append(0)
        else:
            encoded = text.encode("utf-16-le")
            blob.extend(_encode_utf16_len(len(text)))
            blob.extend(encoded)
            blob.extend(b"\x00\x00")
    while len(blob) % 4 != 0:
        blob.append(0)

    header_size = 28
    strings_start = header_size + len(offsets) * 4
    chunk_size = strings_start + len(blob)
    flags = 0x0100 if utf8 else 0x0000
    header = struct.pack(
        "<HHIIIIII",
        0x0001,  # RES_STRING_POOL_TYPE
        header_size,
        chunk_size,
        len(strings),
        0,  # style_count
        flags,
        strings_start,
        0,  # styles_start
    )
    offset_table = struct.pack(f"<{len(offsets)}I", *offsets) if offsets else b""
    return header + offset_table + bytes(blob)


def _build_axml(
    tree: tuple[str, list[tuple[str | None, str, int, int | str | bool]], list],
    *,
    utf8: bool = True,
    resource_map: dict[int, int] | None = None,
    strip_name_indices: set[int] | None = None,
) -> bytes:
    """Build a valid compiled Android binary AXML byte stream from a nested element tree."""
    pool: list[str] = []
    pool_idx: dict[str, int] = {}

    def intern(value: str) -> int:
        if value not in pool_idx:
            pool_idx[value] = len(pool)
            pool.append(value)
        return pool_idx[value]

    # Pre-populate any resource-mapped strings first so indices align with resource_map.
    res_ids: list[int] = []
    if resource_map:
        max_idx = max(resource_map.keys())
        for idx in range(max_idx + 1):
            pool.append("")
            res_ids.append(resource_map.get(idx, 0))

    def collect_strings(node: tuple) -> None:
        tag, attrs, children = node
        intern(tag)
        for ns, name, val_type, val in attrs:
            if ns is not None:
                intern(ns)
            intern(name)
            if val_type == 0x03:
                intern(str(val))
        for child in children:
            collect_strings(child)

    collect_strings(tree)

    chunks = bytearray()
    if resource_map:
        res_header = struct.pack("<HHI", 0x0180, 8, 8 + len(res_ids) * 4)
        chunks.extend(res_header)
        if res_ids:
            chunks.extend(struct.pack(f"<{len(res_ids)}I", *res_ids))

    ns_idx = intern(ANDROID_NS)
    chunks.extend(struct.pack("<HHIIIII", 0x0100, 16, 24, 1, 0xFFFFFFFF, intern("android"), ns_idx))

    line_no = 1

    def emit_node(node: tuple) -> None:
        nonlocal line_no
        tag, attrs, children = node
        line_no += 1
        tag_idx = pool_idx[tag]
        attr_bytes = bytearray()
        for ns, name, val_type, val in attrs:
            attr_ns_idx = pool_idx[ns] if ns is not None else 0xFFFFFFFF
            # Allow tests to point directly to a resource_map slot index via strip_name_indices
            if isinstance(name, str) and name.startswith("@residx:"):
                attr_name_idx = int(name.split(":", 1)[1])
            else:
                attr_name_idx = pool_idx[name]
            if val_type == 0x03:
                raw_idx = pool_idx[str(val)]
                data_val = raw_idx
            elif val_type == 0x12:
                raw_idx = 0xFFFFFFFF
                data_val = -1 if val else 0
            else:
                raw_idx = 0xFFFFFFFF
                data_val = int(val)
            attr_bytes.extend(
                struct.pack("<IIIHBBi", attr_ns_idx, attr_name_idx, raw_idx, 8, 0, val_type, data_val)
            )

        start_size = 36 + len(attr_bytes)
        chunks.extend(
            struct.pack(
                "<HHIIIIIHHHHHH",
                0x0102,  # RES_XML_START_ELEMENT_TYPE
                16,
                start_size,
                line_no,
                0xFFFFFFFF,
                0xFFFFFFFF,
                tag_idx,
                20,  # attributeStart relative to header (16)
                20,  # attributeSize
                len(attrs),
                0,
                0,
                0,
            )
        )
        chunks.extend(attr_bytes)
        for child in children:
            emit_node(child)
        line_no += 1
        chunks.extend(struct.pack("<HHIIIII", 0x0103, 16, 24, line_no, 0xFFFFFFFF, 0xFFFFFFFF, tag_idx))

    emit_node(tree)
    chunks.extend(struct.pack("<HHIIIII", 0x0101, 16, 24, line_no + 1, 0xFFFFFFFF, intern("android"), ns_idx))

    if strip_name_indices:
        for idx in strip_name_indices:
            pool[idx] = ""

    pool_bytes = _build_string_pool(pool, utf8=utf8)
    total_size = 8 + len(pool_bytes) + len(chunks)
    return struct.pack("<HHI", 0x0003, 8, total_size) + pool_bytes + bytes(chunks)


def _sample_manifest_tree(
    *,
    package: str = "com.example.chaosdemo",
    version_code: int = 42,
    version_name: str = "4.2.0",
    use_res_map_for_version: bool = False,
) -> tuple:
    vc_attr_name = "@residx:0" if use_res_map_for_version else "versionCode"
    return (
        "manifest",
        [
            (None, "package", 0x03, package),
            (ANDROID_NS, vc_attr_name, 0x10, version_code),
            (ANDROID_NS, "versionName", 0x03, version_name),
        ],
        [
            (
                "uses-sdk",
                [
                    (ANDROID_NS, "minSdkVersion", 0x10, 24),
                    (ANDROID_NS, "targetSdkVersion", 0x10, 34),
                ],
                [],
            ),
            ("uses-permission", [(ANDROID_NS, "name", 0x03, "android.permission.INTERNET")], []),
            ("uses-permission-sdk-23", [(ANDROID_NS, "name", 0x03, "android.permission.POST_NOTIFICATIONS")], []),
            (
                "application",
                [(ANDROID_NS, "name", 0x03, ".ChaosApp")],
                [
                    (
                        "activity",
                        [
                            (ANDROID_NS, "name", 0x03, ".DeepLinkActivity"),
                            (ANDROID_NS, "exported", 0x12, True),
                        ],
                        [
                            (
                                "intent-filter",
                                [],
                                [
                                    ("action", [(ANDROID_NS, "name", 0x03, "android.intent.action.VIEW")], []),
                                    ("category", [(ANDROID_NS, "name", 0x03, "android.intent.category.DEFAULT")], []),
                                ],
                            )
                        ],
                    ),
                    (
                        "activity",
                        [
                            (ANDROID_NS, "name", 0x03, ".MainActivity"),
                            (ANDROID_NS, "exported", 0x12, True),
                        ],
                        [
                            (
                                "intent-filter",
                                [],
                                [
                                    ("action", [(ANDROID_NS, "name", 0x03, "android.intent.action.MAIN")], []),
                                    ("category", [(ANDROID_NS, "name", 0x03, "android.intent.category.LAUNCHER")], []),
                                ],
                            )
                        ],
                    ),
                    (
                        "activity",
                        [
                            (ANDROID_NS, "name", 0x03, ".InternalDebugActivity"),
                            (ANDROID_NS, "exported", 0x12, False),
                        ],
                        [],
                    ),
                    (
                        "service",
                        [
                            (ANDROID_NS, "name", 0x03, ".SyncService"),
                            (ANDROID_NS, "exported", 0x12, True),
                            (ANDROID_NS, "permission", 0x03, "com.example.chaosdemo.SYNC_PERM"),
                        ],
                        [],
                    ),
                    (
                        "receiver",
                        [(ANDROID_NS, "name", 0x03, ".BootReceiver")],
                        [
                            (
                                "intent-filter",
                                [],
                                [("action", [(ANDROID_NS, "name", 0x03, "android.intent.action.BOOT_COMPLETED")], [])],
                            )
                        ],
                    ),
                ],
            ),
        ],
    )


def _write_apk(path: Path, manifest_bytes: bytes, extra_entries: dict[str, bytes] | None = None) -> Path:
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("AndroidManifest.xml", manifest_bytes)
        if extra_entries:
            for name, payload in extra_entries.items():
                zf.writestr(name, payload)
    return path


class ApkManifestAndScaffoldTests(unittest.TestCase):
    def test_parses_binary_axml_utf8_and_utf16_with_resource_map_and_launcher_priority(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            for idx, utf8 in enumerate((True, False)):
                axml = _build_axml(
                    _sample_manifest_tree(use_res_map_for_version=True),
                    utf8=utf8,
                    resource_map={0: 0x0101021B},
                    strip_name_indices={0},
                )
                apk = _write_apk(base / f"app-{idx}.apk", axml, {"classes.dex": b"dex\n035\x00"})
                info = inspect_apk_manifest(apk, require_launcher=True)
                self.assertEqual(info.manifest_format, "axml")
                self.assertEqual(info.package, "com.example.chaosdemo")
                self.assertEqual(info.version_code, 42)
                self.assertEqual(info.version_name, "4.2.0")
                self.assertEqual(info.min_sdk, 24)
                self.assertEqual(info.target_sdk, 34)
                self.assertEqual(info.launcher_activity, "com.example.chaosdemo.MainActivity")
                self.assertEqual(info.launcher_resolution, "main_launcher")
                self.assertEqual(
                    info.exported_activities,
                    ("com.example.chaosdemo.DeepLinkActivity", "com.example.chaosdemo.MainActivity"),
                )
                self.assertEqual(info.exported_services, ("com.example.chaosdemo.SyncService",))
                self.assertEqual(info.exported_receivers, ("com.example.chaosdemo.BootReceiver",))
                self.assertEqual(
                    info.permissions,
                    ("android.permission.INTERNET", "android.permission.POST_NOTIFICATIONS"),
                )

    def test_scaffold_synthesizes_valid_deterministic_scenario_and_passes_validate(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            axml = _build_axml(_sample_manifest_tree(version_code=12, version_name="1.2"))
            apk = _write_apk(base / "candidate.apk", axml)
            out1 = base / "scenario-1.json"
            out2 = base / "scenario-2.json"

            res1 = _run_cli("scaffold", str(apk), "--out", str(out1))
            self.assertEqual(res1.returncode, 0, res1.stderr)
            self.assertFalse(res1.stderr)
            summary1 = json.loads(res1.stdout)
            self.assertTrue(summary1["scaffolded"])
            self.assertEqual(summary1["package_name"], "com.example.chaosdemo")
            self.assertEqual(summary1["version_code"], 12)
            self.assertEqual(summary1["launcher_activity"], "com.example.chaosdemo.MainActivity")
            self.assertEqual(
                summary1["actions"],
                [
                    "launch_activity",
                    "airgap_enable",
                    "assert_airgap",
                    "trim_memory",
                    "process_kill",
                    "launch_activity",
                    "logcat_wait",
                ],
            )

            scenario = json.loads(out1.read_text(encoding="utf-8"))
            self.assertEqual(scenario["schema_version"], 1)
            self.assertEqual(scenario["activity"], ".MainActivity")
            steps_by_action = {step["action"]: step for step in scenario["steps"]}
            self.assertEqual(steps_by_action["trim_memory"]["level"], "RUNNING_CRITICAL")
            self.assertEqual(steps_by_action["process_kill"]["method"], "am_force_stop")

            val1 = _run_cli("validate", str(out1))
            self.assertEqual(val1.returncode, 0, val1.stderr)
            val_payload = json.loads(val1.stdout)
            self.assertTrue(val_payload["valid"])
            self.assertEqual(val_payload["sha256"], summary1["sha256"])

            res2 = _run_cli("scaffold", str(apk), "--out", str(out2))
            self.assertEqual(res2.returncode, 0, res2.stderr)
            self.assertEqual(out1.read_bytes(), out2.read_bytes())

    def test_scaffold_with_downgrade_apk_and_custom_recovery_options(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cand_apk = _write_apk(
                base / "v20.apk",
                _build_axml(_sample_manifest_tree(version_code=20, version_name="2.0.0")),
            )
            old_apk = _write_apk(
                base / "v10.apk",
                _build_axml(_sample_manifest_tree(version_code=10, version_name="1.0.0")),
            )
            out_file = base / "upgrade-chaos.json"

            res = _run_cli(
                "scaffold",
                str(cand_apk),
                "--out",
                str(out_file),
                "--downgrade-apk",
                str(old_apk),
                "--recovery-marker",
                "SESSION_READY",
                "--max-recovery-ms",
                "2500",
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            summary = json.loads(res.stdout)
            self.assertEqual(summary["downgrade_version_code"], 10)
            self.assertEqual(
                summary["actions"],
                [
                    "apk_downgrade_expect_reject",
                    "launch_activity",
                    "airgap_enable",
                    "assert_airgap",
                    "trim_memory",
                    "process_kill",
                    "launch_activity",
                    "logcat_wait",
                ],
            )

            scenario = json.loads(out_file.read_text(encoding="utf-8"))
            downgrade_step = scenario["steps"][0]
            self.assertEqual(downgrade_step["action"], "apk_downgrade_expect_reject")
            self.assertEqual(downgrade_step["expected_error_code"], "INSTALL_FAILED_VERSION_DOWNGRADE")
            self.assertEqual(downgrade_step["expected_version_code"], 20)
            self.assertEqual(Path(downgrade_step["apk_path"]), old_apk.resolve())

            logcat_step = scenario["steps"][-1]
            self.assertEqual(logcat_step["pattern"], "SESSION_READY")
            self.assertEqual(logcat_step["max_recovery_ms"], 2500)

            val = _run_cli("validate", str(out_file))
            self.assertEqual(val.returncode, 0, val.stderr)

    def test_scaffold_refuses_overwrite_and_missing_parent(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            apk = _write_apk(base / "app.apk", _build_axml(_sample_manifest_tree()))
            existing_file = base / "existing.json"
            existing_file.write_bytes(b'{"keep":"me"}\n')

            res_file = _run_cli("scaffold", str(apk), "--out", str(existing_file))
            self.assertEqual(res_file.returncode, 2)
            self.assertFalse(res_file.stdout)
            self.assertEqual(json.loads(res_file.stderr)["error"]["code"], "E_OUTPUT_EXISTS")
            self.assertEqual(existing_file.read_bytes(), b'{"keep":"me"}\n')

            existing_dir = base / "existing-dir"
            existing_dir.mkdir()
            res_dir = _run_cli("scaffold", str(apk), "--out", str(existing_dir))
            self.assertEqual(res_dir.returncode, 2)
            self.assertEqual(json.loads(res_dir.stderr)["error"]["code"], "E_OUTPUT_EXISTS")

            missing_parent = base / "no-such-dir" / "out.json"
            res_parent = _run_cli("scaffold", str(apk), "--out", str(missing_parent))
            self.assertEqual(res_parent.returncode, 2)
            self.assertEqual(json.loads(res_parent.stderr)["error"]["code"], "E_IO")

    def test_scaffold_rejects_downgrade_version_and_package_mismatches(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            cand = _write_apk(base / "cand.apk", _build_axml(_sample_manifest_tree(version_code=10)))
            same_ver = _write_apk(base / "same.apk", _build_axml(_sample_manifest_tree(version_code=10)))
            higher_ver = _write_apk(base / "higher.apk", _build_axml(_sample_manifest_tree(version_code=11)))
            other_pkg = _write_apk(
                base / "other.apk",
                _build_axml(_sample_manifest_tree(package="com.example.other", version_code=5)),
            )

            for bad_old in (same_ver, higher_ver, other_pkg):
                with self.subTest(bad_old=bad_old.name):
                    out = base / f"out-{bad_old.stem}.json"
                    res = _run_cli("scaffold", str(cand), "--out", str(out), "--downgrade-apk", str(bad_old))
                    self.assertEqual(res.returncode, 2)
                    self.assertEqual(json.loads(res.stderr)["error"]["code"], "E_SCHEMA")
                    self.assertFalse(out.exists())

    def test_scaffold_rejects_corrupt_missing_unsafe_and_no_launcher_apks(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)

            # 1. Missing APK
            out1 = base / "o1.json"
            r1 = _run_cli("scaffold", str(base / "missing.apk"), "--out", str(out1))
            self.assertEqual(r1.returncode, 2)
            self.assertEqual(json.loads(r1.stderr)["error"]["code"], "E_IO")

            # 2. Not a ZIP file
            bad_zip = base / "notzip.apk"
            bad_zip.write_bytes(b"not a zip archive at all")
            r2 = _run_cli("scaffold", str(bad_zip), "--out", str(base / "o2.json"))
            self.assertEqual(r2.returncode, 2)
            self.assertEqual(json.loads(r2.stderr)["error"]["code"], "E_IO")

            # 3. Missing AndroidManifest.xml
            no_manifest = base / "nomanifest.apk"
            with zipfile.ZipFile(no_manifest, "w") as zf:
                zf.writestr("classes.dex", b"dex")
            r3 = _run_cli("scaffold", str(no_manifest), "--out", str(base / "o3.json"))
            self.assertEqual(r3.returncode, 2)
            self.assertEqual(json.loads(r3.stderr)["error"]["code"], "E_SCHEMA")

            # 4. Zip-slip path traversal entry
            zip_slip = base / "zipslip.apk"
            _write_apk(
                zip_slip,
                _build_axml(_sample_manifest_tree()),
                extra_entries={"../../evil.so": b"bad"},
            )
            r4 = _run_cli("scaffold", str(zip_slip), "--out", str(base / "o4.json"))
            self.assertEqual(r4.returncode, 2)
            self.assertEqual(json.loads(r4.stderr)["error"]["code"], "E_SCHEMA")

            # 5. Truncated / corrupt binary AXML
            valid_axml = _build_axml(_sample_manifest_tree())
            corrupt_axml_apk = _write_apk(base / "corrupt-axml.apk", valid_axml[:24])
            r5 = _run_cli("scaffold", str(corrupt_axml_apk), "--out", str(base / "o5.json"))
            self.assertEqual(r5.returncode, 2)
            self.assertEqual(json.loads(r5.stderr)["error"]["code"], "E_SCHEMA")

            # 6. No launchable/exported activity
            no_launcher_xml = (
                '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
                'package="com.example.nolauncher" android:versionCode="1">'
                '<application><activity android:name=".Secret" android:exported="false"/></application>'
                "</manifest>"
            ).encode("utf-8")
            no_launcher_apk = _write_apk(base / "nolauncher.apk", no_launcher_xml)
            r6 = _run_cli("scaffold", str(no_launcher_apk), "--out", str(base / "o6.json"))
            self.assertEqual(r6.returncode, 2)
            self.assertEqual(json.loads(r6.stderr)["error"]["code"], "E_SCHEMA")

            # 7. Oversized AndroidManifest.xml
            oversized_apk = _write_apk(base / "huge.apk", b"<manifest>" + b" " * (MAX_MANIFEST_BYTES + 16))
            with self.assertRaises(DroidChaosError) as ctx:
                inspect_apk_manifest(oversized_apk)
            self.assertEqual(ctx.exception.code, "E_LIMIT")

    def test_launcher_fallback_resolution_when_no_main_launcher_present(self):
        xml_fallback = (
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.example.tvapp" android:versionCode="3">'
            "<application>"
            '<activity android:name=".Private" android:exported="false"/>'
            '<activity android:name=".TvActivity" android:exported="true">'
            "<intent-filter>"
            '<action android:name="android.intent.action.MAIN"/>'
            '<category android:name="android.intent.category.LEANBACK_LAUNCHER"/>'
            "</intent-filter>"
            "</activity>"
            "</application>"
            "</manifest>"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            apk = _write_apk(Path(tmp) / "tv.apk", xml_fallback)
            info = inspect_apk_manifest(apk, require_launcher=True)
            self.assertEqual(info.launcher_activity, "com.example.tvapp.TvActivity")
            self.assertEqual(info.launcher_resolution, "main_fallback")

    def test_activity_alias_launcher_and_cli_option_validation(self):
        alias_xml = (
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.example.aliasapp" android:versionCode="5">'
            "<application>"
            '<activity android:name=".TargetActivity" android:exported="false"/>'
            '<activity-alias android:name=".LauncherAlias" android:targetActivity=".TargetActivity" android:exported="true">'
            "<intent-filter>"
            '<action android:name="android.intent.action.MAIN"/>'
            '<category android:name="android.intent.category.LAUNCHER"/>'
            "</intent-filter>"
            "</activity-alias>"
            "</application>"
            "</manifest>"
        ).encode("utf-8")
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            apk = _write_apk(base / "alias.apk", alias_xml)
            info = inspect_apk_manifest(apk, require_launcher=True)
            self.assertEqual(info.launcher_activity, "com.example.aliasapp.LauncherAlias")
            self.assertEqual(info.launcher_resolution, "main_launcher")

            for extra_args in (
                ("--max-recovery-ms", "0"),
                ("--max-recovery-ms", "300001"),
                ("--max-recovery-ms", "not-an-int"),
                ("--recovery-marker", "   "),
            ):
                with self.subTest(extra_args=extra_args):
                    out = base / "bad-args.json"
                    res = _run_cli("scaffold", str(apk), "--out", str(out), *extra_args)
                    self.assertEqual(res.returncode, 2)
                    self.assertFalse(out.exists())
