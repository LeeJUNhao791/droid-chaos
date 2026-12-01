---
name: droid-chaos
description: Validate Android chaos-recovery JSON v1 scenarios and run deterministic offline mock simulations or physical ADB fault-injection workflows for airgap isolation, process kill, memory trim, APK upgrade/downgrade rejection, and logcat recovery.
license: MIT
---

# droid-chaos

Use `droid-chaos` to validate Android chaos-recovery scenario definitions and
verify app upgrade integrity, airgap connectivity isolation, memory trim /
process-kill recovery, and logcat recovery timing.

## Read-only inspection & scenario scaffolding

Always inspect or validate before touching any device or emulator:

Scaffolding is static inspection, not installability or device proof. The candidate
must already be installed. Generated runs clear logcat before an explicit relaunch;
the default `Displayed` marker checks startup only. Use an app-specific marker for
business recovery. Generated runs attempt to restore the initial airplane-mode
flag on success or failure, but not individual radios, process state or app data.

```sh
python -m droid_chaos validate examples/upgrade-and-airgap.json
python -m droid_chaos scaffold path/to/app.apk --out scenario.json [--downgrade-apk path/to/old.apk] [--recovery-marker "<text>"] [--max-recovery-ms 5000]
```

When the optional MCP adapter (`server.py`, requires `requirements-mcp.txt`) is
connected, ONLY read-only `droid_chaos_validate_scenario` and
`droid_chaos_inspect_apk_manifest` are exposed. Both perform strict read-only
inspection without executing `aapt2` or ADB and return `{exit_code, report}`.
File-writing (`scaffold`) and destructive/mutating chaos actions (`run`,
`airgap_enable`, `process_kill`, `trim_memory`, `apk_upgrade`) are
intentionally excluded from MCP so an unguarded agent cannot alter a physical
device, toggle radios, or write files over MCP.

## Running offline mock simulations vs physical ADB devices

- **Offline simulation (no device, deterministic simulated clock):**

  ```sh
  python -c "from pathlib import Path; Path('reports').mkdir(exist_ok=True)"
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
