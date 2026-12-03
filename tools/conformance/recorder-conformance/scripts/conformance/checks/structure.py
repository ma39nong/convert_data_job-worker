"""ST-*：三级归档目录、清单、哈希与共享资产引用。"""
from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any, Iterator

import yaml

from ..episode import (
    allowed_asset_roots,
    asset_refs,
    calibration_dir,
    configs_dir,
    devices,
    devices_path,
    episode_json,
    expected_status,
    is_self_contained,
    manifest,
    mcap_paths,
    models_dir,
)
from ..model import Outcome, RunContext, check, failed, indeterminate, passed
from ..util import first_n, load_json, load_yaml, rel_files, sha256_file

REQUIRED_EPISODE_FILES = (
    "metadata.yaml",
    "episode.json",
    "manifest.json",
    "channel_stats.json",
    "checksums.sha256",
)
EPISODE_FIELDS = (
    "schema_version",
    "episode_id",
    "episode_uid",
    "session_id",
    "recording_id",
    "task_id",
    "task_description",
    "task_result",
    "source_type",
    "source_id",
    "start_time_ns",
    "end_time_ns",
    "end_reason",
)
SHARED_ASSET_REF_KEYS = ("model_ref", "calibration_ref", "devices_ref", "config_ref")
SELF_EXCLUDED_FROM_MANIFEST = {"manifest.json", "checksums.sha256"}
_CHECKSUM_LINE = re.compile(r"^([0-9a-fA-F]{64}) [ *](.+)$")
_DOC_SUFFIXES = {".yaml", ".yml", ".json"}
_MODEL_SUFFIXES = {".urdf", ".xacro", ".sdf", ".xml", ".mjcf"}
_REF_KEY_SUFFIXES = ("_ref", "_refs", "_path", "_paths", "_file", "_files", "_filename", "_uri", "_url")
_REF_KEY_EXACT = {"ref", "refs", "path", "paths", "file", "files", "filename", "uri", "url"}


def _requires_model(ctx: RunContext) -> bool:
    if devices_path(ctx) is None:
        return False
    for dev in devices(ctx).get("devices", []) or []:
        if any(dev.get(k) for k in ("model_ref", "model_path", "urdf_ref", "urdf_path")):
            return True
        for ch in dev.get("channels", []) or []:
            if ch.get("recording") == "enabled" and ch.get("type") == "sensor_msgs/msg/JointState":
                return True
    return False


@check("ST-001", "必需归档文件与共享资产齐全", spec_ref="三级归档目录结构")
def required_layout(ctx: RunContext) -> Outcome:
    ep = ctx.episode_dir
    missing_files = [f for f in REQUIRED_EPISODE_FILES if not (ep / f).is_file()]
    no_mcap = not mcap_paths(ep)
    missing_assets: list[str] = []
    if devices_path(ctx) is None:
        missing_assets.append("devices.yaml")
    if configs_dir(ctx) is None:
        missing_assets.append("configs/")
    if calibration_dir(ctx) is None:
        missing_assets.append("calibration/")
    mdir = models_dir(ctx)
    empty_models = False
    if _requires_model(ctx):
        if mdir is None or not any(p.is_file() and p.stat().st_size for p in mdir.rglob("*")):
            empty_models = True
    if missing_files or missing_assets or no_mcap or empty_models:
        return failed(
            "归档目录或共享资产不完整",
            missing_files=missing_files,
            missing_assets=missing_assets,
            no_mcap=no_mcap,
            empty_robot_models=empty_models,
        )
    layout = "self_contained" if is_self_contained(ctx) else "three_tier_shared"
    return passed(f"归档目录与资产完整（{layout}）", layout=layout)


@check("ST-002", "episode.json 必填字段及共享资产引用完整", spec_ref="episode.json 必填字段")
def episode_fields(ctx: RunContext) -> Outcome:
    ep = episode_json(ctx)
    missing = [k for k in EPISODE_FIELDS if k not in ep]
    empty = [k for k in EPISODE_FIELDS if k in ep and ep[k] in (None, "")]
    if missing or empty:
        return failed("episode.json 字段缺失或为空", missing=missing, empty=empty)
    if ep.get("task_result") not in ("success", "failure", "unknown"):
        return failed("task_result 取值非法", actual=ep.get("task_result"))
    rec = ep.get("recorder")
    if not isinstance(rec, dict) or not all(isinstance(rec.get(k), str) and rec[k].strip() for k in ("name", "version", "commit")):
        return failed("episode.json 缺少有效的 recorder.{name,version,commit}", recorder=rec)
    # 三级共享布局下须在 episode.json 中声明 assets 引用
    if not is_self_contained(ctx):
        refs = asset_refs(ctx)
        missing_refs = [k for k in SHARED_ASSET_REF_KEYS if k not in refs or not refs[k]]
        if missing_refs:
            return failed("三级共享归档的 episode.json 缺少 assets 引用", missing_assets=missing_refs)
    return passed("episode.json 字段完整")


@check("ST-003", "manifest.status 符合场景预期", spec_ref="MCAP 容器与异常收尾")
def manifest_status(ctx: RunContext) -> Outcome:
    status = manifest(ctx).get("status")
    want = expected_status(ctx.scenario)
    if status != want:
        return failed("manifest.status 与场景预期不符", expected=want, actual=status)
    return passed(f"manifest.status={status}")


@check("ST-004", "manifest 覆盖全部本目录载荷且大小、哈希一致", spec_ref="manifest.json 哈希覆盖")
def manifest_coverage(ctx: RunContext) -> Outcome:
    ep = ctx.episode_dir
    entries = manifest(ctx).get("files")
    if not isinstance(entries, list):
        return indeterminate("manifest.json 中未找到 files 列表（格式假设 A1）")
    by_path = {e.get("path"): e for e in entries if isinstance(e, dict)}
    actual = rel_files(ep) - SELF_EXCLUDED_FROM_MANIFEST
    listed = set(by_path) - {None}
    not_listed = sorted(actual - listed)
    missing_on_disk = sorted(listed - actual)
    self_included = sorted(listed & SELF_EXCLUDED_FROM_MANIFEST)
    size_mismatch, hash_mismatch = [], []
    for rel in sorted(actual & listed):
        e = by_path[rel]
        p = ep / rel
        sz = p.stat().st_size
        if e.get("size") is not None and e["size"] != sz:
            size_mismatch.append({"path": rel, "manifest": e["size"], "actual": sz})
        digest = sha256_file(p)
        if e.get("sha256") != digest:
            hash_mismatch.append({"path": rel, "manifest": e.get("sha256"), "actual": digest})
    if not_listed or missing_on_disk or self_included or size_mismatch or hash_mismatch:
        return failed(
            "manifest 覆盖范围或哈希不一致",
            not_listed=first_n(not_listed),
            missing_on_disk=first_n(missing_on_disk),
            self_included=self_included,
            size_mismatch=first_n(size_mismatch),
            hash_mismatch=first_n(hash_mismatch),
        )
    return passed(f"manifest 覆盖全部 {len(actual)} 个载荷文件，大小与 SHA-256 一致")


@check("ST-005", "checksums.sha256 覆盖 manifest 与本目录载荷、排除自身且哈希一致", spec_ref="checksums.sha256")
def checksums_match(ctx: RunContext) -> Outcome:
    ep = ctx.episode_dir
    path = ep / "checksums.sha256"
    if not path.is_file():
        return failed("缺少 checksums.sha256")
    listed: dict[str, str] = {}
    bad_lines: list[str] = []
    for line in path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        m = _CHECKSUM_LINE.match(line)
        if not m:
            bad_lines.append(line)
            continue
        digest, rel = m.group(1).lower(), m.group(2).lstrip("./")
        listed[rel] = digest
    expected = rel_files(ep) - {"checksums.sha256"}
    self_included = "checksums.sha256" in listed
    missing = sorted(expected - set(listed))
    extra = sorted(set(listed) - expected - {"checksums.sha256"})
    mismatch = []
    for rel in sorted(expected & set(listed)):
        actual = sha256_file(ep / rel)
        if actual != listed[rel]:
            mismatch.append({"path": rel, "checksums": listed[rel], "actual": actual})
    if bad_lines or self_included or missing or extra or mismatch:
        return failed(
            "checksums.sha256 覆盖或校验不一致",
            bad_lines=first_n(bad_lines),
            self_included=self_included,
            missing=first_n(missing),
            extra=first_n(extra),
            mismatch=first_n(mismatch),
        )
    return passed(f"checksums.sha256 覆盖 {len(expected)} 个文件，全部一致")


def _is_ref_key(key: str) -> bool:
    lk = key.lower()
    return lk in _REF_KEY_EXACT or lk.endswith(_REF_KEY_SUFFIXES)


def _walk_refs(obj: Any, prefix: str) -> Iterator[tuple[str, str]]:
    if isinstance(obj, dict):
        for k, v in obj.items():
            where = f"{prefix}.{k}" if prefix else str(k)
            if _is_ref_key(str(k)):
                if isinstance(v, str) and v.strip():
                    yield where, v.strip()
                elif isinstance(v, list):
                    for i, item in enumerate(v):
                        if isinstance(item, str) and item.strip():
                            yield f"{where}[{i}]", item.strip()
                        elif isinstance(item, dict):
                            yield from _walk_refs(item, f"{where}[{i}]")
                elif isinstance(v, dict):
                    yield from _walk_refs(v, where)
            else:
                yield from _walk_refs(v, where)
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            yield from _walk_refs(item, f"{prefix}[{i}]")


def _resolve(roots: list[Path], base: Path, value: str, *, base_only: bool = False) -> tuple[Path | None, str | None]:
    if value.startswith(("package://", "http://", "https://", "file://")):
        return None, f"禁止外部或 package:// URI：{value}"
    p = Path(value)
    if p.is_absolute():
        return None, f"禁止绝对路径：{value}"
    candidates = [base / p] if base_only else [base / p] + [r / p for r in roots]
    for cand in candidates:
        resolved = cand.resolve()
        if any(resolved.is_relative_to(r) for r in roots) and resolved.exists():
            return resolved, None
    return None, "目标不存在或超出允许的归档/共享资产根目录"


@check("ST-006", "配置、标定、共享资产引用及模型依赖均在允许根内可解析", spec_ref="三级归档与模型引用")
def internal_references(ctx: RunContext) -> Outcome:
    ep = ctx.episode_dir
    roots = allowed_asset_roots(ctx)
    problems: list[dict[str, Any]] = []
    unreadable: list[str] = []
    checked = 0
    declared_models: set[Path] = set()

    # 1. 检查 episode.json 中的 assets 引用与 SHA-256（若提供）
    for key, val in asset_refs(ctx).items():
        if isinstance(val, str):
            ref_path, want_sha = val.strip(), None
        elif isinstance(val, dict):
            ref_path = str(val.get("path") or val.get("rel_path") or "").strip()
            want_sha = val.get("sha256")
        else:
            continue
        if not ref_path:
            continue
        checked += 1
        resolved, issue = _resolve(roots, ep, ref_path)
        if issue or resolved is None:
            problems.append({"file": "episode.json", "field": f"assets.{key}", "value": ref_path, "issue": issue})
            continue
        if want_sha and resolved.is_file():
            actual_sha = sha256_file(resolved)
            if actual_sha != str(want_sha).strip().lower():
                problems.append({
                    "file": "episode.json", "field": f"assets.{key}.sha256",
                    "expected": want_sha, "actual": actual_sha,
                })
        if key == "model_ref" and resolved.is_file():
            declared_models.add(resolved)

    # 2. 检查 devices.yaml、configs/、calibration/ 内的文件引用
    docs: list[Path] = []
    dpath = devices_path(ctx)
    if dpath is not None:
        docs.append(dpath)
    for d in (configs_dir(ctx), calibration_dir(ctx)):
        if d is not None:
            docs.extend(sorted(p for p in d.rglob("*") if p.is_file() and p.suffix.lower() in _DOC_SUFFIXES))

    seen_docs: set[Path] = set()
    for doc in docs:
        r_doc = doc.resolve()
        if r_doc in seen_docs:
            continue
        seen_docs.add(r_doc)
        label = doc.name if not doc.is_relative_to(ep) else doc.relative_to(ep).as_posix()
        try:
            content = load_json(doc) if doc.suffix.lower() == ".json" else load_yaml(doc)
        except Exception as exc:
            unreadable.append(f"{label}: {type(exc).__name__}")
            continue
        for where, value in _walk_refs(content, ""):
            checked += 1
            resolved, issue = _resolve(roots, doc.parent, value)
            if issue or resolved is None:
                problems.append({"file": label, "field": where, "value": value, "issue": issue})
            elif where.rsplit(".", 1)[-1] in {"model_ref", "model_path", "urdf_ref", "urdf_path"} and resolved.is_file():
                declared_models.add(resolved)

    # 3. 检查模型目录中的 URDF/SDF/MuJoCo 或等价 YAML/JSON 入口及 mesh 依赖
    mdir = models_dir(ctx)
    model_entries: list[str] = []
    if mdir is not None and mdir.is_dir():
        for model in sorted(mdir.rglob("*")):
            if not model.is_file():
                continue
            rel = model.relative_to(mdir).as_posix()
            suffix = model.suffix.lower()
            if model.resolve() in declared_models and suffix in _DOC_SUFFIXES:
                try:
                    description = load_json(model) if suffix == ".json" else load_yaml(model)
                except (ValueError, OSError, yaml.YAMLError) as exc:
                    problems.append({"file": rel, "issue": "模型无法解析", "detail": str(exc)})
                    continue
                if isinstance(description, (dict, list)) and description:
                    model_entries.append(rel)
                    for where, value in _walk_refs(description, ""):
                        checked += 1
                        _, issue = _resolve(roots, model.parent, value)
                        if issue:
                            problems.append({"file": rel, "field": where, "value": value, "issue": issue})
                continue
            if suffix not in _MODEL_SUFFIXES:
                continue
            try:
                root = ET.parse(model).getroot()
            except (OSError, ET.ParseError) as exc:
                problems.append({"file": rel, "issue": "模型 XML 无法解析", "detail": str(exc)})
                continue
            tag = root.tag.rsplit("}", 1)[-1]
            if tag in {"robot", "sdf", "model", "mujoco"} and len(root):
                model_entries.append(rel)
            compiler = root.find("compiler") if tag == "mujoco" else None
            directories = compiler.attrib if compiler is not None else {}
            for node in root.iter():
                refs = [node.get("filename"), node.get("uri")]
                node_tag = node.tag.rsplit("}", 1)[-1]
                base = model.parent
                if node_tag == "include" or tag == "mujoco":
                    refs.append(node.get("file"))
                if tag == "mujoco" and node_tag in {"mesh", "skin", "hfield", "texture"}:
                    directory = "texturedir" if node_tag == "texture" else "meshdir"
                    base /= directories.get(directory, directories.get("assetdir", ""))
                if node_tag == "uri":
                    refs.append(node.text)
                for value in filter(None, refs):
                    checked += 1
                    _, issue = _resolve(roots, base, value.strip(), base_only=tag == "mujoco")
                    if issue:
                        problems.append({"file": rel, "field": "model_resource", "value": value, "issue": issue})

    if problems:
        return failed("存在无效、越界或哈希不匹配的资产引用", checked=checked, problems=first_n(problems), count=len(problems))
    if unreadable:
        return indeterminate("部分配置文件无法解析，未能检查其中的引用", unreadable=unreadable, checked=checked)
    if _requires_model(ctx) and not model_entries:
        return indeterminate("设备模型缺少可解析的入口；其他等价模型需对应读取器验证",
                             checked=checked, reason="missing_evidence")
    return passed(f"已检查 {len(model_entries)} 个模型入口和 {checked} 条资源引用",
                  checked=checked, model_entries=model_entries)
