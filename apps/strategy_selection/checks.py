"""Uniform rule results. Missing data is never a pass: no observed value -> UNAVAILABLE; no threshold ->
NOT_CONFIGURED. Only ENFORCED rules can block (FAIL) or hold a decision (UNAVAILABLE -> AWAITING)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .registry import Config, RuleMode


class Status:
    PASS = "PASS"
    FAIL = "FAIL"
    UNAVAILABLE = "UNAVAILABLE"
    NOT_CONFIGURED = "NOT_CONFIGURED"
    INFO = "INFO"


_OPS = {
    "<=": lambda a, b: a <= b, ">=": lambda a, b: a >= b, "<": lambda a, b: a < b,
    ">": lambda a, b: a > b, "==": lambda a, b: a == b,
}


def compare(observed, threshold, comparator) -> str:
    if threshold is None:
        return Status.NOT_CONFIGURED
    if observed is None:
        return Status.UNAVAILABLE
    return Status.PASS if _OPS[comparator](observed, threshold) else Status.FAIL


@dataclass
class CheckResult:
    rule_id: str
    label: str
    group: str
    observed: Any
    threshold: Any
    comparator: str
    status: str
    mode: str
    source: str = ""
    value_status: str = ""
    detail: str = ""
    param: str | None = None
    extra: dict = field(default_factory=dict)

    @property
    def blocks(self) -> bool:
        return self.mode == RuleMode.ENFORCED and self.status == Status.FAIL

    @property
    def awaits(self) -> bool:
        # NOT_CONFIGURED (threshold undefined in the proposal) is reported in its own group; it neither blocks
        # nor passes. Rules that must hold a decision until a definition exists use UNAVAILABLE explicitly.
        return self.mode == RuleMode.ENFORCED and self.status == Status.UNAVAILABLE

    @property
    def shadow_fail(self) -> bool:
        return self.mode == RuleMode.SHADOW and self.status in (Status.FAIL, Status.UNAVAILABLE)

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id, "label": self.label, "group": self.group, "observed": _plain(self.observed),
            "threshold": _plain(self.threshold), "comparator": self.comparator, "status": self.status,
            "mode": self.mode, "source": self.source, "value_status": self.value_status, "detail": self.detail,
            "param": self.param, "blocks": self.blocks, "awaits": self.awaits, "shadow_fail": self.shadow_fail,
        }


def _plain(value):
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, (list, tuple)):
        return [_plain(v) for v in value]
    return value


def make(cfg: Config, param, rule_id, label, group, observed, threshold, comparator, status,
         detail="", mode=None) -> CheckResult:
    """A rule whose threshold is NOT_CONFIGURED (undefined in the proposal) can only await when enforced;
    it is never treated as a pass."""
    spec = cfg.spec(param) if param else {}
    return CheckResult(
        rule_id=rule_id, label=label, group=group, observed=observed, threshold=threshold,
        comparator=comparator, status=status, mode=mode or cfg.mode(param),
        source=spec.get("source", "Board structural rule" if not param else ""),
        value_status=("OVERRIDE" if spec.get("overridden") else spec.get("status", "STRUCTURAL")),
        detail=detail, param=param,
    )


def status_from_checks(checks) -> str:
    if any(c.blocks for c in checks):
        return "REJECTED"
    if any(c.awaits for c in checks):
        return "AWAITING"
    return "ELIGIBLE"
