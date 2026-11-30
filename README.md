# droid-chaos

[English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/LeeJUNhao791/droid-chaos/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/LeeJUNhao791/droid-chaos/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LeeJUNhao791/droid-chaos?include_prereleases)](https://github.com/LeeJUNhao791/droid-chaos/releases)
[![MIT License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Deterministic Android chaos-injection, airgap isolation, APK upgrade/downgrade-rejection, and logcat recovery verifier powered exclusively by Python 3.11+ standard library modules.

![droid-chaos pipeline: strict scenario validation, real ADB versus mock simulation boundary, 11-step chaos and upgrade timeline, and non-overwriting reports](docs/assets/droid-chaos-demo.svg)

## Quick start

Requires Python 3.11+ with **zero third-party dependencies** for the core CLI and test suite. Physical device runs require Android `adb` on `PATH` (or `--adb`).

```sh
# 1. Strictly validate a JSON v1 scenario (no device calls, no files written)
python -m droid_chaos validate examples/upgrade-and-airgap.json

# 2. Run deterministic offline simulation (PASS synthetic fixture -> exit 0)
python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-pass.json --out reports/mock-pass-01

# 3. Run deterministic offline simulation (FAIL airgap-leak fixture -> exit 1)
python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-fail.json --out reports/mock-fail-01

# 4. Run against a physical or emulator ADB target (requires real APKs & device)
python -m droid_chaos run path/to/your-scenario.json --serial emulator-5554 --out reports/device-run-01

# 5. Run the standard-library unit test suite
python -m unittest discover -s tests -v
```

The `--out` directory **must not already exist** (even an empty directory is refused with exit code `2` and `E_OUTPUT_EXISTS`), and its parent directory must exist. Each run writes deterministic `report.json` and self-contained, zero-script static `report.html`.

## Scenario v1 & supported actions

Scenarios follow the strict bounded JSON v1 profile documented in [docs/design/contract.md](docs/design/contract.md) (UTF-8 without BOM, `<= 1 MiB`, max container depth `32`, `1..64` steps, no duplicate object keys, no `NaN`/`Infinity`, unknown fields rejected with `E_SCHEMA`).

| Action | Purpose | Key Checks |
| --- | --- | --- |
| `apk_upgrade` | Install candidate APK (`install [-r] [-t]`) | Exit `0`, `"Success"` line, optional `versionCode` check, `INSTALL_FAILED_*` diagnosis |
| `apk_downgrade_expect_reject` | Attempt downgrade APK (`install -r`) | Fails if downgrade succeeds or fails with a different install code; optional `versionCode` check |
| `launch_activity` | Start activity (`am start [-W] [-S] -n`) | Requires `"Status: ok"`, optional `max_launch_ms`, scans logcat for anomalies |
| `airgap_enable` | Enable airplane mode (`cmd connectivity` / `settings put`) | Captures exit code and optional `settle_ms` |
| `airgap_disable` | Disable airplane mode | Captures exit code and optional `settle_ms` |
| `assert_airgap` | Probe `settings get global airplane_mode_on` + `dumpsys connectivity` | Detects `airgap_leak_active_network` when radio/network remains `CONNECTED`/`VALIDATED` |
| `trim_memory` | Dispatch `am send-trim-memory <pkg> <level>` | Validates standard `ComponentCallbacks2` level and checks logcat anomalies |
| `process_kill` | Terminate app (`am force-stop` / `am kill` / `am crash`) | Verifies command exit and optionally scans logcat |
| `logcat_wait` | Poll `logcat -d -v time` for recovery marker | Substring or regex match, `max_recovery_ms` bound, fails on Crash/ANR/LMK |

## Exit codes & stable error codes

| Exit | Meaning | Output |
| --- | --- | --- |
| `0` | `validate` passed, or all scenario steps & recovery budget passed | JSON summary on `stdout` |
| `1` | Chaos, airgap, upgrade/downgrade, logcat anomaly, or recovery-latency assertion failed | JSON summary on `stdout`; `report.json` + `report.html` written |
| `2` | Invalid arguments, JSON/schema/limit violation, missing `adb`, unavailable device, missing APK, or existing `--out` | JSON `{"error": {"code", "message", "location"}}` on `stderr` |

Stable error codes: `E_ARGUMENT`, `E_JSON`, `E_LIMIT`, `E_SCHEMA`, `E_IO`, `E_OUTPUT_EXISTS`, `E_ADB_MISSING`, `E_ADB_UNAVAILABLE`.

## Scope & evidence honesty

`droid-chaos` separates transport proof strictly by `execution_mode`:

- **`mock_simulation` (`MockAdbTransport`):** Runs offline against deterministic synthetic fixtures (`examples/mock-device-pass.json`, `examples/mock-device-fail.json`) using a virtual clock (`timing_source="simulated_clock"`). Reports record `"is_real_device_evidence": false` and render an explicit **`MOCK SIMULATION — NOT REAL DEVICE PROOF`** banner in `report.html`. **Mock runs never prove real Android device behavior.**
- **`real_adb` (`SubprocessAdbTransport`):** Invokes `adb -s <serial>` with `shell=False` and explicit timeouts against a connected device or emulator (`timing_source="wall_clock"`). It checks only the observed ADB command outputs, connectivity dumps, and bounded logcat snapshots—it does not certify hardware RF isolation or production app readiness.

## Optional read-only MCP adapter

An optional local stdio MCP server (`server.py`) is provided for agent workflows (see [SKILL.md](SKILL.md)). It requires `mcp==2.3.0` (`requirements-mcp.txt`):

```sh
python -m pip install -r requirements-mcp.txt
python -B server.py
```

For safety, `server.py` exposes **only** the read-only `droid_chaos_validate_scenario` tool (`read_only_hint=true`, `destructive_hint=false`, `open_world_hint=false`). Device mutation, radio toggling, process killing, and APK installation are deliberately excluded from MCP.

## Contributing & license

See [CONTRIBUTING.md](CONTRIBUTING.md), [CHANGELOG.md](CHANGELOG.md), and [docs/design/contract.md](docs/design/contract.md). Licensed under the [MIT License](LICENSE).
