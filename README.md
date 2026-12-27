# droid-chaos

[English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/LeeJUNhao791/droid-chaos/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/LeeJUNhao791/droid-chaos/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LeeJUNhao791/droid-chaos)](https://github.com/LeeJUNhao791/droid-chaos/releases/latest)
[![MIT License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Deterministic Android chaos-injection, airgap isolation, APK upgrade/downgrade-rejection, and logcat recovery verifier powered exclusively by Python 3.11+ standard library modules.

![droid-chaos pipeline: strict scenario validation, real ADB versus mock simulation boundary, 11-step chaos and upgrade timeline, and non-overwriting reports](docs/assets/droid-chaos-demo.svg)

![15-second offline CLI walkthrough of droid-chaos running scenario validation, mock PASS/FAIL checks, overwrite guard, and lease exec smoke test on synthetic fixtures](docs/assets/droid-chaos-demo.gif)

*15-second terminal replay rendered from actual offline CLI executions on bundled synthetic fixtures (`mock_simulation`, `is_real_device_evidence: false`; not a physical Android device recording). See the [verbatim sanitized transcript](docs/assets/droid-chaos-demo-transcript.txt).*

## Quick start

Requires Python 3.11+ with **zero third-party dependencies** for the core CLI and test suite. Physical device runs require Android `adb` on `PATH` (or `--adb`).

Download the attached source ZIP and `SHA256SUMS` from the [latest release](https://github.com/LeeJUNhao791/droid-chaos/releases/latest), verify its SHA-256, extract it, and open a terminal in the extracted `droid-chaos` directory (the one containing this README). Run the commands from that directory; no package installation is needed.

```sh
# 1. Scaffold a Scenario v1 JSON directly from a local APK (no aapt2 or device required)
python -m droid_chaos scaffold path/to/app-release.apk --out my-scenario.json --downgrade-apk path/to/app-old.apk

# 2. Strictly validate a JSON v1 scenario (no device calls, no files written)
python -m droid_chaos validate examples/upgrade-and-airgap.json

# 3. Run deterministic offline simulation (PASS synthetic fixture -> exit 0)
python -c "from pathlib import Path; Path('reports').mkdir(exist_ok=True)"
python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-pass.json --out reports/mock-pass-01

# 4. Run deterministic offline simulation (FAIL airgap-leak fixture -> exit 1)
python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-fail.json --out reports/mock-fail-01

# 5. Run the standard-library unit test suite
python -m unittest discover -s tests -v
```

Steps 2–5 work without an APK or Android tools. Step 1 needs your local APKs; omit `--downgrade-apk` if you only have one. All `run` commands above explicitly select mock simulation. On a repeat run, choose new output names such as `mock-pass-02`.

`scaffold` safely parses compiled binary AXML (`AndroidManifest.xml`) from local `.apk` archives in pure Python (extracting `package`, `versionCode`, `versionName`, SDK levels, `MAIN`+`LAUNCHER` activity, exported components, and permissions) and writes a create-only Scenario v1 JSON containing `launch_activity` -> `airgap_enable` -> `assert_airgap` -> `trim_memory` (`RUNNING_CRITICAL`) -> `process_kill` -> `launch_activity` -> `logcat_wait` (plus `apk_downgrade_expect_reject` when `--downgrade-apk` is supplied with a lower `versionCode`). Optional flags: `--recovery-marker <text>` and `--max-recovery-ms <int>`.

The candidate must already be installed. Generated scenarios clear logcat before explicitly relaunching after force-stop; the default `Displayed` marker checks startup only. Supply an app-specific `--recovery-marker` to check business recovery. The runner attempts to restore the original airplane-mode flag on success or failure and reports cleanup failures; individual radios, app data and process state are not restored. See [scaffold limits](docs/design/contract.md#8-apk-scaffold-boundaries) before device use.

Scaffold requires one enabled, exported `MAIN`+`LAUNCHER` activity (or, when none exists, one `MAIN`+`LEANBACK_LAUNCHER` activity). Missing or ambiguous launchers return `E_SCHEMA` without writing a scenario. Inspect the activity inventory and manually author a Scenario v1 with the intended `package_name` and `activity`, then run `validate`; arbitrary exported pages are not selected automatically.

To inspect an ambiguous APK without selecting a launcher:

```sh
python -c "import json,sys; from droid_chaos.apk_manifest import inspect_apk_manifest; print(json.dumps(inspect_apk_manifest(sys.argv[1]).to_dict(),indent=2))" path/to/app.apk
```

For manual recovery, copy `examples/upgrade-and-airgap.json` to a new file, set `package_name` and `activity` from the inventory, and review every step. Any step-level `activity` overrides the top-level value; update those too. Remove upgrade/downgrade steps when they are not intended, and replace the example recovery marker with your own. Save as UTF-8 without BOM, then run `validate`. For a synthetic run, adapt the fixture to the edited scenario as shown in [the mock example](docs/actual-apk-validation.md#reproduce-with-your-own-apk); the unchanged example fixture is not an app-specific observation.

The `--out` target (directory for `run`, file for `scaffold`) **must not already exist** (even an empty directory or existing file is refused with exit code `2` and `E_OUTPUT_EXISTS`), and its parent directory must exist. Each `run` writes deterministic `report.json` and self-contained, zero-script static `report.html`.

### Separate real-device execution

The following command changes device state. Use it only for an intended physical-device or emulator test after reviewing your scenario and the scaffold limits above:

```sh
python -m droid_chaos run path/to/your-scenario.json --serial emulator-5554 --out reports/device-run-01
```

## Device Lease & Crash-Safe Wrapper (`lease`)

When multiple agents or CI jobs share a physical device or emulator, `lease` enforces per-serial mutual exclusion via OS file locks (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) and TTL-bounded lease metadata JSON:

```sh
# Acquire / release an exclusive device lease
python -m droid_chaos lease acquire --serial emulator-5554 --ttl 60 --wait-timeout 10 --agent-id ci-worker-1
python -m droid_chaos lease release --serial emulator-5554 --agent-id ci-worker-1

# Offline wrapper smoke test; this child does not touch a device
python -B -m droid_chaos lease exec --serial mock-pixel-8-api34 --mock-fixture examples/mock-device-pass.json --session-id wrapper-smoke --out reports/lease-smoke -- python -B -c "print('lease child')"
```

- **Contention & TTL takeover:** Active leases return `E_DEVICE_BUSY` (exit `5`) once `--wait-timeout` expires. `lease exec` retains a separate OS guard through execution and teardown, including metadata expiry or clock changes; same-agent reacquisition and tokenless release cannot displace it. After the process/guard exits, expired metadata can be taken over atomically. All participants must use the same `--lock-dir`; this coordinates one host, not multiple hosts.
- Ordinary-owner release can wait up to 2 seconds for another acquirer's temporary inspection guard. Execution metadata keeps the tokenless guard check immediate; the initial metadata read only chooses retry timing, and release authority is rechecked under both locks.
- **Crash-safe teardown (`--restore-airgap`):** Reads the initial global airplane flag and attempts restoration in `finally`. An unavailable initial state prevents the child starting; it is not guessed. Capture/restoration/release errors remain visible under `cleanup` and make an otherwise successful command fail. `finally` cannot restore a lost device or a terminated host process.
- **16 KB / JNI tombstone capture (`--capture-crash`):** Runs `adb -s <serial> logcat -d -b crash`, extracts `SIGSEGV`, `SIGABRT`, `dlopen failed`, and `16 KB` / `ELF` alignment errors (scoped to `--package` when provided), and writes `lease-report.json` + zero-script CSP-hardened `lease-report.html` into a new `--out` directory.

## Sustained session wrapper

`lease exec --duration-seconds 300` is an opt-in budget check: it requires a finite `--cmd-timeout >= 300` and `--ttl >= cmd-timeout + 75` seconds. The 75-second reserve covers bounded initial-state/crash/restoration operations and release overhead; it is a reserve, not a guarantee that an unavailable device can be cleaned up. The command timeout terminates the direct child; this wrapper does not manage arbitrary grandchildren. Existing scenario v1 is unchanged.

`--session-id` (1–128 ASCII letters/digits/`._-`, starting alphanumeric) is recorded in lease metadata, execution failures and cleanup, and exported as `DROID_CHAOS_SESSION_ID` to the child. EdgeEval inherits it and rejects a conflicting explicit ID. The lease report's command result and cleanup status remain distinct from the card's measurement coverage/quality verdict. Retained crash buffers may contain old lines; a shared ID alone does not attribute a crash to this session.

**Future physical-device recipe — run only after explicit manual start authorization.** Prepare an actual loopback endpoint/ADB forward first, replace `SERIAL`, `MODEL` and `QUANT`, and choose new output names. This example assumes the two source directories are siblings, starts from the droid-chaos root, and sets both module paths so the wrapped command works from another working directory. On Windows PowerShell:

```powershell
$droidRoot = (Resolve-Path .).Path
$edgeRoot = (Resolve-Path ../edgeeval-bench).Path
$env:PYTHONPATH = "$droidRoot$([IO.Path]::PathSeparator)$edgeRoot"
New-Item -ItemType Directory -Path ../soak-reports -Force | Out-Null
$reportRoot = (Resolve-Path ../soak-reports).Path
python -B -m droid_chaos lease exec --serial SERIAL --package com.example.edgeeval --duration-seconds 300 --cmd-timeout 375 --ttl 450 --session-id physical-soak-001 --restore-airgap --capture-crash --out "$reportRoot/lease-001" -- python -B -m edgeeval device-probe --endpoint http://127.0.0.1:8080/v1/chat/completions --suite "$edgeRoot/examples/tool_call_suite.json" --adb SERIAL --package com.example.edgeeval --model MODEL --quant QUANT --duration-seconds 300 --timeout-seconds 30 --run-id physical-soak-001 --out "$reportRoot/probe-001"
```

The 375-second child budget allows the 300-second target, an in-flight request and bounded sampling overhead; the actual elapsed/overrun and timeout status are reported. Review null/status/count fields in both windows. ADB telemetry does not establish that inference ran on the phone. This software phase does not execute physical thermal testing or a bounded mmap pressure application. `trim_memory`, force-stop and PID disappearance are not OOM evidence.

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
| `5` | Device lease busy (`E_DEVICE_BUSY`) after `--wait-timeout` expires or release owned by another agent | JSON `{"error": {"code": "E_DEVICE_BUSY", ...}}` on `stderr` |

Stable error codes: `E_ARGUMENT`, `E_JSON`, `E_LIMIT`, `E_SCHEMA`, `E_IO`, `E_OUTPUT_EXISTS`, `E_ADB_MISSING`, `E_ADB_UNAVAILABLE`, `E_DEVICE_BUSY`.

## Scope & evidence honesty

See [actual APK static cross-check and reproduction](docs/actual-apk-validation.md) for a two-sample comparison with SDK `aapt2` and the separate mock-only execution boundary.

`droid-chaos` separates transport proof strictly by `execution_mode`:

- **`mock_simulation` (`MockAdbTransport`):** Runs offline against deterministic synthetic fixtures (`examples/mock-device-pass.json`, `examples/mock-device-fail.json`) using a virtual clock (`timing_source="simulated_clock"`). Reports record `"is_real_device_evidence": false` and render an explicit **`MOCK SIMULATION — NOT REAL DEVICE PROOF`** banner in `report.html`. **Mock runs never prove real Android device behavior.**
- **`real_adb` (`SubprocessAdbTransport`):** Invokes `adb -s <serial>` with `shell=False` and explicit timeouts against a connected device or emulator (`timing_source="wall_clock"`). It checks only the observed ADB command outputs, connectivity dumps, and bounded logcat snapshots—it does not certify hardware RF isolation or production app readiness.

## Optional read-only MCP adapter

An optional local stdio MCP server (`server.py`) is provided for agent workflows (see [SKILL.md](SKILL.md)). It requires `mcp==2.3.0` (`requirements-mcp.txt`):

```sh
python -m pip install -r requirements-mcp.txt
python -B server.py
```

For safety, `server.py` exposes **only** the read-only `droid_chaos_validate_scenario` and `droid_chaos_inspect_apk_manifest` tools (`read_only_hint=true`, `destructive_hint=false`, `open_world_hint=false`). File-writing (`scaffold`) and device mutation commands (radio toggling, process killing, memory trim, and APK installation) are deliberately excluded from MCP.

## Contributing & license

See [CONTRIBUTING.md](CONTRIBUTING.md), [CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md), [SECURITY.md](SECURITY.md), [CHANGELOG.md](CHANGELOG.md), and [docs/design/contract.md](docs/design/contract.md). Licensed under the [MIT License](LICENSE).
