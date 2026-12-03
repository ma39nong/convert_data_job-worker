"""Operator annotations and integrity-preserving, in-place metadata updates.

The vocabulary follows fr3_sharpa_control/operator_review.py
in ma39nong/franka3-sharpa-pi05. Raw control events are always authoritative.
"""
from contextlib import contextmanager
from copy import deepcopy
import fcntl
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time

import yaml

REASONS = {"F01_early": "early", "F02_retry": "retry", "F03_roll": "roll", "F04_other": "other"}
BUILTIN = dict(task_card_ref="sharpa_operator_review@2", max_duration_s=None,
               definition_status="review_taxonomy_only", failure_codes=REASONS.copy())
# Resolve unarchived historical references without changing their original meaning.
LEGACY_BUILTIN = {
    "task_card_ref": "sharpa_operator_review@1", "max_duration_s": None,
    "definition_status": "review_taxonomy_only",
    "failure_codes": {
        "F01_pick_offset": "抓偏／没对准／空抓", "F02_slip": "滑脱／没抓稳",
        "F03_no_progress": "停滞／反复动作，没有进展", "F04_safety_risk": "碰撞风险／越界／过载",
        "F05_damage": "番茄或枝条受损", "F06_drop": "目标掉落／掉出工作区",
        "F99_other": "其他／原因不确定",
    },
}
GRADES = {"A": "优等", "B": "一般", "C": "报错", "D": "无效"}


def encoded(value):
    return (json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n").encode()


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            h.update(block)
    return h.hexdigest()


def read_json(path):
    return json.loads(Path(path).read_text())


def raw_signature(directory):
    files = sorted(Path(directory).glob("*.mcap"))
    if not files:
        raise ValueError("样本没有 MCAP 文件")
    return [[f.name, f.stat().st_size, f.stat().st_mtime_ns] for f in files]


def safe_member(directory, name):
    if not isinstance(name, str) or not name or Path(name).is_absolute():
        raise ValueError("清单文件路径无效")
    root = Path(directory).resolve()
    path = (root / name).resolve()
    if not path.is_relative_to(root) or path == root:
        raise ValueError("清单文件路径超出样本目录")
    return path


def integrity(directory, raw_hashes):
    """Verify existing evidence, reusing hashes computed while reading MCAP."""
    root = Path(directory)
    manifest = read_json(root / "manifest.json")
    sums = {}
    for line in (root / "checksums.sha256").read_text().splitlines():
        checksum, name = line.split("  ", 1)
        safe_member(root, name)
        if name in sums or not re.fullmatch(r"[a-f0-9]{64}", checksum):
            raise ValueError("校验和清单格式无效或文件重复")
        sums[name] = checksum
    required = {"episode.json", "manifest.json", *raw_hashes}
    if not required.issubset(sums):
        raise ValueError("校验和清单缺少 episode、manifest 或 MCAP")
    observed = {}
    for name, checksum in sums.items():
        path = safe_member(root, name)
        actual = raw_hashes.get(name) or digest(path)
        if actual != checksum:
            raise ValueError("原包校验和不匹配：" + name)
        observed[name] = actual
    seen = set()
    for row in manifest["files"]:
        name = row["path"]
        path = safe_member(root, name)
        if name in seen or name not in observed or path.stat().st_size != row["size"] or observed[name] != row["sha256"]:
            raise ValueError("原包 manifest 不匹配：" + name)
        seen.add(name)
    if not {"episode.json", *raw_hashes}.issubset(seen):
        raise ValueError("manifest 缺少 episode 或 MCAP")
    return manifest, sums


def pair_interventions(events, end_ns):
    """Pair recorded starts/ends, including HOLD and RESUMING in the interval."""
    intervals, active = [], None
    for event in sorted(events, key=lambda e: e["timestamp_ns"]):
        kind = event.get("event_type", event.get("event"))
        if kind not in {"human_start", "human_end"}:
            continue
        identifier, stamp = event.get("intervention_id"), event["timestamp_ns"]
        if type(identifier) is not int or identifier < 1:
            raise ValueError("接管编号须为正整数")
        if kind == "human_start":
            if active or identifier != len(intervals) + 1:
                raise ValueError("接管编号须从 1 连续递增，不能嵌套或重复开始")
            sides = event.get("sides")
            if not isinstance(sides, list) or not sides or len(set(sides)) != len(sides) or not set(sides) <= {"left", "right"}:
                raise ValueError("human_start 接管部位无效")
            active = dict(intervention_id=identifier, start_ns=stamp, sides=sides,
                          stage=event.get("stage"))
        else:
            if not active or identifier != active["intervention_id"] or stamp < active["start_ns"]:
                raise ValueError("human_end 未与开始正确配对")
            if set(event.get("sides", [])) != set(active["sides"]):
                raise ValueError("human_end 接管部位与开始不一致")
            active.update(end_ns=stamp, incomplete=bool(event.get("incomplete")), open_end=False)
            intervals.append(active)
            active = None
    if active:
        if end_ns < active["start_ns"]:
            raise ValueError("接管事件晚于样本结束时间")
        active.update(end_ns=end_ns, incomplete=True, open_end=True)
        intervals.append(active)
    return intervals


def validate_card(card):
    if not isinstance(card, dict) or not isinstance(card.get("task_card_ref"), str):
        raise ValueError("原因登记表缺少 task_card_ref")
    codes = card.get("failure_codes")
    if not isinstance(codes, dict) or not codes or any(
        not isinstance(k, str) or not re.fullmatch(r"F\d{2}_[A-Za-z0-9_]{1,100}", k)
        or not isinstance(v, str) for k, v in codes.items()
    ):
        raise ValueError("原因登记表格式无效")
    return card


def current_task_card(card):
    card = deepcopy(validate_card(card))
    if card["failure_codes"] != REASONS:
        card["failure_codes"] = REASONS.copy()
        identity = hashlib.sha256(json.dumps(card, sort_keys=True).encode()).hexdigest()
        card["task_card_ref"] = card["task_card_ref"].split("@", 1)[0] + "@" + identity[:24]
    return card


def task_card(directory, info):
    root = Path(directory)
    quality = info.get("quality") or {}
    asset = quality.get("task_card_asset") or info.get("assets", {}).get("task_card_ref")
    top_asset = info.get("assets", {}).get("task_card_ref")
    if asset and top_asset and asset != top_asset:
        raise ValueError("quality 与 assets 中的原因登记表引用不一致")
    if asset:
        path = (root / asset["path"]).resolve()
        if digest(path) != asset["sha256"]:
            raise ValueError("原样本原因登记表哈希不匹配")
        return validate_card(yaml.safe_load(path.read_text())), path
    configured = (quality.get("review_context") or {}).get("task_card")
    expected_ref = (info.get("dagger") or {}).get("task_card_ref")
    default = LEGACY_BUILTIN if expected_ref == LEGACY_BUILTIN["task_card_ref"] else BUILTIN
    card = validate_card(configured) if configured is not None else default
    if expected_ref and expected_ref != card["task_card_ref"]:
        raise ValueError("原标注使用了其他原因登记表，但缺少该表的归档引用")
    # Reuse a matching existing shared registry, including above the extra legacy folder.
    for parent in [root.parent, *list(root.parents)[1:4]]:
        for path in sorted((parent / "_shared/task-cards").glob("*/configs/task_card.yaml")):
            existing = yaml.safe_load(path.read_text())
            if existing == card:
                return deepcopy(card), path.resolve()
    return deepcopy(card), None


def snapshot(directory):
    root = Path(directory)
    manifest = read_json(root / "manifest.json")
    names = {"episode.json", "manifest.json", "checksums.sha256"}
    names.update(row["path"] for row in manifest["files"] if not row["path"].endswith(".mcap"))
    if (root / "data_quality.json").exists():
        names.add("data_quality.json")
    evidence = {name: digest(safe_member(root, name)) for name in sorted(names)}
    _, card_path = task_card(root, read_json(root / "episode.json"))
    evidence["raw_signature"] = raw_signature(root)
    evidence["task_card"] = [str(card_path), digest(card_path)] if card_path else None
    return hashlib.sha256(encoded(evidence)).hexdigest()


def document(directory, media):
    root = Path(directory)
    info = read_json(root / "episode.json")
    if raw_signature(root) != media["raw_signature"]:
        raise ValueError("原始 MCAP 已变化，请重新加载")
    if media.get("event_source") == "events.jsonl":
        companion = root / "events.jsonl"
        signature = [companion.stat().st_size, companion.stat().st_mtime_ns] if companion.is_file() else None
        if signature != media["event_file_signature"]:
            raise ValueError("原始事件旁文件已变化，请重新加载")
    integrity(root, media["raw_hashes"])
    card, _ = task_card(root, info)
    errors, intervals = list(media.get("errors", [])), []
    try:
        intervals = pair_interventions(media["events"], media["end_ns"])
        saved_ids = info.get("run_summary", {}).get("recording.json", {}).get("intervention_ids")
        if saved_ids is not None and saved_ids != [r["intervention_id"] for r in intervals]:
            errors.append("已保存接管索引与原始 human_start 不一致，请核查原始事件")
    except ValueError as exc:
        errors.append(str(exc))
    q = info.get("quality") or {}
    annotation = q.get("annotation") or {k: info.get(k) for k in ("task_result", "end_reason", "dagger")}
    dagger = annotation.get("dagger") or {}
    reasons = {r["intervention_id"]: r.get("failure_code", "") for r in dagger.get("segments") or []}
    for row in intervals:
        row["start_seconds"] = (row["start_ns"] - media["origin_ns"]) / 1e9
        row["end_seconds"] = (row["end_ns"] - media["origin_ns"]) / 1e9
        row["failure_code"] = reasons.get(row["intervention_id"], "")
        row["previous_reason"] = (card["failure_codes"].get(row["failure_code"], row["failure_code"])
                                  if row["failure_code"] and row["failure_code"] not in REASONS else None)
    return dict(version=snapshot(root), path=str(root), name=root.name, grade=q.get("grade"),
                grade_label=GRADES.get(q.get("grade"), "未评级"), intervals=intervals, errors=errors,
                reasons=[dict(value=k, label=v) for k, v in REASONS.items()],
                duration=media["duration"], videos=media["videos"], media_key=media["cache_key"],
                annotation_status=q.get("annotation_status"), annotated=bool(q.get("annotation")))


def atomic_write(path, content):
    path = Path(path)
    fd, temporary = tempfile.mkstemp(prefix=".review-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.chmod(temporary, path.stat().st_mode & 0o777 if path.exists() else 0o664)
        os.replace(temporary, path)
    finally:
        Path(temporary).unlink(missing_ok=True)


@contextmanager
def episode_lock(directory, cache):
    locks = Path(cache) / "locks"
    locks.mkdir(parents=True, exist_ok=True)
    name = hashlib.sha256(str(Path(directory).resolve()).encode()).hexdigest()
    with (locks / name).open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream, fcntl.LOCK_UN)


def save(directory, media, request, cache):
    root = Path(directory)
    with episode_lock(root, cache):
        current = document(root, media)
        if request.get("version") != current["version"]:
            raise ValueError("原样本已被其他窗口或程序修改，请重新加载后再保存")
        if current["errors"]:
            raise ValueError("；".join(current["errors"]))
        review = request.get("review")
        if (not isinstance(review, dict) or "segments" not in review
                or set(review) - {"outcome", "failure_code", "segments"}):
            raise ValueError("请完整填写逐次接管原因")
        if review.get("outcome") is not None or review.get("failure_code") is not None:
            raise ValueError("任务结果已取消填写，请刷新页面后重试")
        info = read_json(root / "episode.json")
        card, card_path = task_card(root, info)
        revised_card = current_task_card(card)
        if revised_card != card:
            card_path = None
        card = revised_card
        codes = REASONS
        rows = review["segments"]
        if not isinstance(rows, list):
            raise ValueError("接管原因列表无效")
        identifiers = [r["intervention_id"] for r in current["intervals"]]
        actual = []
        for row in rows:
            if (not isinstance(row, dict) or set(row) != {"intervention_id", "failure_code"}
                    or type(row["intervention_id"]) is not int):
                raise ValueError("接管标注格式无效")
            actual.append(row["intervention_id"])
            if not isinstance(row["failure_code"], str) or row["failure_code"] not in codes:
                raise ValueError("请为每次接管选择一个原因")
        if sorted(actual) != identifiers:
            raise ValueError("接管标注与原始事件不一致，不能遗漏或重复")
        q = deepcopy(info.get("quality") or {})
        old = q.get("annotation", {}).get("dagger") or info.get("dagger") or {}
        context = q.get("review_context") or {}
        dagger = deepcopy(old)
        dagger.update(round=old.get("round", context.get("round")),
                      scenario_tag=old.get("scenario_tag", context.get("scenario_tag")),
                      operator_id=old.get("operator_id", context.get("operator_id", "")), task_card_ref=card["task_card_ref"],
                      segments=deepcopy(rows))
        # Preserve existing values at each stored location; only missing keys get null.
        top_dagger = deepcopy(info.get("dagger") or {})
        for name, value in dagger.items():
            if name != "end_failure_code":
                top_dagger[name] = deepcopy(value)
        top_dagger.setdefault("end_failure_code", None)
        dagger.setdefault("end_failure_code", None)
        info.setdefault("task_result", None)
        info.setdefault("end_reason", None)
        annotation = deepcopy(q.get("annotation") or {})
        annotation.setdefault("task_result", info["task_result"])
        annotation.setdefault("end_reason", info["end_reason"])
        annotation["dagger"] = dagger
        duration = card.get("max_duration_s")
        complete = (type(dagger["round"]) is int and dagger["round"] >= 0
                    and dagger["scenario_tag"] in ("ID", "OOD", "replay")
                    and isinstance(dagger["operator_id"], str) and len(dagger["operator_id"]) <= 200
                    and bool(dagger["task_card_ref"].strip()) and len(dagger["task_card_ref"]) <= 200
                    and not set(dagger) - {"round", "scenario_tag", "operator_id", "task_card_ref", "segments", "end_failure_code"}
                    and type(duration) in (int, float) and 0 < duration < float("inf"))
        status = "COMPLETE" if complete else "NEEDS_TASK_SETUP"
        stamp = time.time_ns()
        revision = q.get("revision", 0) + 1
        event = dict(grade=q.get("grade"), label=GRADES.get(q.get("grade"), q.get("label")),
                     note=q.get("note", ""), revision=revision, rated_unix_ns=stamp,
                     annotation=deepcopy(annotation))
        q.update(event)
        q.setdefault("history", []).append(deepcopy(event))
        review_record = deepcopy(q.get("operator_review") or {})
        review_record.setdefault("outcome", None)
        review_record.setdefault("failure_code", None)
        review_record["segments"] = deepcopy(rows)
        q.update(annotation_status=status, annotation_required=True, operator_review=review_record)
        if card_path is None:
            # A missing registry needs a shared asset, never a second episode package.
            shared_root = root.parent.parent if root.parent.name in {"A", "B", "C", "D"} else root.parent
            content = yaml.safe_dump(card, allow_unicode=True, sort_keys=True).encode()
            checksum = hashlib.sha256(content).hexdigest()
            card_path = shared_root / "_shared/task-cards" / checksum / "configs/task_card.yaml"
            card_path.parent.mkdir(parents=True, exist_ok=True)
            if card_path.exists() and digest(card_path) != checksum:
                raise ValueError("已有原因登记表内容不匹配")
            if not card_path.exists():
                atomic_write(card_path, content)
        asset = dict(path=os.path.relpath(card_path, root), sha256=digest(card_path))
        q["task_card_asset"] = asset
        info.setdefault("execution_stop_reason", q.get("execution", {}).get("reason") or info.get("end_reason"))
        info["dagger"] = top_dagger
        info.update(quality=q, annotation_revision=revision, annotation_status=status)
        info.setdefault("assets", {})["task_card_ref"] = deepcopy(asset)
        info.setdefault("run_summary", {}).setdefault("recording.json", {})["intervention_ids"] = identifiers
        updates = {"episode.json": encoded(info)}
        if (root / "data_quality.json").exists():
            updates["data_quality.json"] = encoded(q)
        manifest, sums = integrity(root, media["raw_hashes"])
        for name, content in updates.items():
            checksum = hashlib.sha256(content).hexdigest()
            row = next((r for r in manifest["files"] if r["path"] == name), None)
            if row is None:
                row = dict(path=name)
                manifest["files"].append(row)
            row.update(size=len(content), sha256=checksum)
            sums[name] = checksum
        updates["manifest.json"] = encoded(manifest)
        sums["manifest.json"] = hashlib.sha256(updates["manifest.json"]).hexdigest()
        updates["checksums.sha256"] = "".join(f"{checksum}  {name}\n" for name, checksum in sums.items()).encode()
        originals = {name: (root / name).read_bytes() for name in updates}
        written = []
        try:
            for name, content in updates.items():
                atomic_write(root / name, content)
                written.append(name)
            saved = document(root, media)
            if ({r["intervention_id"]: r["failure_code"] for r in saved["intervals"]}
                    != {r["intervention_id"]: r["failure_code"] for r in rows}):
                raise ValueError("保存回读不一致")
            return saved
        except BaseException:
            for name in reversed(written):
                atomic_write(root / name, originals[name])
            raise
