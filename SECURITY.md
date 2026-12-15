# Security Policy

## Supported Versions

| Version | Supported |
| --- | --- |
| `0.4.x` (source previews) | Yes |
| `< 0.4.0` | No |

## Scope Boundaries

`droid-chaos` validates and runs bounded Android chaos, airgap, upgrade/downgrade, and leased device-execution scenarios using Python 3.11+ standard library modules, plus an optional local read-only stdio MCP adapter (`server.py`).

- **ADB & lease boundaries**: `SubprocessAdbTransport` invokes `adb -s <serial>` with `shell=False` and explicit command timeouts; scenario JSON inputs are bounded (`<= 1 MiB`, max container depth `32`, `1..64` steps, strict schema validation); device leases isolate concurrent runs via lock files and `--session-id` validation; `--out` refuses existing paths (`E_OUTPUT_EXISTS`).
- **Read-only MCP boundary**: `server.py` deliberately exposes only read-only inspection/validation tools (`droid_chaos_validate_scenario`, `droid_chaos_inspect_apk_manifest`) and excludes all file-writing and device-mutating commands.

## Reporting a Vulnerability

If you discover a security issue (for example, ADB argument/shell injection, device-lease lock bypass or race leading to unintended device mutation, path traversal or overwrite bypass in `--out` or APK inspection, crafted APK/manifest/JSON parser crashes, HTML/script injection in `report.html`, or unintended write/mutation exposure in `server.py`), please report it privately via GitHub Security Advisories on `LeeJUNhao791/droid-chaos` rather than opening a public issue.

**Do not attach** proprietary APKs, private signing keystores, real device serials/PII, or unredacted local host paths.

Please include:
- A minimal synthetic reproduction case (such as a Scenario v1 JSON or mock transport fixture).
- The Python version, OS, and exact command-line flags used.
- Observed behavior vs. expected behavior.
