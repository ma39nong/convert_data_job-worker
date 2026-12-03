"""Shared I/O and bounded findings for the read-only publication audit."""

import errno
import hashlib
import json
import os
from collections import Counter
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

import numpy as np

from remux import RemuxAudit


class MissingEvidence(Exception):
    """The available material or installed reader cannot establish the claim."""


def require(condition, message):
    if not condition:
        raise ValueError(message)


def integer(value):
    return type(value) is int


def child(root, relative):
    require(
        isinstance(relative, str) and relative and "\\" not in relative, f"相对路径非法 {relative!r}"
    )
    rel = PurePosixPath(relative)
    require(not rel.is_absolute() and ".." not in rel.parts and bool(rel.parts), f"路径越界 {relative}")
    path = root.joinpath(*rel.parts)
    require(path.resolve().is_relative_to(root.resolve()), f"引用越过数据包 {relative}")
    return path


def json_file(path):
    with path.open(encoding="utf-8") as stream:
        return json.load(stream, object_pairs_hook=unique_pairs)


def unique_pairs(pairs):
    out = {}
    for key, value in pairs:
        require(key not in out, f"JSON 键重复 {key}")
        out[key] = value
    return out


def json_lines(path):
    rows = []
    with path.open(encoding="utf-8") as stream:
        for n, line in enumerate(stream, 1):
            if line.strip():
                item = json.loads(line, object_pairs_hook=unique_pairs)
                require(isinstance(item, dict), f"{path.name} 第 {n} 行不是对象")
                rows.append(item)
    return rows


def unique(rows, key):
    output = {}
    for row in rows:
        value = row[key]
        require(value not in output, f"{key} 重复 {value}")
        output[value] = row
    return output


def sha(path):
    h = hashlib.sha256()
    with path.open("rb") as f:
        for b in iter(lambda: f.read(1024 * 1024), b""):
            h.update(b)
    return h.hexdigest()


def required_keys(obj, keys, scope):
    require(isinstance(obj, dict), f"{scope} 应为对象")
    missing = sorted(set(keys.split()) - obj.keys())
    require(not missing, f"{scope} 缺少 {missing}")


def same_sets(wanted, actual):
    a, b = set(wanted), set(actual)
    require(a == b, f"缺少 {sorted(a - b, key=str)[:12]}，额外 {sorted(b - a, key=str)[:12]}")


def check_array(mask, message):
    bad = np.flatnonzero(~np.asarray(mask, dtype=bool))
    require(len(bad) == 0, f"{message}，首个局部下标 {int(bad[0]) if len(bad) else 0}")


def reference(root, ref):
    fname, _, pointer = ref.partition("#")
    path = child(root, fname)
    require(path.is_file(), f"缺引用 {ref}")
    if pointer:
        if path.suffix.lower() in (".yaml", ".yml"):
            import yaml

            obj = yaml.safe_load(path.read_text(encoding="utf-8"))
        else:
            obj = json_file(path)
        for token in pointer.lstrip("/").split("/"):
            key = token.replace("~1", "/").replace("~0", "~")
            obj = obj[int(key)] if isinstance(obj, list) else obj[key]
        return obj
    return path


def take_snapshot(root):
    result = {}

    def on_error(err):
        raise err

    for base, dirs, names in os.walk(root, onerror=on_error):
        for name in dirs:
            p = Path(base, name)
            if p.is_symlink():
                raise MissingEvidence(f"目录符号链接需要展开核验 {p.relative_to(root)}")
        for name in names:
            p = Path(base, name)
            relative = p.relative_to(root).as_posix()
            child(root, relative)
            require(p.is_file(), f"不是普通文件 {relative}")
            s = p.stat()
            result[relative] = (s.st_size, s.st_mtime_ns, s.st_ctime_ns, s.st_ino, s.st_mode & 0o777)
    return result


class Audit:
    def __init__(self, root):
        self.root = root.resolve()
        self.rules = {}
        self.metrics = Counter()
        self.profile = None
        self.archive_roots = {}
        self.file_hashes = {}
        self.media_configs = {}
        self.remux = RemuxAudit()
        self.lineage = set()

    def record(self, rule, status, where="", message=""):
        self.remux.observe(rule, where, status)
        bucket = self.rules.setdefault(rule, {"counts": {}, "examples": []})
        bucket["counts"][status] = bucket["counts"].get(status, 0) + 1
        if status != "pass" and len(bucket["examples"]) < 20:
            bucket["examples"].append({"status": status, "location": str(where), "detail": str(message)})

    def check(self, rule, condition, where, message):
        self.record(rule, "pass" if condition else "fail", where, message)

    @contextmanager
    def section(self, rule, where):
        try:
            yield
        except MissingEvidence as e:
            self.record(rule, "unverified", where, e)
        except (ImportError, PermissionError) as e:
            self.record(rule, "unverified", where, e)
        except OSError as e:
            environment_fault = e.errno in (
                errno.EIO,
                errno.ENOSPC,
                errno.EMFILE,
                errno.ENFILE,
                errno.ENOMEM,
                errno.ESTALE,
            )
            self.record(
                rule, "unverified" if environment_fault else "fail", where, f"{type(e).__name__}: {e}"
            )
        except (ValueError, TypeError, KeyError, IndexError, ArithmeticError, EOFError) as e:
            self.record(rule, "fail", where, f"{type(e).__name__}: {e}")
        else:
            self.record(rule, "pass", where)

    def report(self):
        totals = Counter()
        for result in self.rules.values():
            totals.update(result["counts"])
        result = "fail" if totals["fail"] else "unverified" if totals["unverified"] else "pass"
        return {
            "schema_version": 2,
            "spec_sha256": "bd346dc339d9616b15de7ec44c19c70701bbfda4aea8513c38638c60a6e133c3",
            "package": str(self.root),
            "profile": self.profile,
            "result": result,
            "counts": dict(totals),
            "metrics": dict(self.metrics),
            "rules": self.rules,
        }
