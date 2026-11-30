"""Deterministic JSON/HTML report generation and no-overwrite output writer."""

from __future__ import annotations

import html
import json
from pathlib import Path
from typing import Any

from .errors import DroidChaosError, reject

CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


def _esc(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=True, allow_nan=False)
    return html.escape(text, quote=True)


def _fmt_ms(value: Any) -> str:
    if value is None:
        return "N/A"
    return _esc(f"{value} ms")


def render_json(report: dict[str, Any]) -> str:
    """Serialize report deterministically as UTF-8/ASCII JSON."""
    return json.dumps(report, indent=2, ensure_ascii=True, allow_nan=False) + "\n"


def _render_airgap_cell(airgap: dict[str, Any] | None) -> str:
    if not airgap:
        return "<span class='muted'>—</span>"
    flag = airgap.get("airplane_mode_raw", "")
    default_net = airgap.get("active_default_network")
    transports = airgap.get("connected_transports") or []
    isolated = airgap.get("airgap_isolated")
    badge_cls = "pill-ok" if isolated else "pill-warn"
    badge_txt = "isolated" if isolated else "connected/leak"
    parts = [
        f"<span class='pill {badge_cls}'>{_esc(badge_txt)}</span>",
        f"<div class='small'>airplane_mode_on={_esc(flag)}</div>",
        f"<div class='small'>default_net={_esc(default_net if default_net is not None else 'none')}</div>",
    ]
    if transports:
        parts.append(f"<div class='small'>transports={_esc(', '.join(transports))}</div>")
    return "".join(parts)


def _render_anomaly_cell(anomalies: dict[str, Any] | None) -> str:
    if not anomalies:
        return "<span class='muted'>—</span>"
    crashes = anomalies.get("crash_count", 0)
    anrs = anomalies.get("anr_count", 0)
    lmks = anomalies.get("lmk_count", 0)
    total = anomalies.get("total_anomalies", 0)
    cls = "pill-fail" if total > 0 else "pill-ok"
    lines = [
        f"<span class='pill {cls}'>crashes={_esc(str(crashes))} anrs={_esc(str(anrs))} lmks={_esc(str(lmks))}</span>"
    ]
    for label, key in (("Crash", "crashes"), ("ANR", "anrs"), ("LMK", "lmks")):
        for entry in anomalies.get(key, [])[:3]:
            lines.append(f"<div class='code-line'>[{_esc(label)}] {_esc(entry)}</div>")
    return "".join(lines)


def _render_details_cell(step: dict[str, Any]) -> str:
    details = step.get("details") or {}
    parts: list[str] = []
    if "failure_reason" in details:
        parts.append(f"<div class='err-line'>reason: {_esc(details['failure_reason'])}</div>")
    if "install_diagnosis" in details:
        diag = details["install_diagnosis"]
        parts.append(
            f"<div class='small'>install_code={_esc(diag.get('code'))}; "
            f"hint={_esc(diag.get('next_step'))}</div>"
        )
    for key in (
        "component",
        "apk_path",
        "method",
        "level",
        "expected",
        "requested_mode",
        "expected_version_code",
        "observed_version_code",
        "launch_total_time_ms",
        "pattern",
        "matched",
        "matched_line",
        "wait_elapsed_ms",
        "max_recovery_ms",
        "reason",
    ):
        if key in details and details[key] is not None:
            parts.append(f"<div class='small'>{_esc(key)}: {_esc(details[key])}</div>")
    commands = step.get("commands") or []
    if commands:
        cmd_summary = " | ".join(" ".join(cmd["args"]) for cmd in commands[:3])
        if len(commands) > 3:
            cmd_summary += f" (+{len(commands) - 3} more)"
        parts.append(f"<div class='code-line'>{_esc(cmd_summary)}</div>")
    return "".join(parts) if parts else "<span class='muted'>—</span>"


def render_html(report: dict[str, Any]) -> str:
    """Render a self-contained static HTML report with zero scripts or external requests."""
    is_mock = report["execution_mode"] == "mock_simulation"
    scenario = report["scenario"]
    target = report["target"]
    summary = report["summary"]
    anomalies = summary["anomaly_counts"]
    passed = report["status"] == "passed"

    if is_mock:
        banner = (
            "<section class='banner banner-mock' role='alert'>"
            "<h2>MOCK SIMULATION — NOT REAL DEVICE PROOF</h2>"
            "<p>Executed via <code>MockAdbTransport</code> (<code>execution_mode=mock_simulation</code>, "
            "<code>timing_source=simulated_clock</code>). Simulated fixture outputs and latencies "
            "do NOT prove real Android device resilience, airgap isolation, or upgrade behavior.</p>"
            "</section>"
        )
    else:
        banner = (
            "<section class='banner banner-real'>"
            "<h2>REAL ADB RUN — VERIFY TARGET DEVICE &amp; CONDITIONS</h2>"
            f"<p>Executed via <code>SubprocessAdbTransport</code> against ADB target "
            f"<code>{_esc(target['serial'])}</code> (<code>timing_source=wall_clock</code>).</p>"
            "</section>"
        )

    status_badge = (
        "<span class='status-badge status-pass'>PASSED</span>"
        if passed
        else "<span class='status-badge status-fail'>FAILED</span>"
    )

    budget_str = (
        f" / budget {_esc(str(summary['recovery_budget_ms']))} ms"
        if summary.get("recovery_budget_ms") is not None
        else ""
    )

    cards = (
        "<section class='grid'>"
        f"<div class='card'><div class='label'>Outcome</div><div class='value'>{status_badge}</div></div>"
        f"<div class='card'><div class='label'>Execution Mode</div><div class='value'><code>{_esc(report['execution_mode'])}</code></div></div>"
        f"<div class='card'><div class='label'>Scenario</div><div class='value'>{_esc(scenario['scenario_id'])}</div><div class='small'>{_esc(scenario['package_name'])}</div></div>"
        f"<div class='card'><div class='label'>Steps</div><div class='value'>{_esc(str(summary['steps_passed']))}/{_esc(str(summary['steps_total']))} passed</div><div class='small'>failed={_esc(str(summary['steps_failed']))}, skipped={_esc(str(summary['steps_skipped']))}</div></div>"
        f"<div class='card'><div class='label'>Total Duration</div><div class='value'>{_fmt_ms(summary['total_duration_ms'])}</div><div class='small'>{_esc(report['timing_source'])}</div></div>"
        f"<div class='card'><div class='label'>Recovery Timing</div><div class='value'>{_fmt_ms(summary['recovery_timing_ms'])}</div><div class='small'>disruption → recovery{budget_str}</div></div>"
        f"<div class='card'><div class='label'>Logcat Anomalies</div><div class='value'>{_esc(str(anomalies['crashes']))}C / {_esc(str(anomalies['anrs']))}A / {_esc(str(anomalies['lmks']))}L</div><div class='small'>Crashes / ANRs / LMKs</div></div>"
        f"<div class='card'><div class='label'>Target Serial</div><div class='value'><code>{_esc(target['serial'])}</code></div><div class='small'>real_device_evidence={_esc(report['is_real_device_evidence'])}</div></div>"
        "</section>"
    )

    total_ms = max(float(summary["total_duration_ms"] or 1.0), 1.0)
    timeline_items: list[str] = []
    for step in report["steps"]:
        lat = float(step["latency_ms"] or 0.0)
        pct = max(4.0, min(100.0, (lat / total_ms) * 100.0)) if step["status"] != "skipped" else 4.0
        bar_cls = {
            "passed": "bar-pass",
            "failed": "bar-fail",
            "skipped": "bar-skip",
        }[step["status"]]
        timeline_items.append(
            "<div class='tl-row'>"
            f"<div class='tl-label'>{_esc(str(step['step_index']))}. {_esc(step['step_id'])} (<code>{_esc(step['action'])}</code>)</div>"
            "<div class='tl-track'>"
            f"<div class='tl-bar {bar_cls}' style='width:{pct:.1f}%'></div>"
            "</div>"
            f"<div class='tl-ms'>{_fmt_ms(step['latency_ms'])}</div>"
            "</div>"
        )
    timeline_section = (
        "<section><h2>Execution Timeline</h2>"
        "<div class='timeline'>" + "".join(timeline_items) + "</div></section>"
    )

    rows: list[str] = []
    for step in report["steps"]:
        st = step["status"]
        st_cls = {"passed": "pill-ok", "failed": "pill-fail", "skipped": "pill-skip"}[st]
        timing = (
            f"<div>{_fmt_ms(step['latency_ms'])}</div>"
            f"<div class='small'>{_esc(step['start_ms'])} → {_esc(step['end_ms'])} ms</div>"
            if step["start_ms"] is not None
            else "<span class='muted'>—</span>"
        )
        exit_str = _esc(str(step["command_exit_code"])) if step["command_exit_code"] is not None else "—"
        rows.append(
            "<tr>"
            f"<td>{_esc(str(step['step_index']))}</td>"
            f"<td><code>{_esc(step['step_id'])}</code></td>"
            f"<td><code>{_esc(step['action'])}</code></td>"
            f"<td><span class='pill {st_cls}'>{_esc(st)}</span></td>"
            f"<td>{timing}</td>"
            f"<td><code>{exit_str}</code></td>"
            f"<td>{_render_airgap_cell(step.get('airgap_state'))}</td>"
            f"<td>{_render_anomaly_cell(step.get('logcat_anomalies'))}</td>"
            f"<td>{_render_details_cell(step)}</td>"
            "</tr>"
        )

    table_section = (
        "<section><h2>Step Results</h2><div class='table-wrap'><table><thead><tr>"
        "<th>#</th><th>Step ID</th><th>Action</th><th>Status</th><th>Latency</th>"
        "<th>Exit</th><th>Airgap State</th><th>Logcat Anomalies</th><th>Diagnostics</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div></section>"
    )

    prov_rows = [
        ("tool", f"{report['tool']} {report['tool_version']}"),
        ("scenario_path", scenario.get("path", "(in-memory)")),
        ("scenario_sha256", scenario.get("sha256", "(in-memory)")),
    ]
    if "fixture_kind" in target:
        prov_rows.append(("fixture_kind", target["fixture_kind"]))
    if "fixture_path" in target:
        prov_rows.append(("fixture_path", target["fixture_path"]))
        prov_rows.append(("fixture_sha256", target["fixture_sha256"]))
    prov_html = "".join(
        f"<tr><th>{_esc(k)}</th><td><code>{_esc(v)}</code></td></tr>" for k, v in prov_rows
    )
    limits_html = "".join(f"<li>{_esc(item)}</li>" for item in report["limitations"])
    footer = (
        "<section><h2>Provenance &amp; Scope Limits</h2>"
        f"<div class='table-wrap'><table><tbody>{prov_html}</tbody></table></div>"
        f"<ul>{limits_html}</ul></section>"
    )

    return (
        "<!doctype html><html lang='en'><head><meta charset='utf-8'>"
        "<meta name='viewport' content='width=device-width,initial-scale=1'>"
        f"<meta http-equiv='Content-Security-Policy' content=\"{CSP}\">"
        f"<title>droid-chaos · {_esc(scenario['scenario_id'])}</title><style>"
        "*{box-sizing:border-box}"
        "body{margin:0;background:#f3f6fa;color:#142130;font:14px/1.6 system-ui,-apple-system,sans-serif}"
        "main{max-width:1360px;margin:28px auto;padding:28px;background:#fff;border:1px solid #d5dfe9;border-radius:14px}"
        "header{display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:12px;border-bottom:2px solid #e2e8f0;padding-bottom:14px}"
        "h1{margin:0;font-size:28px;letter-spacing:-0.5px}h2{margin:24px 0 10px;font-size:18px}"
        ".subtitle{color:#4e6073;font-size:13px}"
        ".banner{margin:16px 0;padding:16px 20px;border-radius:10px;border-left:6px solid}"
        ".banner h2{margin:0 0 6px;font-size:17px}.banner p{margin:0}"
        ".banner-mock{background:#fff4d6;border-color:#b45309;color:#451a03}"
        ".banner-real{background:#e6f4ea;border-color:#15803d;color:#052e16}"
        ".grid{display:grid;grid-template-columns:repeat(auto-fit,minmax(210px,1fr));gap:12px;margin:18px 0}"
        ".card{background:#f8fafc;border:1px solid #dce5ef;border-radius:10px;padding:12px 14px}"
        ".label{font-size:11px;text-transform:uppercase;letter-spacing:.04em;color:#526477;font-weight:700}"
        ".value{font-size:18px;font-weight:700;margin-top:4px}"
        ".small{font-size:12px;color:#526477;overflow-wrap:anywhere}"
        ".muted{color:#8a99a8}"
        ".status-badge{display:inline-block;padding:2px 10px;border-radius:999px;font-size:13px;font-weight:700}"
        ".status-pass{background:#dcfce7;color:#166534}.status-fail{background:#fee2e2;color:#991b1b}"
        ".pill{display:inline-block;padding:2px 8px;border-radius:999px;font-size:11px;font-weight:700}"
        ".pill-ok{background:#dcfce7;color:#166534}.pill-fail{background:#fee2e2;color:#991b1b}"
        ".pill-warn{background:#fef3c7;color:#92400e}.pill-skip{background:#e2e8f0;color:#475569}"
        ".timeline{border:1px solid #dce5ef;border-radius:10px;padding:12px 16px;background:#fafcff}"
        ".tl-row{display:grid;grid-template-columns:280px 1fr 90px;gap:12px;align-items:center;padding:5px 0}"
        ".tl-label{font-size:12px;overflow-wrap:anywhere}.tl-ms{font-size:12px;text-align:right;font-variant-numeric:tabular-nums}"
        ".tl-track{height:12px;background:#e2e8f0;border-radius:999px;overflow:hidden}"
        ".tl-bar{height:100%;border-radius:999px}"
        ".bar-pass{background:#16a34a}.bar-fail{background:#dc2626}.bar-skip{background:#94a3b8}"
        ".table-wrap{overflow-x:auto}table{border-collapse:collapse;width:100%;font-size:13px}"
        "th,td{border:1px solid #dce3eb;padding:9px 10px;text-align:left;vertical-align:top;overflow-wrap:anywhere}"
        "th{background:#eef3f8}tbody tr:nth-child(even){background:#f8fafc}"
        ".code-line{font-family:ui-monospace,Consolas,monospace;font-size:11px;color:#334155;margin-top:3px}"
        ".err-line{font-size:12px;font-weight:700;color:#991b1b}"
        "code{font-family:ui-monospace,Consolas,monospace;font-size:92%}"
        "ul{margin:10px 0 0 18px;padding:0;color:#475569}"
        "@media(max-width:720px){main{margin:0;padding:16px;border-radius:0}.tl-row{grid-template-columns:1fr}}"
        "</style></head><body><main>"
        "<header><h1>droid-chaos</h1>"
        f"<div class='subtitle'>Report v1 · {_esc(report['tool_version'])}</div></header>"
        f"{banner}{cards}{timeline_section}{table_section}{footer}"
        "</main></body></html>\n"
    )


def check_output_target(out_dir: str | Path) -> Path:
    """Validate that --out does not exist yet and its parent directory exists."""
    raw = str(out_dir)
    if not raw or not raw.strip() or "\0" in raw:
        reject("E_ARGUMENT", "Invalid --out directory path", "out")
    try:
        out = Path(raw).absolute()
    except (OSError, RuntimeError) as exc:
        raise DroidChaosError("E_IO", str(exc), raw) from exc
    if out.exists() or out.is_symlink():
        reject("E_OUTPUT_EXISTS", f"Output target already exists; choose a new directory: {out}", str(out))
    if not out.parent.is_dir():
        reject("E_IO", f"Output parent directory does not exist: {out.parent}", str(out.parent))
    return out


def write_reports(out_dir: str | Path, report: dict[str, Any]) -> dict[str, str]:
    """Render and exclusively write report.json and report.html inside a new directory."""
    out = check_output_target(out_dir)
    json_text = render_json(report)
    html_text = render_html(report)
    try:
        out.mkdir()
    except FileExistsError as exc:
        raise DroidChaosError(
            "E_OUTPUT_EXISTS",
            f"Output target already exists; choose a new directory: {out}",
            str(out),
        ) from exc
    except OSError as exc:
        raise DroidChaosError("E_IO", str(exc), str(out)) from exc

    json_path = out / "report.json"
    html_path = out / "report.html"
    try:
        for path, text in ((json_path, json_text), (html_path, html_text)):
            with path.open("x", encoding="utf-8", newline="\n") as handle:
                handle.write(text)
    except OSError as exc:
        raise DroidChaosError(
            "E_IO",
            f"{exc}; partial output may remain in {out}; retry in a new directory",
            str(out),
        ) from exc
    return {
        "report_json": str(json_path),
        "report_html": str(html_path),
    }
