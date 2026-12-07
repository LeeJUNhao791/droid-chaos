"""CLI entry point implementation for droid-chaos (`python -m droid_chaos ...`)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid
from typing import Sequence

from .errors import DroidChaosError
from .lease import acquire_lease, lease_exec, release_lease
from .report import check_output_target, write_reports
from .runner import run_scenario
from .scaffold import scaffold_scenario_file
from .scenario import load_scenario_file
from .transport import AdbTransport, MockAdbTransport, SubprocessAdbTransport


class _StrictParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise DroidChaosError("E_ARGUMENT", message, "arguments")


def _build_parser() -> _StrictParser:
    parser = _StrictParser(
        prog="droid_chaos",
        description="Deterministic Android chaos and recovery runner using Python standard library.",
    )
    sub = parser.add_subparsers(dest="command", required=True, parser_class=_StrictParser)

    validate_cmd = sub.add_parser("validate", help="Strictly validate a JSON v1 chaos scenario")
    validate_cmd.add_argument("scenario", help="Path to scenario JSON file")

    scaffold_cmd = sub.add_parser(
        "scaffold",
        help="Inspect a local APK manifest and synthesize a validated Scenario v1 JSON file",
    )
    scaffold_cmd.add_argument("apk", help="Path to candidate .apk file")
    scaffold_cmd.add_argument("--out", required=True, help="New output scenario JSON file path (create-only)")
    scaffold_cmd.add_argument(
        "--downgrade-apk",
        default=None,
        help="Optional older .apk to generate an apk_downgrade_expect_reject verification step",
    )
    scaffold_cmd.add_argument(
        "--recovery-marker",
        default=None,
        help="Optional logcat substring marker for logcat_wait recovery verification",
    )
    scaffold_cmd.add_argument(
        "--max-recovery-ms",
        type=int,
        default=None,
        help="Optional max recovery latency budget in milliseconds (1..300000)",
    )

    run_cmd = sub.add_parser("run", help="Run a validated chaos scenario via real ADB or a mock fixture")
    run_cmd.add_argument("scenario", help="Path to scenario JSON file")
    target_group = run_cmd.add_mutually_exclusive_group(required=True)
    target_group.add_argument("--serial", help="Physical or emulator ADB device serial")
    target_group.add_argument("--mock-fixture", help="Path to synthetic mock-device JSON fixture")
    run_cmd.add_argument("--adb", default=None, help="ADB executable path (only valid with --serial)")
    run_cmd.add_argument("--out", required=True, help="New output directory for report.json and report.html")

    lease_cmd = sub.add_parser("lease", help="Manage exclusive per-device leases and crash-safe execution")
    lease_sub = lease_cmd.add_subparsers(dest="lease_command", required=True, parser_class=_StrictParser)

    lease_acq = lease_sub.add_parser("acquire", help="Acquire an exclusive device lease")
    lease_acq.add_argument("--serial", required=True, help="Target ADB device serial")
    lease_acq.add_argument("--ttl", type=float, default=60.0, help="Lease TTL in seconds (default: 60)")
    lease_acq.add_argument("--wait-timeout", type=float, default=0.0, help="Seconds to wait if busy (default: 0)")
    lease_acq.add_argument("--agent-id", default=None, help="Caller agent identifier")
    lease_acq.add_argument("--lock-dir", default=None, help="Directory for lock and metadata files")

    lease_rel = lease_sub.add_parser("release", help="Release a held device lease")
    lease_rel.add_argument("--serial", required=True, help="Target ADB device serial")
    lease_rel.add_argument("--agent-id", default=None, help="Caller agent identifier")
    lease_rel.add_argument("--lock-dir", default=None, help="Directory for lock and metadata files")

    lease_ex = lease_sub.add_parser("exec", help="Acquire lease, execute command, and run crash-safe teardown")
    lease_ex.add_argument("--serial", required=True, help="Target ADB device serial")
    lease_ex.add_argument("--package", default=None, help="Optional Android package name for crash scoping")
    lease_ex.add_argument("--ttl", type=float, default=60.0, help="Lease TTL in seconds (default: 60)")
    lease_ex.add_argument("--wait-timeout", type=float, default=10.0, help="Seconds to wait if busy (default: 10)")
    lease_ex.add_argument("--agent-id", default=None, help="Caller agent identifier")
    lease_ex.add_argument("--lock-dir", default=None, help="Directory for lock and metadata files")
    lease_ex.add_argument("--restore-airgap", action="store_true", help="Restore airplane-mode state in finally teardown")
    lease_ex.add_argument("--capture-crash", action="store_true", help="Capture logcat -b crash tombstones on exit")
    lease_ex.add_argument("--out", default=None, help="New output directory for lease-report.json and lease-report.html")
    lease_ex.add_argument("--adb", default=None, help="ADB executable path")
    lease_ex.add_argument("--mock-fixture", default=None, help="Optional mock-device JSON fixture for offline testing")
    lease_ex.add_argument("--cmd-timeout", type=float, default=None, help="Optional subprocess timeout in seconds")
    lease_ex.add_argument("--duration-seconds", type=float, default=None, help="Declare sustained duration; requires command timeout >= duration and TTL >= command timeout + 75s cleanup")
    lease_ex.add_argument("--session-id", default=None, help="Shared ASCII ID exported to the child as DROID_CHAOS_SESSION_ID")
    lease_ex.add_argument("cmd", nargs=argparse.REMAINDER, help="Command to execute under lease (prefix with --)")
    return parser


def build_validate_result(scenario_path: str) -> dict[str, object]:
    """Validate a scenario file and build the CLI JSON summary."""
    scenario, info = load_scenario_file(scenario_path)
    return {
        "valid": True,
        "schema_version": scenario["schema_version"],
        "scenario_id": scenario["scenario_id"],
        "package_name": scenario["package_name"],
        "step_count": len(scenario["steps"]),
        "actions": [step["action"] for step in scenario["steps"]],
        "path": info["path"],
        "sha256": info["sha256"],
    }


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    failure_session = os.environ.get("DROID_CHAOS_SESSION_ID")
    try:
        args = parser.parse_args(argv)
        if args.command == "validate":
            result = build_validate_result(args.scenario)
            print(json.dumps(result, ensure_ascii=True))
            return 0

        if args.command == "scaffold":
            result = scaffold_scenario_file(
                args.apk,
                args.out,
                downgrade_apk_path=args.downgrade_apk,
                recovery_marker=args.recovery_marker,
                max_recovery_ms=args.max_recovery_ms,
            )
            print(json.dumps(result, ensure_ascii=True))
            return 0

        if args.command == "lease":
            if args.lease_command == "acquire":
                result = acquire_lease(
                    args.serial,
                    ttl=args.ttl,
                    wait_timeout=args.wait_timeout,
                    agent_id=args.agent_id,
                    lock_dir=args.lock_dir,
                )
                print(json.dumps(result, ensure_ascii=True))
                return 0
            if args.lease_command == "release":
                result = release_lease(
                    args.serial,
                    agent_id=args.agent_id,
                    lock_dir=args.lock_dir,
                )
                print(json.dumps(result, ensure_ascii=True))
                return 0
            if args.adb is not None and args.mock_fixture is not None:
                raise DroidChaosError("E_ARGUMENT", "--adb cannot be combined with --mock-fixture", "arguments")
            if args.session_id is None:
                args.session_id = failure_session if failure_session is not None else f"session-{uuid.uuid4().hex}"
            failure_session = failure_session if failure_session is not None else args.session_id
            lease_transport: AdbTransport
            if args.mock_fixture is not None:
                lease_transport = MockAdbTransport.from_file(args.mock_fixture)
            else:
                lease_transport = SubprocessAdbTransport(args.serial, adb_bin=args.adb or "adb")
            result = lease_exec(
                args.serial,
                args.cmd,
                transport=lease_transport,
                package_name=args.package,
                ttl=args.ttl,
                wait_timeout=args.wait_timeout,
                agent_id=args.agent_id,
                lock_dir=args.lock_dir,
                restore_airgap=args.restore_airgap,
                capture_crash=args.capture_crash,
                out_dir=args.out,
                cmd_timeout=args.cmd_timeout,
                duration_seconds=args.duration_seconds,
                session_id=args.session_id,
            )
            print(json.dumps(result, ensure_ascii=True))
            return int(result["exit_code"])

        if args.adb is not None and args.mock_fixture is not None:
            raise DroidChaosError("E_ARGUMENT", "--adb cannot be combined with --mock-fixture", "arguments")

        # Validate output path and scenario BEFORE touching any device or creating files.
        check_output_target(args.out)
        scenario, scenario_info = load_scenario_file(args.scenario)

        transport: AdbTransport
        if args.mock_fixture is not None:
            transport = MockAdbTransport.from_file(args.mock_fixture)
        else:
            transport = SubprocessAdbTransport(args.serial, adb_bin=args.adb or "adb")

        report = run_scenario(scenario, transport, scenario_info=scenario_info)
        written = write_reports(args.out, report)
        output = {
            "status": report["status"],
            "exit_code": report["exit_code"],
            "execution_mode": report["execution_mode"],
            "is_real_device_evidence": report["is_real_device_evidence"],
            "scenario_id": report["scenario"]["scenario_id"],
            "steps_passed": report["summary"]["steps_passed"],
            "steps_total": report["summary"]["steps_total"],
            "recovery_timing_ms": report["summary"]["recovery_timing_ms"],
            "report_json": written["report_json"],
            "report_html": written["report_html"],
        }
        print(json.dumps(output, ensure_ascii=True))
        return int(report["exit_code"])
    except DroidChaosError as exc:
        error = {"error": exc.to_dict()}
        if failure_session is not None:
            error["session_id"] = failure_session
        print(json.dumps(error, ensure_ascii=True), file=sys.stderr)
        return exc.exit_code
    except OSError as exc:
        err = DroidChaosError("E_IO", str(exc), "filesystem")
        print(json.dumps({"error": err.to_dict()}, ensure_ascii=True), file=sys.stderr)
        return 2
