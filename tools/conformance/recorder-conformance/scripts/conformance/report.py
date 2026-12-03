"""结论计算与报告输出。规则见 references/report-format.md。"""
from __future__ import annotations

import datetime as _dt
import importlib.metadata
import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

from .model import CheckResult, Severity, Status

REPORT_VERSION = 2
_PACKAGES = ("mcap", "mcap-ros2-support", "numpy", "PyYAML")


def compute_verdict(
    results: list[CheckResult],
    runs: list[dict[str, Any]],
    required_scenarios: list[str],
    partial_run: bool,
    *, unwaived: list[str] | None = None,
) -> dict[str, Any]:
    covered = {r["scenario"] for r in runs}
    missing = [s for s in required_scenarios if s not in covered]
    counted = [r for r in results if r.counts_toward_verdict]
    checked_runs = {(r.run_id, r.scenario) for r in counted}
    unchecked = [r["run_id"] for r in runs if r["scenario"] in required_scenarios
                 and (r["run_id"], r["scenario"]) not in checked_runs]
    fails = [r for r in counted if r.status is Status.FAIL]
    indet = [r for r in counted if r.status is Status.INDETERMINATE]
    advisory_fail = [r for r in results if not r.counts_toward_verdict and r.status is Status.FAIL]

    reasons: list[str] = []
    if fails:
        result = "rejected"
        reasons.append(f"{len(fails)} 项计入结论的检查不通过")
    elif missing or unchecked or not counted or indet or partial_run or unwaived:
        result = "incomplete"
        if unwaived:
            reasons.append(f"移除的默认场景缺少豁免理由：{', '.join(unwaived)}")
        if missing:
            reasons.append(f"缺少必需场景：{', '.join(missing)}")
        if unchecked:
            reasons.append(f"必需运行缺少实际阻断检查：{', '.join(unchecked)}")
        elif not counted:
            reasons.append("没有执行计入认证结论的阻断检查")
        if indet:
            reasons.append(f"{len(indet)} 项计入结论的检查无法判定")
        if partial_run:
            reasons.append("使用了 --only，属于部分运行")
    else:
        result = "certified"

    return {
        "result": result,
        "required_scenarios": list(required_scenarios),
        "missing_scenarios": missing,
        "unchecked_runs": unchecked,
        "unwaived_scenarios": unwaived or [],
        "blocking_fail": len(fails),
        "blocking_indeterminate": len(indet),
        "advisory_fail": len(advisory_fail),
        "reasons": reasons,
    }


def _tool_version(name: str) -> str | None:
    exe = shutil.which(name)
    if exe is None:
        return None
    try:
        out = subprocess.run([exe, "-version"], capture_output=True, text=True, timeout=10)
        return out.stdout.splitlines()[0] if out.stdout else None
    except (OSError, subprocess.SubprocessError):
        return None


def environment() -> dict[str, Any]:
    pkgs: dict[str, str | None] = {}
    for name in _PACKAGES:
        try:
            pkgs[name] = importlib.metadata.version(name)
        except importlib.metadata.PackageNotFoundError:
            pkgs[name] = None
    return {
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "packages": pkgs,
        "tools": {"ffprobe": _tool_version("ffprobe"), "ffmpeg": _tool_version("ffmpeg")},
    }


def build_report(
    target_doc: dict[str, Any],
    runs: list[dict[str, Any]],
    results: list[CheckResult],
    verdict: dict[str, Any],
    partial_run: bool,
) -> dict[str, Any]:
    return {
        "report_version": REPORT_VERSION,
        "generated_at_utc": _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "partial_run": partial_run,
        "spec": target_doc.get("spec", {}),
        "target": target_doc.get("target", {}),
        "waivers": target_doc.get("waivers", []),
        "environment": environment(),
        "runs": runs,
        "verdict": verdict,
        "results": [r.to_dict() for r in results],
    }


def _md_escape(text: str) -> str:
    return str(text).replace("|", "\\|").replace("\n", " ")


def render_markdown(report: dict[str, Any]) -> str:
    v = report["verdict"]
    t = report.get("target", {})
    rec = t.get("recorder") or {}
    enc = t.get("encoder") or {}
    lines = [
        "# 录制器认证报告",
        "",
        f"**结论：{v['result']}**",
        "",
    ]
    for reason in v["reasons"]:
        lines.append(f"- {reason}")
    lines += [
        "",
        "## 认证对象",
        "",
        f"- 录制器：{rec.get('name')} {rec.get('version')} ({rec.get('commit')})",
        f"- 编码器：FFmpeg {enc.get('ffmpeg_version')}，x264 {enc.get('x264_core')}",
        f"- 配置文件：{len(t.get('config_files') or [])} 个（哈希见 report.json）",
        f"- 规范：{report.get('spec', {}).get('document')} {report.get('spec', {}).get('version')}",
        f"- 部分运行：{'是' if report['partial_run'] else '否'}",
        "",
        "## 场景覆盖",
        "",
        "| 场景 | run_id | episode |",
        "| --- | --- | --- |",
    ]
    for run in report["runs"]:
        lines.append(f"| {run['scenario']} | {run['run_id']} | `{_md_escape(run['episode_dir'])}` |")
    if report.get("ignored_retired_scenarios"):
        lines.extend(["", "已跳过旧配置中的场景：" + "、".join(report["ignored_retired_scenarios"])])
    if v["missing_scenarios"]:
        lines.append("")
        lines.append(f"缺少必需场景：{', '.join(v['missing_scenarios'])}")

    if v.get("unchecked_runs"):
        lines.append("未执行阻断检查的必需运行：" + ", ".join(v["unchecked_runs"]))
    if v.get("unwaived_scenarios"):
        lines.append("缺少豁免理由的场景：" + ", ".join(v["unwaived_scenarios"]))

    def section(title: str, predicate: Any) -> None:
        rows = [r for r in report["results"] if predicate(r)]
        lines.extend(["", f"## {title}（{len(rows)}）", ""])
        if not rows:
            lines.append("无")
            return
        lines.append("| 检查 | 场景 | run_id | 规范 | 说明 |")
        lines.append("| --- | --- | --- | --- | --- |")
        for r in rows:
            lines.append(
                f"| {r['check_id']} {_md_escape(r['title'])} | {r['scenario']} | {r['run_id']} "
                f"| {_md_escape(r['spec_ref'])} | {_md_escape(r['message'])} |"
            )

    section("不通过（计入结论）", lambda r: r["counts_toward_verdict"] and r["status"] == "fail")
    section("无法判定（计入结论）", lambda r: r["counts_toward_verdict"] and r["status"] == "indeterminate")
    section("不通过（不计入结论）", lambda r: not r["counts_toward_verdict"] and r["status"] == "fail")
    passed_n = sum(1 for r in report["results"] if r["status"] == "pass")
    lines.extend(["", f"通过：{passed_n} 项。完整结果与证据见 report.json。", ""])
    return "\n".join(lines)


def write(out_dir: Path, report: dict[str, Any]) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    (out_dir / "report.md").write_text(render_markdown(report), encoding="utf-8")


def counts_toward_verdict(severity: Severity, scenario: str, required: list[str]) -> bool:
    return severity is Severity.BLOCKING and scenario in required
