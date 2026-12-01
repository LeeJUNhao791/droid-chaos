"""CLI entry point implementation for droid-chaos (`python -m droid_chaos ...`)."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Sequence

from .errors import DroidChaosError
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
        print(json.dumps({"error": exc.to_dict()}, ensure_ascii=True), file=sys.stderr)
        return 2
    except OSError as exc:
        err = DroidChaosError("E_IO", str(exc), "filesystem")
        print(json.dumps({"error": err.to_dict()}, ensure_ascii=True), file=sys.stderr)
        return 2
