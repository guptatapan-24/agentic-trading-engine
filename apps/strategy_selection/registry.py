"""Rule registry for the Strategy Selection board (board rules only; the engine's own gates are untouched).

`Config.mode(path)` decides how a rule acts at the chosen rollout stage (Improvement Plan s11 roadmap):
ENFORCED when phase <= stage < retire_stage, SHADOW when phase > stage, RETIRED from retire_stage on,
INFO when the parameter has no phase. Overrides from the screen are restricted to the parameter's listed
`test_values` / `options`; anything else raises ConfigRejected (API code CONFIG_REJECTED).
"""
from __future__ import annotations

import copy
import json
from functools import lru_cache
from pathlib import Path

RULES_PATH = Path(__file__).with_name("rules.json")
RUN_MODES = ("SHADOW",)  # Approved 2026-11-16: shadow only, no handoff in this release.
STAGES = (0, 1, 2, 3)


class ConfigRejected(ValueError):
    code = "CONFIG_REJECTED"


class RuleMode:
    ENFORCED = "ENFORCED"
    SHADOW = "SHADOW"
    RETIRED = "RETIRED"
    INFO = "INFO"


@lru_cache(maxsize=1)
def _registry() -> dict:
    return json.loads(RULES_PATH.read_text(encoding="utf-8"))


def rules_version() -> str:
    return _registry()["version"]


def _allowed(spec: dict):
    allowed = spec.get("test_values") or spec.get("options")
    return list(allowed) if allowed else None


class Config:
    def __init__(self, *, rollout_stage=None, run_mode=None, overrides=None, profiles=None):
        reg = _registry()
        self.rollout_stage = reg["rollout_stage_default"] if rollout_stage is None else int(rollout_stage)
        if self.rollout_stage not in STAGES:
            raise ConfigRejected(f"rollout_stage must be one of {STAGES}")
        self.run_mode = run_mode or reg["run_mode_default"]
        if self.run_mode not in RUN_MODES:
            raise ConfigRejected(f"run_mode must be one of {RUN_MODES}")
        self.version = reg["version"]
        self._params = copy.deepcopy(reg["parameters"])
        self.overrides = {}
        for path, value in (overrides or {}).items():
            spec = self._params.get(path)
            if spec is None:
                raise ConfigRejected(f"Unknown parameter {path}")
            allowed = _allowed(spec)
            if allowed is None or value not in allowed:
                raise ConfigRejected(f"{path}={value!r} is not one of the listed test values {allowed}")
            spec["value"] = value
            spec["overridden"] = True
            self.overrides[path] = value
        # Profile floors come from the engine's own presets (risk_profile_presets.json), never duplicated here.
        self.profiles = profiles or {}

    def value(self, path):
        return self._params[path]["value"]

    def spec(self, path):
        return self._params[path]

    def mode(self, path) -> str:
        if path is None:
            return RuleMode.ENFORCED
        spec = self._params[path]
        phase = spec.get("phase")
        if phase is None:
            return RuleMode.INFO
        retire = spec.get("retire_stage")
        if retire is not None and self.rollout_stage >= retire:
            return RuleMode.RETIRED
        return RuleMode.ENFORCED if phase <= self.rollout_stage else RuleMode.SHADOW

    def parameters(self):
        rows = []
        for path, spec in self._params.items():
            rows.append({
                "path": path, "value": spec["value"], "status": spec["status"], "phase": spec.get("phase"),
                "retire_stage": spec.get("retire_stage"), "mode": self.mode(path), "source": spec.get("source", ""),
                "test_values": _allowed(spec), "overridden": bool(spec.get("overridden")),
            })
        return rows
