"""Contract tests for the decoupled read-only MCP adapter (`server.py`)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

import server

ROOT = Path(__file__).resolve().parents[1]


class McpContractTests(unittest.TestCase):
    def test_only_read_only_tools_are_exposed(self):
        self.assertEqual(
            server.EXPOSED_TOOLS,
            ("droid_chaos_validate_scenario", "droid_chaos_inspect_apk_manifest"),
        )
        self.assertEqual(server.TOOL_NAME, "droid_chaos_validate_scenario")
        self.assertEqual(server.INSPECT_TOOL_NAME, "droid_chaos_inspect_apk_manifest")
        self.assertTrue(server.READ_ONLY_ANNOTATIONS["read_only_hint"])
        self.assertFalse(server.READ_ONLY_ANNOTATIONS["destructive_hint"])
        self.assertTrue(server.READ_ONLY_ANNOTATIONS["idempotent_hint"])
        self.assertFalse(server.READ_ONLY_ANNOTATIONS["open_world_hint"])

        schema = server.TOOL_INPUT_SCHEMA
        self.assertEqual(schema["required"], ["scenario_path"])
        self.assertFalse(schema["additionalProperties"])
        self.assertEqual(schema["properties"]["scenario_path"]["type"], "string")

        inspect_schema = server.INSPECT_TOOL_INPUT_SCHEMA
        self.assertEqual(inspect_schema["required"], ["apk_path"])
        self.assertFalse(inspect_schema["additionalProperties"])
        self.assertEqual(inspect_schema["properties"]["apk_path"]["type"], "string")

    def test_requirements_mcp_pins_expected_sdk_version(self):
        req = (ROOT / "requirements-mcp.txt").read_text(encoding="utf-8").strip()
        self.assertEqual(req, "mcp==2.3.0")

    def test_validate_tool_matches_cli_and_never_invokes_subprocess_or_mutates_files(self):
        example = ROOT / "examples" / "upgrade-and-airgap.json"
        before_sha = hashlib.sha256(example.read_bytes()).hexdigest()

        with patch("subprocess.run", side_effect=AssertionError("MCP validate must not invoke ADB/subprocess")):
            result = server.droid_chaos_validate_scenario(str(example))

        cli = subprocess.run(
            [sys.executable, "-B", "-m", "droid_chaos", "validate", str(example)],
            cwd=ROOT,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(cli.returncode, 0, cli.stderr)
        self.assertEqual(result.exit_code, 0)
        self.assertEqual(result.report, json.loads(cli.stdout))
        self.assertEqual(hashlib.sha256(example.read_bytes()).hexdigest(), before_sha)

    def test_validate_tool_handles_invalid_missing_and_nul_paths_read_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "invalid.json"
            bad.write_text('{"schema_version": 99}', encoding="utf-8")

            for target, expected_code in (
                (str(bad), "E_SCHEMA"),
                (str(Path(tmp) / "missing.json"), "E_IO"),
                ("bad\0path.json", "E_IO"),
            ):
                with self.subTest(target=target):
                    res = server.droid_chaos_validate_scenario(target)
                    self.assertEqual(res.exit_code, 2)
                    self.assertEqual(res.report["error"]["code"], expected_code)

        with self.assertRaises(Exception):
            server.droid_chaos_validate_scenario(123)  # type: ignore[arg-type]

    def test_inspect_apk_manifest_tool_is_read_only_and_handles_errors(self):
        manifest_xml = (
            '<manifest xmlns:android="http://schemas.android.com/apk/res/android" '
            'package="com.example.mcp" android:versionCode="7" android:versionName="1.7">'
            "<uses-sdk android:minSdkVersion=\"24\" android:targetSdkVersion=\"34\"/>"
            '<uses-permission android:name="android.permission.INTERNET"/>'
            "<application>"
            '<activity android:name=".MainActivity" android:exported="true">'
            "<intent-filter>"
            '<action android:name="android.intent.action.MAIN"/>'
            '<category android:name="android.intent.category.LAUNCHER"/>'
            "</intent-filter>"
            "</activity>"
            "</application>"
            "</manifest>"
        )
        with tempfile.TemporaryDirectory() as tmp:
            apk_path = Path(tmp) / "sample.apk"
            with zipfile.ZipFile(apk_path, "w") as zf:
                zf.writestr("AndroidManifest.xml", manifest_xml)
            before_sha = hashlib.sha256(apk_path.read_bytes()).hexdigest()

            with patch("subprocess.run", side_effect=AssertionError("MCP inspect must not invoke subprocess")):
                res = server.droid_chaos_inspect_apk_manifest(str(apk_path))

            self.assertEqual(res.exit_code, 0)
            self.assertEqual(res.report["package"], "com.example.mcp")
            self.assertEqual(res.report["version_code"], 7)
            self.assertEqual(res.report["launcher_activity"], "com.example.mcp.MainActivity")
            self.assertEqual(hashlib.sha256(apk_path.read_bytes()).hexdigest(), before_sha)
            self.assertEqual(list(Path(tmp).iterdir()), [apk_path])

            missing = server.droid_chaos_inspect_apk_manifest(str(Path(tmp) / "missing.apk"))
            self.assertEqual(missing.exit_code, 2)
            self.assertEqual(missing.report["error"]["code"], "E_IO")

            nul_res = server.droid_chaos_inspect_apk_manifest("bad\0.apk")
            self.assertEqual(nul_res.exit_code, 2)
            self.assertEqual(nul_res.report["error"]["code"], "E_IO")

        with self.assertRaises(Exception):
            server.droid_chaos_inspect_apk_manifest(123)  # type: ignore[arg-type]

    def test_create_mcp_server_registers_only_read_only_tools(self):
        registered: list[tuple[str, str, dict, object]] = []

        class FakeAnnotations:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        class FakeMCPServer:
            def __init__(self, name: str):
                self.name = name

            def tool(self, *, name: str, description: str, annotations: FakeAnnotations):
                def decorator(fn):
                    registered.append((name, description, annotations.kwargs, fn))
                    return fn
                return decorator

        srv = server.create_mcp_server(server_cls=FakeMCPServer, annotations_cls=FakeAnnotations)
        self.assertEqual(srv.name, "droid-chaos")
        self.assertEqual(len(registered), 2)
        self.assertEqual(
            [item[0] for item in registered],
            ["droid_chaos_validate_scenario", "droid_chaos_inspect_apk_manifest"],
        )
        for _name, _desc, ann_kwargs, _fn in registered:
            self.assertEqual(ann_kwargs, server.READ_ONLY_ANNOTATIONS)
        self.assertIs(registered[0][3], server.droid_chaos_validate_scenario)
        self.assertIs(registered[1][3], server.droid_chaos_inspect_apk_manifest)


@unittest.skipUnless(server.MCP_AVAILABLE, "optional mcp package not installed")
class McpStdioRoundTripTests(unittest.IsolatedAsyncioTestCase):
    async def test_stdio_client_lists_and_validates_scenario(self) -> None:
        from mcp import Client, StdioServerParameters

        async with Client(
            StdioServerParameters(
                command=sys.executable,
                args=["-B", str(ROOT / "server.py")],
                cwd=ROOT,
            )
        ) as client:
            tools = (await client.list_tools()).tools
            self.assertEqual(
                [t.name for t in tools],
                ["droid_chaos_validate_scenario", "droid_chaos_inspect_apk_manifest"],
            )
            for tool in tools:
                self.assertTrue(tool.annotations.read_only_hint)
                self.assertFalse(tool.annotations.destructive_hint)
                self.assertTrue(tool.annotations.idempotent_hint)
                self.assertFalse(tool.annotations.open_world_hint)

            res_ok = await client.call_tool(
                "droid_chaos_validate_scenario",
                {"scenario_path": "examples/upgrade-and-airgap.json"},
            )
            self.assertFalse(res_ok.is_error, res_ok.content)
            self.assertEqual(res_ok.structured_content["exit_code"], 0)
            self.assertEqual(res_ok.structured_content["report"]["scenario_id"], "synthetic-upgrade-and-airgap-v1")

            res_missing = await client.call_tool(
                "droid_chaos_validate_scenario",
                {"scenario_path": "examples/does-not-exist.json"},
            )
            self.assertFalse(res_missing.is_error, res_missing.content)
            self.assertEqual(res_missing.structured_content["exit_code"], 2)
            self.assertEqual(res_missing.structured_content["report"]["error"]["code"], "E_IO")

            with tempfile.TemporaryDirectory() as tmp:
                apk = Path(tmp) / "sample.apk"
                with zipfile.ZipFile(apk, "w") as archive:
                    archive.writestr("AndroidManifest.xml", '<manifest package="com.example.roundtrip"/>')
                original = apk.read_bytes()
                inspected = await client.call_tool("droid_chaos_inspect_apk_manifest", {"apk_path": str(apk)})
                self.assertFalse(inspected.is_error, inspected.content)
                self.assertEqual(inspected.structured_content["exit_code"], 0)
                self.assertEqual(inspected.structured_content["report"]["package"], "com.example.roundtrip")
                self.assertEqual(apk.read_bytes(), original)
                self.assertEqual(list(Path(tmp).iterdir()), [apk])
