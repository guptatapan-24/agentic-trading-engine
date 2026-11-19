"""Rule registry access and rollout-stage rule modes (reference section 2)."""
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
from .models import RuleMode


# PRESERVED FROM THE DEPLOYED BOARD: strategy_selection/config.py
"""Configuration and rule-mode resolution.

Purpose : load the rule registry (config/thresholds.json), apply user overrides and
          decide for each rule whether it is ENFORCED, SHADOW or RETIRED at the
          selected rollout stage (Improvement Plan, Section 11 roadmap).
Inputs  : registry dict (from a ConfigRepository), rollout_stage (0-3), run_mode,
          overrides {"group.param": value}.
Outputs : Config object with param() / mode() accessors.
Depends : models.
Errors  : an override that is not one of the proposal's test values raises
          ConfigError - the board never accepts invented thresholds.
"""


RUN_MODES = ("SHADOW", "PAPER_HANDOFF")


class ConfigError(ValueError):
    pass


@dataclass
class Param:
    path: str
    value: Any
    status: str
    source: str
    phase: Optional[int]
    retire_at_stage: Optional[int]
    test_values: Optional[list]
    options: Optional[list]


class Config:
    def __init__(self, registry: dict, rollout_stage: Optional[int] = None,
                 run_mode: Optional[str] = None, overrides: Optional[dict] = None):
        self.registry = copy.deepcopy(registry)
        self.version = registry.get("version", "unknown")
        self.rollout_stage = int(registry.get("rollout_stage_default", 1) if rollout_stage is None else rollout_stage)
        if self.rollout_stage not in (0, 1, 2, 3):
            raise ConfigError("rollout_stage must be 0-3 (roadmap phases)")
        self.run_mode = run_mode or registry.get("run_mode_default", "SHADOW")
        if self.run_mode not in RUN_MODES:
            raise ConfigError(f"run_mode must be one of {RUN_MODES}")
        self.overrides = {}
        for path, value in (overrides or {}).items():
            self._apply_override(path, value)

    # ------------------------------------------------------------------ access
    def _node(self, path: str) -> dict:
        node: Any = self.registry
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                raise ConfigError(f"unknown parameter {path}")
            node = node[part]
        if not isinstance(node, dict) or "value" not in node:
            raise ConfigError(f"{path} is not a parameter")
        return node

    def param(self, path: str) -> Param:
        n = self._node(path)
        return Param(path, n.get("value"), n.get("status", "UNKNOWN"), n.get("source", ""),
                     n.get("phase"), n.get("retire_at_stage"), n.get("test_values"), n.get("options"))

    def value(self, path: str) -> Any:
        return self._node(path)["value"]

    def profile(self, name: str) -> dict:
        p = self.registry["profiles"].get(name)
        if p is None:
            raise ConfigError(f"unknown profile {name}")
        return p

    def mode(self, path: str) -> RuleMode:
        """ENFORCED when phase <= stage < retire_at_stage, RETIRED once replaced, else SHADOW."""
        p = self.param(path)
        if p.phase is None:
            return RuleMode.INFO
        if p.retire_at_stage is not None and self.rollout_stage >= p.retire_at_stage:
            return RuleMode.RETIRED
        return RuleMode.ENFORCED if p.phase <= self.rollout_stage else RuleMode.SHADOW

    # --------------------------------------------------------------- overrides
    def _apply_override(self, path: str, value: Any) -> None:
        node = self._node(path)
        allowed = node.get("test_values") or node.get("options")
        if path == "quality.tqs_validated" and isinstance(value, bool):
            allowed = [True, False]
        if not allowed:
            raise ConfigError(f"{path} has no proposal test values; it cannot be overridden from the board "
                              f"(status {node.get('status')})")
        if value not in allowed:
            raise ConfigError(f"{path}={value!r} is not a proposal test value {allowed}")
        node["value"] = value
        self.overrides[path] = value

    def describe(self) -> list:
        """Flat list of every parameter for the Configuration tab and the audit record."""
        out = []

        def walk(node, prefix):
            for k, v in node.items():
                if k.startswith("_") or not isinstance(v, dict):
                    continue
                path = f"{prefix}.{k}" if prefix else k
                if "value" in v:
                    p = self.param(path)
                    out.append({
                        "path": path, "value": p.value, "status": p.status, "source": p.source,
                        "phase": p.phase, "retire_at_stage": p.retire_at_stage,
                        "test_values": p.test_values, "options": p.options,
                        "mode": self.mode(path).value, "overridden": path in self.overrides,
                    })
                elif path != "profiles":
                    walk(v, path)
        walk(self.registry, "")
        return out


_REGISTRY_PATH = __import__("os").path.join(__import__("os").path.dirname(__file__), "registry.json")


def load_registry(profiles: Optional[dict] = None) -> dict:
    """The analysts' rule registry (registry.json, verbatim) with the risk profiles taken from the terminal's live
    `risk_profile_presets.json` when supplied (wiring fix: the registry copy predates the 17 Nov 2026 CONSERVATIVE
    change; see QUANT_CHANGES.md). Every profile keeps its source."""
    with open(_REGISTRY_PATH, encoding="utf-8") as f:
        registry = json.load(f)
    if profiles:
        src = registry["profiles"].get("_source", "")
        registry["profiles"] = {name: {k: profiles[name][k] for k in ("rps_entry_floor", "rps_iv_score_threshold",
                                                                    "rps_tqs_threshold")}
                                for name in ("CONSERVATIVE", "NEUTRAL", "AGGRESSIVE") if name in profiles}
        registry["profiles"]["_source"] = ("apps/strategies/risk_profile_presets.json (EXISTING_CONFIG, read at run time). "
                                           + src.split(". ", 1)[-1])
    return registry
