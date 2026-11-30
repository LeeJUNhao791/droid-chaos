# Contributing to droid-chaos

`droid-chaos` validates JSON v1 Android chaos-recovery scenarios and executes them deterministically via either `SubprocessAdbTransport` (real ADB) or `MockAdbTransport` (offline synthetic simulation). Keep all changes and claims strictly within this scope, and keep core `droid_chaos/` restricted to Python 3.11+ standard library modules.

## Verify a change

Run the full standard-library test suite and CLI smoke checks from the repository root:

```sh
python -B -m unittest discover -s tests -v
python -B -m droid_chaos validate examples/upgrade-and-airgap.json
python -B -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-pass.json --out tmp-pass-check
```

Include your exact test command and output in your pull request. Remove temporary output folders (`tmp-pass-check`) before committing.

## Scope & evidence rules

- Never add third-party dependencies to `droid_chaos/`. Optional MCP integration belongs solely in `server.py` and `requirements-mcp.txt`.
- Keep `server.py` strictly read-only (`droid_chaos_validate_scenario` only). Do not expose ADB mutation or chaos execution actions through an unguarded MCP tool.
- Never allow `MockAdbTransport` output to omit or obscure the `mock_simulation` / `MOCK SIMULATION — NOT REAL DEVICE PROOF` markings.
- Keep [README.md](README.md) and [README.zh-CN.md](README.zh-CN.md) in sync when updating CLI usage, schema rules, or exit codes.

## Report a bug

Use the [bug report template](.github/ISSUE_TEMPLATE/bug_report.md). Include your OS, Python version, `adb version` (if real-device), exact command, exit code, stdout/stderr JSON, and a minimal scenario/mock-fixture reproduction without private APKs or device secrets.
