"""结果模型、三态结论与检查注册表。"""
from __future__ import annotations

import enum
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

ALL_SCENARIOS: tuple[str, ...] = ("S1", "S2", "S3", "S4")


class Status(str, enum.Enum):
    PASS = "pass"
    FAIL = "fail"
    INDETERMINATE = "indeterminate"


class Severity(str, enum.Enum):
    BLOCKING = "blocking"
    ADVISORY = "advisory"


@dataclass
class Outcome:
    """单个检查函数的返回值。"""

    status: Status
    message: str
    evidence: dict[str, Any] = field(default_factory=dict)


def passed(message: str, **evidence: Any) -> Outcome:
    return Outcome(Status.PASS, message, evidence)


def failed(message: str, **evidence: Any) -> Outcome:
    return Outcome(Status.FAIL, message, evidence)


def indeterminate(message: str, **evidence: Any) -> Outcome:
    return Outcome(Status.INDETERMINATE, message, evidence)


def not_implemented(detail: str = "") -> Outcome:
    msg = "检查尚未实现" + (f"：{detail}" if detail else "")
    return Outcome(Status.INDETERMINATE, msg, {"reason": "not_implemented"})


@dataclass
class RunContext:
    """一次测试运行（一条 episode）的上下文。

    cache 用于在同一 episode 的多个检查之间共享解析结果（例如 H.264 流摘要），
    避免重复读取 MCAP。
    """

    run_id: str
    scenario: str
    episode_dir: Path
    target: dict[str, Any]
    run: dict[str, Any]
    cache: dict[str, Any] = field(default_factory=dict)

    @property
    def policy(self) -> dict[str, Any]:
        return self.target.get("encoding_policy", {}) or {}

    def scenario_param(self, key: str, default: Any = None) -> Any:
        params = (self.target.get("scenario_params", {}) or {}).get(self.scenario, {}) or {}
        return params.get(key, default)

    def reference(self, key: str) -> Any:
        return (self.run.get("reference", {}) or {}).get(key)


CheckFunc = Callable[[RunContext], Outcome]


@dataclass(frozen=True)
class CheckSpec:
    check_id: str
    title: str
    scenarios: tuple[str, ...]
    severity: Severity
    spec_ref: str
    func: CheckFunc


REGISTRY: dict[str, CheckSpec] = {}


def check(
    check_id: str,
    title: str,
    *,
    scenarios: tuple[str, ...] = ALL_SCENARIOS,
    severity: Severity = Severity.BLOCKING,
    spec_ref: str = "",
) -> Callable[[CheckFunc], CheckFunc]:
    """注册检查。检查 ID 必须与 references/checks.md 保持一致。"""

    def decorator(func: CheckFunc) -> CheckFunc:
        if check_id in REGISTRY:
            raise ValueError(f"重复的检查 ID：{check_id}")
        unknown = set(scenarios) - set(ALL_SCENARIOS)
        if unknown:
            raise ValueError(f"{check_id} 引用了未知场景：{sorted(unknown)}")
        REGISTRY[check_id] = CheckSpec(check_id, title, tuple(scenarios), severity, spec_ref, func)
        return func

    return decorator


@dataclass
class CheckResult:
    check_id: str
    title: str
    run_id: str
    scenario: str
    severity: Severity
    counts_toward_verdict: bool
    spec_ref: str
    status: Status
    message: str
    evidence: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "check_id": self.check_id,
            "title": self.title,
            "run_id": self.run_id,
            "scenario": self.scenario,
            "severity": self.severity.value,
            "counts_toward_verdict": self.counts_toward_verdict,
            "spec_ref": self.spec_ref,
            "status": self.status.value,
            "message": self.message,
            "evidence": self.evidence,
        }
