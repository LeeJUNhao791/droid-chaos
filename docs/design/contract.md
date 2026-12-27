# droid-chaos v1 Design & Contract Specification

Status: v1 contract (baseline from `v0.1.0-preview.1`, sustained lease exec stabilized in `v0.4.0`).

## 1. Core Guarantees & Evidence Honesty

- **Standard-library core:** `droid_chaos/` requires only Python 3.11+ standard library modules.
- **Explicit transport separation:**
  - `SubprocessAdbTransport` records `"execution_mode": "real_adb"`, `"timing_source": "wall_clock"`, and `"is_real_device_evidence": true`.
  - `MockAdbTransport` records `"execution_mode": "mock_simulation"`, `"timing_source": "simulated_clock"`, and `"is_real_device_evidence": false`.
  - Mock runs always emit `"MOCK SIMULATION — NOT REAL DEVICE PROOF"` in `report.json` (`honesty_banner`) and as a prominent alert banner in `report.html`.
- **No-overwrite output rule:** `--out <new_dir>` MUST NOT already exist (including empty directories or symlinks) and its parent directory MUST exist. Reports are rendered in memory before exclusively creating `<new_dir>` and opening `report.json` and `report.html` with `open(..., "x")`.
- **Safe ADB subprocess invocation:** `SubprocessAdbTransport` always passes explicit argument tuples with `shell=False` and `stdin=subprocess.DEVNULL`, validates device serials and APK paths against leading-dash flag injection and NUL bytes, and enforces explicit per-command timeouts.

## 2. Input Limits & Strict JSON Profile

All scenario and mock-fixture JSON files are read once up to `MAX_FILE_BYTES + 1` bytes (`1,048,576` bytes = 1 MiB) and hashed via SHA-256 on the exact byte snapshot parsed:

| Limit / Rule | Value / Behavior | Error Code |
| --- | --- | --- |
| Max file size | `1,048,576` bytes (1 MiB) | `E_LIMIT` |
| Encoding | Strict UTF-8 without BOM (`\xef\xbb\xbf` rejected) | `E_JSON` |
| Max JSON container depth | `32` levels (root = 1) | `E_LIMIT` |
| Duplicate object keys | Rejected at every depth | `E_JSON` |
| Non-finite constants | `NaN`, `Infinity`, `-Infinity` rejected | `E_JSON` |
| Number token / profile | `<= 64` ASCII chars, `<= 37` Decimal digits, exponent in `[-18, 18]`, `abs <= 10^18` | `E_LIMIT` |
| Max steps per scenario | `1..64` | `E_SCHEMA` / `E_LIMIT` |
| Identifiers (`scenario_id`, `step_id`, `serial`) | `[A-Za-z0-9][A-Za-z0-9._-]{0,127}` (serial also allows `:`, cannot start with `-`) | `E_SCHEMA` / `E_ARGUMENT` |
| Unknown fields | Rejected at every schema object level | `E_SCHEMA` |

## 3. Scenario JSON v1 Schema

Top-level object:
- Required:
  - `schema_version`: exact integer token `1` (rejects `1.0`, `true`, `"1"`)
  - `scenario_id`: ASCII identifier (`1..128` chars)
  - `package_name`: Android package identifier (`[A-Za-z][A-Za-z0-9_]*` with at least two dot-separated segments, max `255` chars)
  - `steps`: non-empty list (`1..64` step objects)
- Optional:
  - `description`: non-blank string (`<= 512` chars)
  - `activity`: default Android activity component (e.g., `.UpgradeActivity` or `pkg/.UpgradeActivity`; any `pkg/` prefix MUST equal `package_name`)
  - `recovery_budget_ms`: integer in `[1, 600000]`
  - `restore_airplane_mode`: boolean (default `false`); snapshot before steps, attempt restoration in `finally`, verify the global flag, and fail the report if restoration fails. Does not restore individual radios, app data or process state.

Every step accepts common fields:
- Required: `action`
- Optional: `step_id` (unique across scenario; defaults to `step-01`, `step-02`, ...), `description` (`<= 512` chars), `timeout_ms` (integer in `[100, 300000]`).

### Supported Actions (9 explicit types)

| Action | Required Fields | Optional Fields (Defaults) | ADB Commands & Failure Criteria |
| --- | --- | --- | --- |
| `airgap_enable` | — | `settle_ms` (`0`, `0..30000`), `timeout_ms` (`15000`) | Runs `shell cmd connectivity airplane-mode enable`; on non-zero exit falls back to `shell settings put global airplane_mode_on 1` + `am broadcast -a android.intent.action.AIRPLANE_MODE --ez state true`. Fails on timeout or toggle failure. |
| `airgap_disable` | — | `settle_ms` (`0`, `0..30000`), `timeout_ms` (`15000`) | Symmetric disable (`disable` / `0` / `false`). Fails on timeout or toggle failure. |
| `assert_airgap` | — | `expected` (`"enabled"` \| `"disabled"`, `"enabled"`), `require_validated_network` (`false`), `timeout_ms` (`15000`) | Queries `shell settings get global airplane_mode_on` AND `shell dumpsys connectivity`. When `"enabled"`, fails (`airgap_leak_active_network` or `airplane_mode_not_enabled`) unless `airplane_mode_on == "1"`, active default network is `none`/absent, and zero `CONNECTED`/`VALIDATED` transports appear. |
| `process_kill` | — | `method` (`"am_force_stop"` \| `"am_kill"` \| `"am_crash"`, `"am_force_stop"`), `capture_logcat` (`true`), `timeout_ms` (`15000`) | Runs `shell am force-stop\|kill\|crash <pkg>`. If `capture_logcat=true`, scans `logcat -d -t 200` (for non-`am_crash` methods, fails on crash/ANR/LMK). |
| `trim_memory` | — | `level` (`RUNNING_MODERATE`, `RUNNING_LOW`, `RUNNING_CRITICAL`, `UI_HIDDEN`, `BACKGROUND`, `MODERATE`, `COMPLETE`; `"RUNNING_CRITICAL"`), `capture_logcat` (`true`), `timeout_ms` (`15000`) | Runs `shell am send-trim-memory <pkg> <level>`. Scans `logcat -d -t 200` when `capture_logcat=true`. |
| `apk_upgrade` | `apk_path` | `expected_version_code` (`1..2147483647`), `allow_test` (`false`), `replace` (`true`), `capture_logcat` (`true`), `timeout_ms` (`120000`) | Runs `install [-r] [-t] <apk>`. Requires exit `0` AND `"Success"` line; checks `dumpsys package <pkg>` `versionCode` if configured. Classifies `INSTALL_FAILED_*` on failure. |
| `apk_downgrade_expect_reject` | `apk_path` | `expected_error_code` (`"INSTALL_FAILED_VERSION_DOWNGRADE"`), `expected_version_code`, `allow_test` (`false`), `timeout_ms` (`120000`) | Runs `install -r [-t] <apk>`. **Fails** if install succeeds (`downgrade_unexpectedly_allowed`) or fails with a different install code (`unexpected_downgrade_error_code`). Checks installed `versionCode` before installation and again after rejection if `expected_version_code` is given. |
| `launch_activity` | — (uses top-level `activity` if omitted) | `activity`, `wait_for_launch` (`true`), `force_stop_first` (`false`), `clear_logcat_before` (`false`; runs `logcat -c` before launch, fails if clearing fails), `max_launch_ms` (`1..300000`), `capture_logcat` (`true`), `timeout_ms` (`30000`) | Runs `shell am start [-W] [-S] -n <component>`. Requires `"Status: ok"` when `-W` is used, checks `TotalTime`/`WaitTime <= max_launch_ms`, and inspects `logcat -d -t 200`. |
| `logcat_wait` | `pattern` | `match_mode` (`"substring"` \| `"regex"`, `"substring"`), `poll_interval_ms` (`250`, `50..10000`), `max_recovery_ms`, `fail_on_crash` (`true`), `fail_on_anr` (`true`), `fail_on_lmk` (`true`), `tag_filter`, `timeout_ms` (`30000`) | Polls `shell logcat -d -v time [-s <tag_filter>]`. Scans every poll for package-scoped Crash (`FATAL EXCEPTION` / `Fatal signal` / `Force finishing activity`), ANR (`ANR in <pkg>` / `Input dispatching timed out`), and LMK/OOM (`lowmemorykiller` / `lmkd` / `am_kill` / `OutOfMemoryError`). Fails on anomaly, timeout, or `wait_elapsed_ms > max_recovery_ms`. |

## 4. Recovery Timing Semantics

- Disruption window starts at `start_ms` of the first executed step in `{airgap_enable, process_kill, trim_memory}`.
- Recovery completes at `end_ms` of the last passing step in `{launch_activity, logcat_wait}` after disruption began.
- When no steps fail, `summary.recovery_timing_ms = recovery_end_ms - disruption_start_ms`. If `recovery_budget_ms` is configured and `recovery_timing_ms > recovery_budget_ms`, the overall scenario fails (`exit_code = 1`, `failure_reason = "recovery_budget_exceeded"`).

## 5. Mock Fixture Schema v1 (`MockAdbTransport`)

- Required: `schema_version: 1`, `fixture_kind: "synthetic_mock_device"`, `serial`, `command_rules` (`<= 256` entries).
- Optional: `description`, `device_state` (default `"device"`), `default_response` (`returncode`, `stdout`, `stderr`, optional `latency_ms`, `timed_out`).
- Rule matching priority: exact `match_args` first, then longest `match_prefix`, then `default_response`.
- Virtual clock advances deterministically by each simulated command's `latency_ms` (or `timeout_ms` when timed out) and `advance_ms()` during polling waits.

## 6. CLI Exit Codes & Stable Error Codes

| Exit Code | Meaning | Output Stream |
| --- | --- | --- |
| `0` | Scenario validated (`validate`) or all steps + recovery budget passed (`run`) | JSON summary on `stdout` |
| `1` | Chaos, airgap, upgrade/downgrade, logcat anomaly, or recovery-latency assertion failed (`run`) | JSON summary on `stdout`; `report.json` + `report.html` written |
| `2` | Invalid arguments, JSON/schema/limit violation, missing `adb`, unavailable device, missing APK, or existing `--out` | JSON `{"error": {"code", "message", "location"}}` on `stderr` |

Stable error codes: `E_ARGUMENT`, `E_JSON`, `E_LIMIT`, `E_SCHEMA`, `E_IO`, `E_OUTPUT_EXISTS`, `E_ADB_MISSING`, `E_ADB_UNAVAILABLE`, `E_ADB_STATE`.

## 7. Optional Read-Only MCP Boundary (`server.py`)

- `server.py` is strictly decoupled from core execution and requires `mcp==2.3.0` (`requirements-mcp.txt`) only when launching the stdio MCP server.
- Exposes `droid_chaos_validate_scenario(scenario_path: str)` and `droid_chaos_inspect_apk_manifest(apk_path: str)` annotated `read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False`.
- Chaos mutation actions (`run`, `airgap_enable`, `process_kill`, `trim_memory`, `apk_upgrade`) are deliberately excluded from MCP so unguarded agents cannot alter devices over MCP.

## 8. APK Scaffold Boundaries

`scaffold` reads only the manifest; it does not validate installability, signing, split dependencies or runtime component overrides. APK files are limited to 512 MiB, manifests to 2 MiB, and ZIP entries to 100,000. Unresolved explicit booleans, invalid AXML attribute names and nonzero/unresolved `versionCodeMajor` fail closed; resource-table values are not resolved. Permission-protected components still require device-specific authorization.

Launcher selection considers only enabled exported activities and aliases with `MAIN` and `LAUNCHER` in the same intent filter. If none match, it considers `MAIN` and `LEANBACK_LAUNCHER` in the same filter. Exactly one candidate must match the preferred category; multiple candidates are not resolved by manifest order. `DEFAULT`, MAIN-only and arbitrary exported activities are not launchers. For absent or ambiguous launchers, scaffold exits `2` with `E_SCHEMA` and creates no scenario; read-only inspection returns `launcher_activity: null`, with `launcher_resolution: "ambiguous"` for multiple candidates (otherwise `null`), and retains the activity inventory. Inspect that inventory, choose the intended target, manually author a Scenario v1 with explicit `package_name` and `activity`, and run `python -m droid_chaos validate <scenario.json>` before device use. Validation checks the scenario schema, not device launchability.

The candidate APK must already be installed. Optional downgrade testing requires the expected installed version before attempting installation; signing/policy rejection may differ from `INSTALL_FAILED_VERSION_DOWNGRADE`. An unexpectedly successful downgrade is a failure and is not rolled back.

Generated scenarios explicitly relaunch after force-stop, clearing logcat first to exclude stale markers. Clearing discards existing device logs. The default `Displayed <package>/` marker checks startup only; an explicit `--recovery-marker` adds the caller's app-specific assertion, not inferred business correctness. Generic hand-authored `logcat_wait` steps still read the retained log buffer unless their scenario establishes a fresh boundary.

Generated scenarios enable `restore_airplane_mode`; restoration status and commands are recorded under `cleanup` and summarized in report limitations. It verifies only the global airplane flag, not connectivity restoration. Process state, data, installation changes, and individual radio settings are not restored. Terminated host processes or lost devices can prevent cleanup.

## 9. Sustained lease exec (v0.4.0)

`lease exec --duration-seconds N` opts into a finite `(0,3600]` duration declaration. It requires a finite positive `--cmd-timeout >= N` and `--ttl >= cmd-timeout + 75s`. All numeric entry points reject booleans, NaN and infinities. The reserve includes the initial airplane-state probe (up to 10s), crash capture (15s), restoration fallback commands (up to 45s) and release overhead. This is budgeting, not a guarantee of cleanup on an unavailable device. The wrapper bounds the direct child and does not manage arbitrary descendant processes.

Acquisition atomically checks metadata while holding per-serial OS locks. `lease exec` retains a separate OS execution guard until capture/restoration/release finish. Metadata expiry or wall-clock changes cannot allow takeover while that guard is held; same-agent reentry and tokenless release are also excluded. Waiting for a prior holder releases temporary guards so that holder can release normally. After a process exits, the OS releases its guard, while surviving unexpired metadata remains TTL-bounded. Coordination requires a shared lock directory on one host.

Tokenless release uses an initial atomic metadata read only to choose retry timing: execution metadata keeps a nonblocking OS-guard check; ordinary metadata permits a bounded 2-second retry for transient acquisition inspection. The guard-to-metadata lock order stays unchanged, and all authorization/unlink decisions re-read metadata while both locks are held. A stale/forged retry hint cannot bypass an execution guard or ownership-token check.

`--session-id` is an ASCII identifier (1–128 alphanumeric/`._-`, leading alphanumeric), generated or inherited; explicit conflicts with an enclosing session fail. Metadata, report, child `DROID_CHAOS_SESSION_ID`, failures and cleanup retain the same ID. Scenario v1 remains unchanged. A shared ID correlates artifacts, not historical log lines or inference placement.

Initial airplane state is never guessed. If unavailable or its probe raises an operational error, the child is not started and a failure report is retained. Spawn errors likewise retain the error and cleanup evidence. Capture/restoration exceptions cannot skip the release attempt. Cleanup errors are reported separately, preserve an existing child failure code, and turn a zero child code into failure. Reports and zero-script escaped HTML remain create-only. Successful report creation is not evidence of physical cleanup, OOM, thermal acceptance or on-phone inference; the DeviceRealityCard retains its own measurement coverage and unverified placement.
