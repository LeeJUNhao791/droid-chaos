"""Optional local read-only stdio MCP adapter for droid-chaos.

Exposes only strictly read-only inspection and validation tools
(`droid_chaos_validate_scenario`, `droid_chaos_inspect_apk_manifest`).
Mutation and file-writing commands (`run`, `scaffold`, ADB transport,
airgap, process kill, memory trim, APK install) are intentionally NOT exposed.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from droid_chaos.apk_manifest import inspect_apk_manifest
from droid_chaos.cli import build_validate_result
from droid_chaos.errors import DroidChaosError

try:
    from mcp.server import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import ToolAnnotations

    MCP_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency
    MCPServer = None  # type: ignore[assignment]
    ToolError = ValueError  # type: ignore[assignment,misc]
    ToolAnnotations = None  # type: ignore[assignment]
    MCP_AVAILABLE = False


TOOL_NAME = "droid_chaos_validate_scenario"
INSPECT_TOOL_NAME = "droid_chaos_inspect_apk_manifest"
EXPOSED_TOOLS: tuple[str, ...] = (TOOL_NAME, INSPECT_TOOL_NAME)
TOOL_DESCRIPTION = (
    "Validate a local droid-chaos JSON v1 scenario file without executing ADB "
    "or device chaos actions. Read-only schema and invariant inspection only."
)
INSPECT_TOOL_DESCRIPTION = (
    "Safely inspect a local Android .apk archive's AndroidManifest.xml (binary AXML "
    "or text XML) without executing aapt2, ADB, or writing any files."
)
TOOL_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["scenario_path"],
    "properties": {
        "scenario_path": {
            "type": "string",
            "description": "Path to a local droid-chaos JSON v1 scenario file.",
        }
    },
}
INSPECT_TOOL_INPUT_SCHEMA: dict[str, Any] = {
    "type": "object",
    "additionalProperties": False,
    "required": ["apk_path"],
    "properties": {
        "apk_path": {
            "type": "string",
            "description": "Path to a local Android .apk archive.",
        }
    },
}
READ_ONLY_ANNOTATIONS: dict[str, bool] = {
    "read_only_hint": True,
    "destructive_hint": False,
    "idempotent_hint": True,
    "open_world_hint": False,
}


@dataclass(frozen=True)
class ValidationResult:
    """Structured MCP output matching `python -m droid_chaos validate` parity."""

    exit_code: int
    report: dict[str, Any]


def droid_chaos_validate_scenario(scenario_path: str) -> ValidationResult:
    """Validate a local JSON v1 chaos scenario strictly read-only.

    All paths are local; relative paths resolve against the server's launch
    working directory. Returns exit_code 0 with metadata on valid scenarios, or
    exit_code 2 with structured error details on invalid/missing inputs.
    """
    if not isinstance(scenario_path, str):
        raise ToolError("scenario_path must be a string")
    try:
        report = build_validate_result(scenario_path)
        return ValidationResult(exit_code=0, report=report)
    except DroidChaosError as exc:
        return ValidationResult(exit_code=2, report={"error": exc.to_dict()})
    except OSError as exc:
        err = DroidChaosError("E_IO", str(exc), scenario_path)
        return ValidationResult(exit_code=2, report={"error": err.to_dict()})


def droid_chaos_inspect_apk_manifest(apk_path: str) -> ValidationResult:
    """Inspect a local APK archive's AndroidManifest.xml strictly read-only.

    Returns exit_code 0 with parsed manifest metadata on success, or exit_code 2
    with structured error details on missing, corrupt, unsafe, or invalid APKs.
    """
    if not isinstance(apk_path, str):
        raise ToolError("apk_path must be a string")
    try:
        manifest = inspect_apk_manifest(apk_path, require_launcher=False)
        return ValidationResult(exit_code=0, report=manifest.to_dict())
    except DroidChaosError as exc:
        return ValidationResult(exit_code=2, report={"error": exc.to_dict()})
    except OSError as exc:
        err = DroidChaosError("E_IO", str(exc), apk_path)
        return ValidationResult(exit_code=2, report={"error": err.to_dict()})


def create_mcp_server(
    server_cls: Any = None,
    annotations_cls: Any = None,
) -> Any:
    """Construct the read-only MCPServer instance registering read-only inspection/validation tools."""
    srv_cls = server_cls or MCPServer
    ann_cls = annotations_cls or ToolAnnotations
    if srv_cls is None or ann_cls is None:
        raise RuntimeError(
            "Optional MCP dependency is not installed. Run: pip install -r requirements-mcp.txt"
        )
    server = srv_cls("droid-chaos")
    annotations = ann_cls(**READ_ONLY_ANNOTATIONS)
    server.tool(name=TOOL_NAME, description=TOOL_DESCRIPTION, annotations=annotations)(
        droid_chaos_validate_scenario
    )
    server.tool(
        name=INSPECT_TOOL_NAME,
        description=INSPECT_TOOL_DESCRIPTION,
        annotations=annotations,
    )(droid_chaos_inspect_apk_manifest)
    return server


mcp = create_mcp_server() if MCP_AVAILABLE else None


if __name__ == "__main__":
    if mcp is None:
        print(
            "Optional MCP dependency 'mcp==2.3.0' is not installed. "
            "Install with: python -m pip install -r requirements-mcp.txt",
            file=sys.stderr,
        )
        raise SystemExit(2)
    mcp.run(transport="stdio")
