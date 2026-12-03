#!/usr/bin/env python3
"""录制器认证检查入口（只读）。

用法：
  run_checks.py check --target certification_target.yaml --runs runs.yaml --out <输出目录> [--only VD- ST-004]
  run_checks.py hash <文件...>
  run_checks.py list

退出码（check）：0 = certified，1 = rejected，2 = incomplete，3 = 输入错误。
"""
from __future__ import annotations

import argparse
import sys
import traceback
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))

from conformance import checks  # noqa: E402,F401  导入即注册全部检查
from conformance import report  # noqa: E402
from conformance.model import ALL_SCENARIOS, REGISTRY, CheckResult, RunContext, indeterminate  # noqa: E402
from conformance.util import load_yaml, sha256_file  # noqa: E402

EXIT = {"certified": 0, "rejected": 1, "incomplete": 2}
DEFAULT_REQUIRED = ["S1"]
RETIRED_SCENARIOS = ("S5", "S6", "S7")


def active_inputs(target: dict, runs: list) -> tuple[dict, list, list[str]]:
    """Allow previously saved plans to run their remaining recorder scenarios."""
    ignored = set()

    def keep(value):
        if value in RETIRED_SCENARIOS:
            ignored.add(value)
            return False
        return True

    target = target.copy()
    for key in ("required_scenarios", "optional_scenarios"):
        if isinstance(target.get(key), list):
            target[key] = [value for value in target[key] if keep(value)]
    if isinstance(target.get("waivers"), list):
        target["waivers"] = [w for w in target["waivers"] if not isinstance(w, dict) or keep(w.get("scenario"))]
    active = [r for r in runs if not isinstance(r, dict) or keep(r.get("scenario"))]
    return target, active, sorted(ignored)


def _inside(child: Path, parent: Path) -> bool:
    child, parent = child.resolve(), parent.resolve()
    return child == parent or parent in child.parents


def _validate_inputs(target_doc: dict, runs: list[dict], out: Path) -> list[str]:
    errors = []
    if not isinstance(target_doc.get("target"), dict):
        errors.append("认证目标缺少 target 段")
    else:
        target = target_doc["target"]
        for key, kind in (("recorder", dict), ("encoder", dict), ("config_files", list)):
            if target.get(key) is not None and not isinstance(target[key], kind):
                errors.append(f"target.{key} 的字段类型无效")
    for key in ("required_scenarios", "optional_scenarios"):
        if key not in target_doc:
            continue
        values = target_doc[key]
        if not isinstance(values, list) or (key == "required_scenarios" and not values):
            errors.append(f"{key} 必须是场景列表，必需场景不能为空")
        elif any(s not in ALL_SCENARIOS for s in values):
            errors.append(f"{key} 中有未知场景，合法值为 {', '.join(ALL_SCENARIOS)}")
        elif len(set(values)) != len(values):
            errors.append(f"{key} 中的场景重复")
    waivers = target_doc.get("waivers", [])
    if not isinstance(waivers, list) or any(not isinstance(w, dict) or w.get("scenario") not in ALL_SCENARIOS
                                            or not isinstance(w.get("reason"), str) or not w["reason"].strip()
                                            for w in waivers):
        errors.append("waivers 须逐项提供合法场景和豁免原因")
    seen_ids = set()
    for i, run in enumerate(runs):
        if not isinstance(run, dict):
            errors.append(f"runs[{i}] 必须是对象")
            continue
        invalid = [k for k in ("run_id", "scenario", "episode_dir")
                   if not isinstance(run.get(k), str) or not run[k].strip()]
        if invalid:
            errors.append(f"runs[{i}] 缺少有效字符串字段 {', '.join(invalid)}")
            continue
        if run["scenario"] not in ALL_SCENARIOS:
            errors.append(f"{run['run_id']}: 未知场景 {run['scenario']}")
        if run["run_id"] in seen_ids:
            errors.append(f"run_id 重复：{run['run_id']}")
        seen_ids.add(run["run_id"])
        ep = Path(run["episode_dir"])
        if not ep.is_dir():
            errors.append(f"{run['run_id']}: episode_dir 不存在：{ep}")
        elif _inside(out, ep):
            errors.append(f"{run['run_id']}: 输出目录位于 episode 目录内")
        elif any(ep.glob("*.db3")) and not any(ep.rglob("*.mcap")):
            errors.append(f"{run['run_id']}: 这是 SQLite DB3，请提供已转换的 ROS 2 MCAP episode 目录")
    return errors


def cmd_check(args: argparse.Namespace) -> int:
    try:
        target_doc = load_yaml(args.target)
        runs_doc = load_yaml(args.runs)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        print(f"输入错误：{exc}", file=sys.stderr)
        return 3
    if not isinstance(target_doc, dict) or not isinstance(runs_doc, dict) or not isinstance(runs_doc.get("runs"), list):
        print("输入错误：target 必须是 YAML 对象，runs 文件必须包含 runs 列表", file=sys.stderr)
        return 3
    target_doc, runs, ignored = active_inputs(target_doc, runs_doc["runs"])
    if ignored:
        print("已跳过旧录制器配置中的场景：" + ", ".join(ignored), file=sys.stderr)
    out = Path(args.out)
    errors = _validate_inputs(target_doc, runs, out)
    if args.only is not None and (not args.only or any(not any(k.startswith(p) for k in REGISTRY) for p in args.only)):
        errors.append("--only 需要有效的检查 ID 或前缀")
    if errors:
        for e in errors:
            print(f"输入错误：{e}", file=sys.stderr)
        return 3

    required = target_doc.get("required_scenarios", DEFAULT_REQUIRED)
    partial = bool(args.only)
    results: list[CheckResult] = []

    for run in runs:
        ctx = RunContext(
            run_id=run["run_id"],
            scenario=run["scenario"],
            episode_dir=Path(run["episode_dir"]).resolve(),
            target=target_doc,
            run=run,
        )
        print(f"== {ctx.run_id} ({ctx.scenario}) {ctx.episode_dir}")
        for spec in sorted(REGISTRY.values(), key=lambda s: s.check_id):
            if ctx.scenario not in spec.scenarios:
                continue
            if args.only and not any(spec.check_id.startswith(p) for p in args.only):
                continue
            try:
                outcome = spec.func(ctx)
            except Exception as exc:  # 检查器自身的 bug：无法判定，不判录制器失败
                outcome = indeterminate(
                    f"检查器异常：{type(exc).__name__}: {exc}",
                    reason="checker_error",
                    traceback=traceback.format_exc(limit=6),
                )
            results.append(
                CheckResult(
                    check_id=spec.check_id,
                    title=spec.title,
                    run_id=ctx.run_id,
                    scenario=ctx.scenario,
                    severity=spec.severity,
                    counts_toward_verdict=report.counts_toward_verdict(spec.severity, ctx.scenario, required),
                    spec_ref=spec.spec_ref,
                    status=outcome.status,
                    message=outcome.message,
                    evidence=outcome.evidence,
                )
            )
            print(f"   {outcome.status.value:<13} {spec.check_id:<10} {outcome.message}")

    waived = {w["scenario"] for w in target_doc.get("waivers", [])}
    unwaived = [s for s in DEFAULT_REQUIRED if s not in required and s not in waived]
    verdict = report.compute_verdict(results, runs, required, partial, unwaived=unwaived)
    rep = report.build_report(target_doc, runs, results, verdict, partial)
    if ignored:
        rep["ignored_retired_scenarios"] = ignored
    report.write(out, rep)
    print(f"\n结论：{verdict['result']}")
    for reason in verdict["reasons"]:
        print(f"  - {reason}")
    print(f"报告：{out / 'report.md'}")
    return EXIT[verdict["result"]]


def cmd_hash(args: argparse.Namespace) -> int:
    for f in args.files:
        print(f"{sha256_file(f)}  {f}")
    return 0


def cmd_list(_args: argparse.Namespace) -> int:
    for spec in sorted(REGISTRY.values(), key=lambda s: s.check_id):
        print(f"{spec.check_id:<10} {','.join(spec.scenarios):<22} {spec.severity.value:<9} {spec.title}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="录制器认证检查（只读）")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("check", help="对测试运行执行检查并输出报告")
    p.add_argument("--target", required=True, help="认证目标 YAML")
    p.add_argument("--runs", required=True, help="测试运行登记 YAML")
    p.add_argument("--out", required=True, help="报告输出目录（不得位于 episode 目录内）")
    p.add_argument("--only", nargs="*", help="只运行以这些前缀开头的检查；结论最高为 incomplete")
    p.set_defaults(func=cmd_check)

    p = sub.add_parser("hash", help="计算文件 SHA-256，用于填写认证目标")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_hash)

    p = sub.add_parser("list", help="列出已注册的检查")
    p.set_defaults(func=cmd_list)

    args = parser.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
