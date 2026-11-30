---
name: droid-chaos
description: Validate Android chaos-recovery JSON v1 scenarios and run deterministic offline mock simulations or physical ADB fault-injection workflows for airgap isolation, process kill, memory trim, APK upgrade/downgrade rejection, and logcat recovery.
license: MIT
---

# droid-chaos

Use `droid-chaos` to validate Android chaos-recovery scenario definitions and
verify app upgrade integrity, airgap connectivity isolation, memory trim /
process-kill recovery, and logcat recovery timing.

## Read-only scenario validation (safe first step)

Always validate a scenario before touching any device or emulator:

```sh
python -m droid_chaos validate examples/upgrade-and-airgap.json
```

When the optional MCP adapter (`server.py`, requires `requirements-mcp.txt`) is
connected, ONLY `droid_chaos_validate_scenario` is exposed. It performs strict
read-only JSON v1 schema and invariant validation and returns `{exit_code, report}`.
Destructive/mutating chaos actions (`run`, `airgap_enable`, `process_kill`,
`trim_memory`, `apk_upgrade`) are intentionally excluded from MCP so an
unguarded agent cannot alter a physical device or toggle radios over MCP.

## Running offline mock simulations vs physical ADB devices

- **Offline simulation (no device, deterministic simulated clock):**

  ```sh
  python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-pass.json --out reports/mock-pass-01
  ```

  Mock runs record `"execution_mode": "mock_simulation"`,
  `"is_real_device_evidence": false`, and display
  `MOCK SIMULATION — NOT REAL DEVICE PROOF` in `report.html`. Never present a
  mock simulation as real-device acceptance.

- **Physical or emulator ADB execution:**

  ```sh
  python -m droid_chaos run path/to/scenario.json --serial <adb_serial> --out reports/device-run-01
  ```

  Verify `adb devices` shows `<adb_serial>` in `device` state and that every
  referenced APK path exists locally before running.

## Output & exit-code rules

- `--out` must point to a non-existent directory inside an existing parent
  directory; existing directories are refused (`exit 2`, `E_OUTPUT_EXISTS`).
- Exit `0`: all scenario assertions passed (and recovery within budget).
- Exit `1`: a chaos, airgap, upgrade/downgrade, logcat anomaly, or recovery-latency assertion failed.
- Exit `2`: invalid CLI arguments, invalid JSON/schema, missing ADB, unavailable device, or existing `--out` target.

See [README.md](README.md) and [docs/design/contract.md](docs/design/contract.md)
for the complete v1 schema and action specifications.
