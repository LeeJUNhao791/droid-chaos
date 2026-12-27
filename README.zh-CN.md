# droid-chaos

[English](README.md) · [简体中文](README.zh-CN.md)

[![CI](https://github.com/LeeJUNhao791/droid-chaos/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/LeeJUNhao791/droid-chaos/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/LeeJUNhao791/droid-chaos)](https://github.com/LeeJUNhao791/droid-chaos/releases/latest)
[![MIT License](https://img.shields.io/badge/license-MIT-green)](LICENSE)

基于 Python 3.11+ 标准库构建的确定性 Android 混沌注入、断网隔离（Airgap）、APK 升级与降级拒绝校验、以及 Logcat 恢复时延验证工具。

![droid-chaos 流程概览：严格场景校验、真机 ADB 与离线模拟边界、11 步混沌与升级时间线、以及防覆盖报告输出](docs/assets/droid-chaos-demo.svg)

![droid-chaos 15 秒离线命令行演示：覆盖场景校验、合成夹具 PASS/FAIL 模拟、防覆盖保护与租约封装冒烟检查](docs/assets/droid-chaos-demo.gif)

*15 秒终端回放由内置合成夹具上的真实离线命令行执行结果渲染生成（`mock_simulation`，`is_real_device_evidence: false`；非真机录屏）。完整脱敏逐字记录见 [droid-chaos-demo-transcript.txt](docs/assets/droid-chaos-demo-transcript.txt)。*

## 快速开始

核心命令行与单元测试**完全仅依赖 Python 3.11+ 标准库**，无需安装第三方包。真机执行模式需要在 `PATH` 中提供 Android `adb`（或通过 `--adb` 指定）。

从[最新 Release](https://github.com/LeeJUNhao791/droid-chaos/releases/latest)下载附带的源码 ZIP 和 `SHA256SUMS`，核对 SHA-256 后解压，在包含本 README 的 `droid-chaos` 目录打开终端。以下命令均在该目录执行，无需安装项目包。

```sh
# 1. 从本地 APK 自动生成合法的 Scenario v1 场景文件（纯标准库解析，无需 aapt2 或真机）
python -m droid_chaos scaffold path/to/app-release.apk --out my-scenario.json --downgrade-apk path/to/app-old.apk

# 2. 严格校验 JSON v1 场景（不连接设备，不写任何文件）
python -m droid_chaos validate examples/upgrade-and-airgap.json

# 3. 运行离线确定性模拟（合成通过夹具 -> 退出码 0）
python -c "from pathlib import Path; Path('reports').mkdir(exist_ok=True)"
python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-pass.json --out reports/mock-pass-01

# 4. 运行离线确定性模拟（合成断网泄漏夹具 -> 退出码 1）
python -m droid_chaos run examples/upgrade-and-airgap.json --mock-fixture examples/mock-device-fail.json --out reports/mock-fail-01

# 5. 运行标准库单元测试套件
python -m unittest discover -s tests -v
```

步骤 2–5 无需 APK 或 Android 工具。步骤 1 需要自己的本地 APK；只有一个 APK 时省略 `--downgrade-apk`。以上所有 `run` 命令均显式选择模拟模式。重复执行时请改用 `mock-pass-02` 等新输出名称。

`scaffold` 子命令使用纯 Python 安全解析 `.apk` 压缩包内的二进制 AXML（`AndroidManifest.xml`），提取 `package`、`versionCode`、`versionName`、SDK 版本、`MAIN`+`LAUNCHER` 启动 Activity、导出组件及声明权限，并确定性地合成包含 `launch_activity` -> `airgap_enable` -> `assert_airgap` -> `trim_memory` (`RUNNING_CRITICAL`) -> `process_kill` -> `launch_activity` -> `logcat_wait` 的 Scenario v1 JSON 文件（传入较低版本的 `--downgrade-apk` 时还会自动前置 `apk_downgrade_expect_reject` 降级拦截检查）。支持可选参数 `--recovery-marker <text>` 与 `--max-recovery-ms <int>`。

候选 APK 必须已安装。生成的场景在强制停止后先清空 logcat，再显式重启；默认 `Displayed` 标记只检查启动，不代表业务恢复。业务恢复应通过 `--recovery-marker` 指定应用自己的日志标记。运行器在成功或失败后都会尝试恢复原始飞行模式开关，并报告恢复失败；不会恢复各无线开关、应用数据和进程状态。设备使用前请阅读[脚手架边界说明](docs/design/contract.md#8-apk-scaffold-boundaries)。

脚手架要求存在唯一启用且导出的 `MAIN`+`LAUNCHER` Activity；没有该类入口时，允许唯一的 `MAIN`+`LEANBACK_LAUNCHER` 电视入口。缺少入口或同类入口有多个时返回 `E_SCHEMA`，不生成场景。请查看 Activity 清单，手工编写指定 `package_name` 和 `activity` 的 Scenario v1，再执行 `validate`；不会自动选择任意导出页面。

多入口 APK 可通过以下只读命令查看清单，不必先选择启动入口：

```sh
python -c "import json,sys; from droid_chaos.apk_manifest import inspect_apk_manifest; print(json.dumps(inspect_apk_manifest(sys.argv[1]).to_dict(),indent=2))" path/to/app.apk
```

手工处理时，将 `examples/upgrade-and-airgap.json` 复制为新文件，根据清单设置 `package_name` 和 `activity`，逐步检查动作。步骤内的 `activity` 会覆盖顶层值，存在时也要修改；不需要升级或降级时删除对应步骤，并将示例恢复标记替换为自己的标记。保存为无 BOM 的 UTF-8 后执行 `validate`。合成模拟还需按[模拟示例](docs/actual-apk-validation.md#reproduce-with-your-own-apk)调整夹具响应；原示例夹具不代表你的应用实际行为。

`--out` 目标路径（`run` 对应目录、`scaffold` 对应文件）**必须尚不存在**（即使空目录或已有文件也会被拒绝，返回退出码 `2` 与 `E_OUTPUT_EXISTS`），且其父目录必须存在。每次 `run` 会在新目录中生成可复现的 `report.json` 与零脚本静态自包含 `report.html`。

### 单独执行真机测试

以下命令会改变设备状态。仅在确实需要真机或模拟器测试、已检查场景及上述脚手架边界时使用：

```sh
python -m droid_chaos run path/to/your-scenario.json --serial emulator-5554 --out reports/device-run-01
```

## 设备互斥租约与崩溃安全封装（`lease`）

当多个 Agent 或 CI 任务共享同一台真机或模拟器时，`lease` 通过操作系统文件锁（Windows 使用 `msvcrt.locking`，POSIX 使用 `fcntl.flock`）与带 TTL 的租约元数据 JSON 实现按设备序列号的互斥调度：

```sh
# 申请 / 释放独占设备租约
python -m droid_chaos lease acquire --serial emulator-5554 --ttl 60 --wait-timeout 10 --agent-id ci-worker-1
python -m droid_chaos lease release --serial emulator-5554 --agent-id ci-worker-1

# 离线封装冒烟检查；此子命令不接触设备
python -B -m droid_chaos lease exec --serial mock-pixel-8-api34 --mock-fixture examples/mock-device-pass.json --session-id wrapper-smoke --out reports/lease-smoke -- python -B -c "print('lease child')"
```

- **争用与过期接管：** `--wait-timeout` 超时后返回 `E_DEVICE_BUSY`（退出码 `5`）。`lease exec` 在执行和清理全过程持有独立系统锁，即使元数据到期或系统时钟变化，也不能被同 Agent 重入或无 token 释放。进程/系统锁退出后，过期元数据才可被原子接管。所有调用者须共享 `--lock-dir`；它只协调同一宿主机，不是多主机分布式锁。
- 普通持有者释放时，可等待最多 2 秒，让其他申请者完成临时检查。执行租约的无 token 系统锁检查保持立即返回；初次读取的元数据只决定重试时间，释放权限仍在持有两把锁后重新核对。
- **崩溃安全清理（`--restore-airgap`）：** 读取初始全局飞行模式标志，在 `finally` 中尝试恢复；初始状态不可用时不启动子命令，也不猜测原状态。采集/恢复/释放错误保留在 `cleanup` 中，并让原本成功的命令变为失败。设备丢失或宿主进程被终止时，`finally` 无法保证恢复。
- **16 KB / JNI 崩溃墓碑捕获（`--capture-crash`）：** 执行 `adb -s <serial> logcat -d -b crash`，提取 `SIGSEGV`、`SIGABRT`、`dlopen failed` 及 `16 KB` / `ELF` 对齐加载错误（指定 `--package` 时按包名归因），并输出 `lease-report.json` 与零脚本 CSP 加固的 `lease-report.html`。

## 持续会话封装

`lease exec --duration-seconds 300` 开启预算检查：要求有限的 `--cmd-timeout >= 300`，并且 `--ttl >= cmd-timeout + 75` 秒。75 秒覆盖有界的初始状态探测、崩溃采集、恢复操作与释放余量，是预算预留，不保证失联设备一定能清理。命令超时终止直接子进程，不管理任意孙进程。原 Scenario v1 保持不变。

`--session-id` 为 1–128 个 ASCII 字母/数字/`._-`，以字母或数字开头；它写入租约元数据、执行失败与清理结果，并通过 `DROID_CHAOS_SESSION_ID` 传给子命令。EdgeEval 继承同一 ID，拒绝冲突的显式 ID。租约的命令/清理结果与结果卡的测量覆盖和质量判断分开。保留的崩溃日志可能有旧记录，共享 ID 本身不证明崩溃属于本次会话。

**未来真机步骤，仅在明确获得手动启动授权后执行。** 先准备实际回环端点/ADB 转发，替换 `SERIAL`、`MODEL`、`QUANT`，并选择新输出名称。下面从 droid-chaos 根目录开始，假设两仓库为同级目录；同时设置两个模块路径，使外层封装在其他工作目录也可运行。Windows PowerShell：

```powershell
$droidRoot = (Resolve-Path .).Path
$edgeRoot = (Resolve-Path ../edgeeval-bench).Path
$env:PYTHONPATH = "$droidRoot$([IO.Path]::PathSeparator)$edgeRoot"
New-Item -ItemType Directory -Path ../soak-reports -Force | Out-Null
$reportRoot = (Resolve-Path ../soak-reports).Path
python -B -m droid_chaos lease exec --serial SERIAL --package com.example.edgeeval --duration-seconds 300 --cmd-timeout 375 --ttl 450 --session-id physical-soak-001 --restore-airgap --capture-crash --out "$reportRoot/lease-001" -- python -B -m edgeeval device-probe --endpoint http://127.0.0.1:8080/v1/chat/completions --suite "$edgeRoot/examples/tool_call_suite.json" --adb SERIAL --package com.example.edgeeval --model MODEL --quant QUANT --duration-seconds 300 --timeout-seconds 30 --run-id physical-soak-001 --out "$reportRoot/probe-001"
```

375 秒子命令预算为 300 秒目标、进行中的请求与有界采样留出余量，仍须检查实际耗时、超出时长与超时结果，以及两窗口的 null/状态/计数。ADB 遥测不证明推理在手机上。本轮软件阶段不执行真机热测试，也未实现有界 mmap 压力应用；`trim_memory`、force-stop 与 PID 消失都不构成 OOM 证据。

## Scenario v1 与支持的 9 类动作

场景文件遵循 [docs/design/contract.md](docs/design/contract.md) 定义的严格有界 JSON v1 规范（无 BOM 的 UTF-8、`<= 1 MiB`、最大容器深度 `32`、`1..64` 个步骤、拒绝重复键与 `NaN`/`Infinity`、未知字段一律以 `E_SCHEMA` 拒绝）。

| 动作 (`action`) | 用途 | 核心校验逻辑 |
| --- | --- | --- |
| `apk_upgrade` | 安装候选 APK（`install [-r] [-t]`） | 校验退出码 `0`、`"Success"` 输出、可选 `versionCode` 校验及 `INSTALL_FAILED_*` 诊断 |
| `apk_downgrade_expect_reject` | 尝试降级安装旧版 APK（`install -r`） | 若意外允许降级或报错码不符则失败；可选校验版本号未被降级 |
| `launch_activity` | 启动目标 Activity（`am start [-W] [-S] -n`） | 校验 `"Status: ok"`、可选 `max_launch_ms` 上限及 logcat 异常扫描 |
| `airgap_enable` | 开启飞行模式（`cmd connectivity` / `settings put`） | 记录命令退出状态及可选稳定等待 `settle_ms` |
| `airgap_disable` | 关闭飞行模式 | 记录命令退出状态及可选稳定等待 `settle_ms` |
| `assert_airgap` | 探测 `settings get global airplane_mode_on` 与 `dumpsys connectivity` | 若飞行模式未生效或仍存在 `CONNECTED`/`VALIDATED` 网络传输，判定 `airgap_leak_active_network` |
| `trim_memory` | 下发 `am send-trim-memory <pkg> <level>` | 校验标准 `ComponentCallbacks2` 级别并检查 logcat 异常 |
| `process_kill` | 终止应用进程（`am force-stop` / `am kill` / `am crash`） | 校验命令执行结果并可选扫描 logcat |
| `logcat_wait` | 轮询 `logcat -d -v time` 等待恢复日志 | 支持子串/正则匹配与 `max_recovery_ms` 约束，发现 Crash/ANR/LMK 立即失败 |

## 退出码与稳定错误码

| 退出码 | 含义 | 输出 |
| --- | --- | --- |
| `0` | `validate` 通过，或所有混沌步骤与恢复预算均通过 | `stdout` 输出 JSON 摘要 |
| `1` | 混沌、断网隔离、升级/降级、logcat 异常或恢复时延断言失败 | `stdout` 输出 JSON 摘要，并写出 `report.json` 与 `report.html` |
| `2` | 参数错误、JSON/Schema/限制超限、缺少 `adb`、设备离线、APK 缺失或 `--out` 已存在 | `stderr` 输出 JSON `{"error": {"code", "message", "location"}}` |
| `5` | 设备租约被占用（`E_DEVICE_BUSY`）且 `--wait-timeout` 超时，或尝试释放他人持有的活跃租约 | `stderr` 输出 JSON `{"error": {"code": "E_DEVICE_BUSY", ...}}` |

稳定错误码：`E_ARGUMENT`、`E_JSON`、`E_LIMIT`、`E_SCHEMA`、`E_IO`、`E_OUTPUT_EXISTS`、`E_ADB_MISSING`、`E_ADB_UNAVAILABLE`、`E_DEVICE_BUSY`。

## 适用范围与证据诚实性

与 SDK `aapt2` 的两份真实样本静态交叉比对及独立模拟边界，见[实际 APK 静态交叉验证与复现指南](docs/actual-apk-validation.md)。

`droid-chaos` 通过 `execution_mode` 严格区分执行证据边界：

- **`mock_simulation`（`MockAdbTransport`）：** 使用虚拟时钟（`timing_source="simulated_clock"`）针对合成夹具（`examples/mock-device-pass.json`、`examples/mock-device-fail.json`）离线运行。报告中 `"is_real_device_evidence"` 恒为 `false`，且 `report.html` 顶部会醒目展示 **`MOCK SIMULATION — NOT REAL DEVICE PROOF`** 横幅。**模拟运行绝不能作为真机表现证明。**
- **`real_adb`（`SubprocessAdbTransport`）：** 使用 `shell=False` 和显式超时向已连接的真机或模拟器下发 `adb -s <serial>` 命令（`timing_source="wall_clock"`）。工具仅检验观测到的 ADB 输出、网络状态转储与有限窗口 logcat，不代替硬件射频隔离认证或线上发布准出结论。

## 可选只读 MCP 适配器

仓库提供可选的本地 stdio MCP 服务（`server.py`），供 Agent 工作流调用（详见 [SKILL.md](SKILL.md)）。仅启用 MCP 服务时需要安装 `requirements-mcp.txt`（`mcp==2.3.0`）：

```sh
python -m pip install -r requirements-mcp.txt
python -B server.py
```

出于安全隔离，`server.py` **仅**暴露只读工具 `droid_chaos_validate_scenario` 与 `droid_chaos_inspect_apk_manifest`（`read_only_hint=true`、`destructive_hint=false`、`open_world_hint=false`）。写文件的 `scaffold` 以及设备控制、开关飞行模式、杀进程和安装 APK 等变更动作均刻意不开放给 MCP。

## 参与贡献与许可证

详见 [CONTRIBUTING.md](CONTRIBUTING.md)、[CODE_OF_CONDUCT.md](CODE_OF_CONDUCT.md)、[SECURITY.md](SECURITY.md)、[CHANGELOG.md](CHANGELOG.md) 与 [docs/design/contract.md](docs/design/contract.md)。本项目基于 [MIT 许可证](LICENSE)开源。
