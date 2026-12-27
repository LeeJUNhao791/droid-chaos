# Changelog

## v0.4.0 - 2026-12-27

- Promote `droid-chaos` (`__version__ = "0.4.0"`) from the `v0.1.0-preview.1`–`v0.4.0-preview.1` preview series to its first stable SemVer release, consolidating the stdlib-only Scenario v1 validator/runner, pure-Python binary AXML APK scaffold/inspector, optional read-only stdio MCP adapter (`server.py`), per-serial OS-locked device leases (`acquire`/`release`/`exec`), crash-safe airgap teardown, 16 KB/JNI crash tombstone capture, opt-in sustained duration budgeting, and shared `--session-id` propagation.
- Add the 15-second offline CLI walkthrough GIF and verbatim sanitized transcript (`docs/assets/droid-chaos-demo.gif`, `docs/assets/droid-chaos-demo-transcript.txt`) executed on bundled synthetic fixtures (`mock_simulation`, `is_real_device_evidence: false`; not physical-device evidence).
- Add repository security policy (`SECURITY.md`), community conduct guidelines (`CODE_OF_CONDUCT.md`, [#7](https://github.com/LeeJUNhao791/droid-chaos/pull/7)), update bilingual README release badges and links to the latest stable release, and align bilingual README documentation parity.

## v0.4.0-preview.1 - 2026-12-07

- Let ordinary holders wait out a temporary acquisition inspection guard when releasing, while preserving fail-fast tokenless checks for execution metadata, bounded retries, native execution exclusion and token validation.
- Add opt-in sustained `lease exec` duration budgeting: require a finite child timeout and TTL covering that timeout plus 75 seconds for initial probing/cleanup. Retain an OS execution guard through teardown, even across metadata expiry/clock changes, without blocking a prior holder's release while waiting.
- Propagate a shared session ID to lease metadata, child environment, execution failures and cleanup. Preserve reports for initial-state/spawn errors and record cleanup failures; unavailable initial airplane state is no longer guessed or treated as a successful restoration.
- Document working source-module commands and a future manual-start physical-device recipe. Software/mock tests are not OOM, physical thermal or device validation.
- Update bilingual source-archive quick-start instructions and manual Scenario v1 target-selection guidance. ([#4](https://github.com/LeeJUNhao791/droid-chaos/pull/4))

## v0.3.0-preview.1 - 2026-12-04

- Add `droid_chaos/lease.py` and `python -m droid_chaos lease acquire|release|exec` CLI subcommands using Python 3.11+ standard library only (`msvcrt.locking` on Windows, `fcntl.flock` on POSIX) with atomic lease metadata JSON, expired TTL takeover, and `E_DEVICE_BUSY` (exit code `5`).
- Add crash-safe airgap/airplane-mode teardown (`--restore-airgap`) via `AdbTransport` and 16 KB / JNI crash tombstone extraction (`--capture-crash` + `--package` running `logcat -d -b crash` to detect `SIGSEGV`, `SIGABRT`, `dlopen failed`, and `16 KB`/`ELF` alignment errors) writing `lease-report.json` and zero-script CSP-hardened `lease-report.html`.
- Add `tests/test_lease.py` covering lock acquisition, busy contention (`E_DEVICE_BUSY`), TTL expiry takeover, `--wait-timeout`, crash-safe teardown on failing/timed-out subprocesses, and mock `logcat -b crash` extraction.
- Document `lease` and `edgeeval-bench device-probe --adb` integration in `README.md` and `README.zh-CN.md`.

## v0.2.0-preview.2 - 2026-12-01

- Refuse scaffold generation when no launcher exists or multiple launchers match the preferred category, with manual Scenario v1 target-selection guidance. Keep single `MAIN`+`LAUNCHER` selection and the `MAIN`+`LEANBACK_LAUNCHER` fallback; do not guess from `DEFAULT`, MAIN-only, or arbitrary exported activities. Read-only inspection returns no selected activity for absent or ambiguous launchers. ([#3](https://github.com/LeeJUNhao791/droid-chaos/pull/3))
- Reject invalid binary AXML attribute names instead of silently dropping attributes such as `exported=false` and generating a scenario for the wrong target. ([#3](https://github.com/LeeJUNhao791/droid-chaos/pull/3))
- Add synthetic APK boundary regressions (`tests/test_apk_boundaries.py`) for launcher ambiguity, disabled/private components, split intent filters, activity aliases, text XML, damaged AXML, and damaged ZIP input. Static and MOCK checks do not establish device behavior or APK installability. ([#3](https://github.com/LeeJUNhao791/droid-chaos/pull/3))
- Document a two-sample static cross-validation of Gradle debug APKs against Android SDK Build Tools 35.0.0 `aapt2 dump badging` (`docs/actual-apk-validation.md`, linked from `README.md`), with PowerShell reproduction steps. Covers static manifest parity and `MockAdbTransport` report plumbing only (`MOCK SIMULATION — NOT REAL DEVICE PROOF`); no real-device ADB runs or downgrade pairs were executed. ([#2](https://github.com/LeeJUNhao791/droid-chaos/pull/2))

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
