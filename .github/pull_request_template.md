## Change

<!-- Describe the problem, design change, and affected modules. -->

## Verification

- Command: `python -B -m unittest discover -s tests -v`
- Result:

## Checklist

- [ ] Core `droid_chaos/` uses only Python 3.11+ standard library modules.
- [ ] Mock simulation remains strictly distinguished from real ADB execution (`mock_simulation` vs `real_adb`).
- [ ] Optional MCP server (`server.py`) remains strictly read-only (`droid_chaos_validate_scenario` and `droid_chaos_inspect_apk_manifest` only).
- [ ] Updated `README.md` and `README.zh-CN.md` if user-facing behavior changed.
