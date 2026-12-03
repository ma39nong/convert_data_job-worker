"""ID-*：episode 与认证目标的身份绑定。"""
from __future__ import annotations

from pathlib import Path

from ..episode import allowed_asset_roots, episode_json, shared_dir
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..util import recorded_value, sha256_file


@check("ID-001", "episode 记录的录制器身份与认证目标一致", spec_ref="三级归档 episode.json recorder")
def recorder_identity(ctx: RunContext) -> Outcome:
    rec = episode_json(ctx).get("recorder")
    want = (ctx.target.get("target") or {}).get("recorder")
    missing, diff = {}, {}
    for field in ("name", "version", "commit"):
        expected = recorded_value(want.get(field)) if isinstance(want, dict) else None
        actual = recorded_value(rec.get(field)) if isinstance(rec, dict) else None
        if expected is None or actual is None:
            missing[field] = [side for side, value in (("target", expected), ("episode", actual)) if value is None]
        elif expected != actual:
            diff[field] = {"expected": expected, "actual": actual}
    if diff:
        return failed("录制器身份与认证目标不一致", diff=diff, missing=missing)
    if missing:
        return indeterminate("录制器身份依据不全", missing=missing, reason="missing_evidence")
    return passed("录制器名称、版本、commit 均已核对")


def _resolve_config_file(ctx: RunContext, rel: str) -> tuple[Path | None, str | None]:
    """在 episode 目录或批次 _shared 目录内解析配置文件相对路径，禁止绝对路径和目录逃逸。"""
    p = Path(rel)
    if p.is_absolute():
        return None, "配置文件必须使用相对路径登记"
    roots = allowed_asset_roots(ctx)
    bases = [ctx.episode_dir]
    sdir = shared_dir(ctx)
    if sdir is not None:
        bases.append(sdir)
        bases.append(sdir.parent)
    candidates: list[Path] = []
    for base in bases:
        cand = (base / p).resolve()
        if any(cand.is_relative_to(r) for r in roots):
            candidates.append(cand)
    if not candidates:
        return None, "配置文件路径超出 episode 与共享资产根目录范围"
    for cand in candidates:
        if cand.is_file():
            return cand, None
    return None, None


@check("ID-002", "认证目标登记的配置文件存在且哈希一致", spec_ref="三级归档 _shared/configs 与 devices.yaml")
def config_hashes(ctx: RunContext) -> Outcome:
    files = (ctx.target.get("target", {}) or {}).get("config_files", []) or []
    if not files:
        return indeterminate("认证目标未登记任何配置文件哈希")
    missing, mismatched = [], []
    for item in files:
        if not isinstance(item, dict) or not isinstance(item.get("path"), str) or not item["path"].strip():
            return indeterminate("配置哈希登记缺少路径", reason="missing_evidence")
        path, err = _resolve_config_file(ctx, item["path"])
        if err:
            return failed(err, path=item["path"])
        if path is None:
            missing.append(item["path"])
            continue
        actual = sha256_file(path)
        if actual != item.get("sha256"):
            mismatched.append({"path": item["path"], "expected": item.get("sha256"), "actual": actual})
    if missing or mismatched:
        return failed("配置文件缺失或与认证目标不一致", missing=missing, mismatched=mismatched)
    return passed(f"{len(files)} 个配置文件哈希一致")
