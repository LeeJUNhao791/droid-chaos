# Changelog

## Unreleased

## v0.2.0-preview.2 (unreleased)

- Refuse scaffold generation when no launcher exists or multiple launchers match the preferred category, with manual Scenario v1 target-selection guidance. Keep single `MAIN`+`LAUNCHER` selection and the `MAIN`+`LEANBACK_LAUNCHER` fallback; do not guess from `DEFAULT`, MAIN-only, or arbitrary exported activities. Read-only inspection returns no selected activity for absent or ambiguous launchers.
- Reject invalid binary AXML attribute names instead of silently dropping attributes such as `exported=false` and generating a scenario for the wrong target.
- Add synthetic APK boundary regressions for launcher ambiguity, disabled/private components, split intent filters, activity aliases, text XML, damaged AXML, and damaged ZIP input. Static and MOCK checks do not establish device behavior or APK installability.

## v0.2.0-preview.1

- Fail requested passive logcat capture on command error or timeout, including intentional crash injection; missing anomaly evidence cannot count as a clean step.
- Scaffold acceptance: explicitly relaunch after force-stop, clear stale logcat before relaunch, and attempt/verify airplane-mode flag restoration even after failures. Default `Displayed` evidence is startup-only.
- Reject unresolved manifest booleans, unsupported long-version ordering, private/disabled launcher fallbacks and malformed AXML bounds; bound APK hashing input. Check installed candidate version before downgrade attempts.

- Add pure-Python APK ZIP + `AndroidManifest.xml` inspector (`droid_chaos/apk_manifest.py`) supporting compiled binary AXML (UTF-8/UTF-16 string pools, resource map fallback, typed attribute resolution) and text XML with zip-slip/oversized/corrupt entry rejection and `MAIN`+`LAUNCHER` activity priority resolution.
- Add `python -m droid_chaos scaffold <app.apk> --out <new_scenario.json>` (`droid_chaos/scaffold.py`, `droid_chaos/cli.py`) to deterministically synthesize and schema-validate Scenario v1 chaos-recovery suites (`launch_activity` -> `airgap_enable` -> `assert_airgap` -> `trim_memory` -> `process_kill` -> `launch_activity` -> `logcat_wait`, plus `apk_downgrade_expect_reject` with `--downgrade-apk`), strictly refusing existing `--out` targets (`exit 2`, `E_OUTPUT_EXISTS`).
- Add read-only `droid_chaos_inspect_apk_manifest` tool to optional `server.py` MCP adapter while keeping all file-writing and device-mutating commands excluded.
- Add synthetic binary AXML and `scaffold` end-to-end tests (`tests/test_scaffold.py`) and updated MCP contract assertions (`tests/test_mcp_contract.py`).

## v0.1.0-preview.1 - 2026-11-30

Initial open-source preview baseline for `droid-chaos`.

- Add strict JSON v1 scenario loader and validator (`droid_chaos/scenario.py`) with bounded input size (1 MiB), depth (32), step count (64), strict UTF-8 without BOM, duplicate-key and non-finite rejection, Android package/activity validation, and 9 explicit actions (`airgap_enable`, `airgap_disable`, `assert_airgap`, `process_kill`, `trim_memory`, `apk_upgrade`, `apk_downgrade_expect_reject`, `launch_activity`, `logcat_wait`).
- Add decoupled `AdbTransport` protocol (`droid_chaos/transport.py`) separating `SubprocessAdbTransport` (`shell=False`, explicit timeouts, safe serial/APK validation, `execution_mode="real_adb"`) from `MockAdbTransport` (deterministic virtual clock, `execution_mode="mock_simulation"`).
- Add deterministic scenario executor (`droid_chaos/runner.py`) capturing per-step latency, command exit status, airgap isolation via `settings get global airplane_mode_on` and `dumpsys connectivity`, package-scoped Crash/ANR/LMK detection in logcat, APK upgrade/downgrade-rejection diagnostics, and disruption-to-recovery timing.
- Add static report generator (`droid_chaos/report.py`) producing `report.json` and CSP-hardened, zero-script `report.html` inside a new `--out` directory (refusing existing directories with exit `2`) and prominently displaying `MOCK SIMULATION — NOT REAL DEVICE PROOF` for mock runs.
- Add Python 3.11+ standard-library CLI (`python -m droid_chaos validate|run`) with stable exit codes (`0` pass, `1` assertion fail, `2` operational/schema/ADB/output error).
- Add optional, decoupled read-only MCP stdio adapter (`server.py`, `requirements-mcp.txt` pinning `mcp==2.3.0`, `SKILL.md`) exposing only `droid_chaos_validate_scenario`.
- Add synthetic examples (`examples/upgrade-and-airgap.json`, `examples/mock-device-pass.json`, `examples/mock-device-fail.json`), design specification (`docs/design/contract.md`), hero architecture SVG (`docs/assets/droid-chaos-demo.svg`), and bilingual documentation.
