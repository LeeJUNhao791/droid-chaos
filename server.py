"""Optional local read-only stdio MCP adapter for droid-chaos scenario validation.

Mutation and fault-injection commands (`run`, ADB transport, airgap, process kill,
memory trim, APK install) are intentionally NOT exposed through MCP.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import sys
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from droid_chaos.__main__ import build_validate_result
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
EXPOSED_TOOLS: tuple[str, ...] = (TOOL_NAME,)
TOOL_DESCRIPTION = (
    "Validate a local droid-chaos JSON v1 scenario file without executing ADB "
    "or device chaos actions. Read-only schema and invariant inspection only."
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


def create_mcp_server(
    server_cls: Any = None,
    annotations_cls: Any = None,
) -> Any:
    """Construct the read-only MCPServer instance registering only scenario validation."""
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
