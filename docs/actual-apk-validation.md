# Actual APK static cross-check (2026-12-01)

Two existing Gradle debug APK outputs were checked against Android SDK Build Tools
35.0.0 `aapt2 dump badging`. Both matched on package, launchable activity,
versionCode, versionName and minSdk. Both generated scenarios passed validation
and a synthetic mock run. No parser mismatch was reproduced; no runtime code was
changed. This is a two-sample compatibility observation, not general APK coverage.

One sample is the public [AI Ticket Regression demo](https://github.com/LeeJUNhao791/ai-app-regression),
source checkout `939b18e63226990d6aa27056b84cfba2522e6123`, Android debug output.
Its manifest yielded package `io.github.leejunhao791.aiappregression`, launcher
`io.github.leejunhao791.aiappregression.MainActivity`, versionCode `1`, versionName
`1.0`, minSdk `24`. Gradle's adjacent `output-metadata.json` also agreed on package,
version and minimum SDK. The checkout identifies the reproduction source, not a
claim that this pre-existing binary was rebuilt from that exact commit during
this check. The second sample's binary and identifying metadata remain local.
Neither APK is committed here. Raw tool output, artifact paths and SHA-256 values
are retained in local validation evidence only.

These were actual Gradle APK outputs with compiled manifests, not the hand-built
AXML fixtures in the unit tests. Scenarios were executed exclusively through
`MockAdbTransport`: **MOCK SIMULATION — NOT REAL DEVICE PROOF**. No ADB command,
installation, device launch, radio change, recovery observation, or downgrade
attempt occurred. A synthetic success marker says nothing about application
recovery. No downgrade pair was checked.

## Reproduce with your own APK

Use Python 3.11+, an already installed SDK `aapt2`, and a Gradle-built APK with a
launcher. Alternatively, build the public demo above using its Android Gradle
wrapper (`gradlew.bat :app:assembleDebug` from its `android` directory; requires
its Android/Java build environment). Keep private APKs and generated metadata
outside the repository. From the droid-chaos checkout in PowerShell:

```powershell
$apk = 'C:/local-input/app-debug.apk'
$aapt = 'C:/Android/Sdk/build-tools/35.0.0/aapt2.exe'
# Pick a NEW output directory each time; scaffold/run never overwrite outputs.
$evidence = 'C:/local-evidence/apk-check-01'
New-Item -ItemType Directory $evidence -ErrorAction Stop | Out-Null
Get-FileHash -Algorithm SHA256 $apk
& $aapt dump badging $apk | Set-Content -Encoding utf8 "$evidence/aapt2.txt"
python -c "import json,sys; from droid_chaos.apk_manifest import inspect_apk_manifest; print(json.dumps(inspect_apk_manifest(sys.argv[1]).to_dict(),indent=2))" $apk
python -m droid_chaos scaffold $apk --out "$evidence/scenario.json" --recovery-marker SYNTHETIC_READY
python -m droid_chaos validate "$evidence/scenario.json"
```

Compare inspector `package`, `launcher_activity`, `version_code`, `version_name`,
`min_sdk` with badging `package.name`, `launchable-activity.name`, `versionCode`,
`versionName`, `minSdkVersion` (older tools may label this `sdkVersion`). Compare
full activity names, not the shortened `.MainActivity` used in a scenario.
Stop and retain both outputs if any field differs. Inspect Gradle's adjacent
`output-metadata.json` to identify the variant and confirm artifact origin;
ZIP membership alone cannot prove Gradle provenance.

For an intentionally synthetic simulation, adapt the existing mock fixture's
responses to the generated seven-step scenario. The initial airplane-mode read,
post-enable assertion and cleanup read are `0`, `1`, `0`, respectively:

```powershell
@'
import json, pathlib, sys
fixture = json.loads(pathlib.Path('examples/mock-device-pass.json').read_text())
for rule in fixture['command_rules']:
    if rule.get('match_args') == ['shell', 'settings', 'get', 'global', 'airplane_mode_on']:
        rule['responses'] = [dict(returncode=0, stdout=v, stderr='', latency_ms=10) for v in ['0', '1', '0']]
    if rule.get('match_prefix') == ['shell', 'logcat', '-d', '-v', 'time']:
        rule['responses'] = [dict(returncode=0, stdout='SYNTHETIC_READY', stderr='', latency_ms=10)]
pathlib.Path(sys.argv[1]).write_text(json.dumps(fixture), encoding='utf-8')
'@ | python - "$evidence/synthetic-mock.json"
python -m droid_chaos run "$evidence/scenario.json" --mock-fixture "$evidence/synthetic-mock.json" --out "$evidence/mock-report"
python -c "import json,pathlib,sys; r=json.loads(pathlib.Path(sys.argv[1]).read_text()); assert r['status']=='passed' and r['execution_mode']=='mock_simulation' and r['is_real_device_evidence'] is False" "$evidence/mock-report/report.json"
```

The copied fixture still contains example-app launch text and unused upgrade
rules; these are synthetic canned responses, not observations of the input APK.
This exercise checks scenario generation, validation and mock report plumbing.
Device behavior requires a separately authorized real-device test.
