"""CheckResult builders with mode, source and value status from the registry (reference section 3)."""
# Ported from the analysts' reference implementation finflock_strategy_engine.py (Strategy Engine v2.0.0).
# Quant logic is copied unchanged; every deliberate change is listed in docs/strategy-engine/QUANT_CHANGES.md.
from __future__ import annotations

import abc
import copy
import functools
import hashlib
import json
import logging
import math
import uuid
from dataclasses import asdict, dataclass, field
from datetime import date, datetime, time, timedelta, timezone
from enum import Enum
from typing import Any, Callable, Optional

import numpy as np
from .config import Config
from .models import CheckResult, CheckStatus, RuleMode


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/checks.py
"""Builds CheckResult records with mode, source and value status taken from the registry,
so every condition shown on the board is traceable to one registry entry."""


def compare(observed: Optional[float], threshold: Optional[float], comparator: str) -> CheckStatus:
    """Explicit comparison. Missing observed -> UNAVAILABLE; missing threshold -> NOT_CONFIGURED.
    Neither is ever converted into a PASS."""
    if threshold is None:
        return CheckStatus.NOT_CONFIGURED
    if observed is None:
        return CheckStatus.UNAVAILABLE
    ok = {">=": observed >= threshold, "<=": observed <= threshold, ">": observed > threshold,
          "<": observed < threshold, "==": observed == threshold}[comparator]
    return CheckStatus.PASS if ok else CheckStatus.FAIL


def make(cfg: Config, path: Optional[str], rule_id: str, label: str, group: str, observed: Any,
         threshold: Any, comparator: str, status: CheckStatus, detail: str = "",
         mode: Optional[RuleMode] = None) -> CheckResult:
    if path is None:
        source, vstatus, m = "Derived from inputs", "DERIVED", mode or RuleMode.INFO
    else:
        p = cfg.param(path)
        source, vstatus = p.source, p.status
        m = mode or cfg.mode(path)
    if status == CheckStatus.NOT_CONFIGURED and m == RuleMode.ENFORCED:
        # An undefined threshold cannot gate; it is surfaced as a gap instead of passing silently.
        m = RuleMode.SHADOW
        detail = (detail + " " if detail else "") + "Threshold undefined in proposal: shown as a gap, not counted as a pass."
    return CheckResult(rule_id=rule_id, label=label, group=group, observed=observed, threshold=threshold,
                       comparator=comparator, status=status, mode=m, source=source, value_status=vstatus,
                       detail=detail)
