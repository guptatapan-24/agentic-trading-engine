"""The written guide must stay true: numbers against the code, links against the website, nothing secret inside."""
import json
import re
from pathlib import Path

import pytest

from apps.intelligence.knowledge import sources

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT.parent / "Frontend" / "src"
CARDS = sources.system_cards() + sources.page_cards() + sources.glossary_cards()
BY_KEY = {c["key"]: f"{c['summary']}\n{c['body']}" for c in CARDS}


def test_every_card_is_complete_and_unique():
    assert len(BY_KEY) == len(CARDS) > 60
    for card in CARDS:
        assert card["title"] and card["summary"] and len(card["key"]) <= 96 and len(card["title"]) <= 160, card["key"]
        assert len(card["summary"]) < 420 and len(card["body"]) < 1500, card["key"]


def test_quoted_numbers_match_the_code():
    presets = json.loads((ROOT / "apps/strategies/risk_profile_presets.json").read_text())
    base, floors = presets["base"], {k: v["rps_entry_floor"] for k, v in presets["profiles"].items()}
    iv = {k: v["rps_iv_score_threshold"] for k, v in presets["profiles"].items()}
    exits = BY_KEY["exit-rules"]
    assert base["exit_expiry_day_time"] in exits and base["exit_expiry_eve_window_start"] in exits
    assert base["exit_stop_loss_fraction"] == 0.5 and "half of the largest possible loss" in exits
    for name, value in (("exit_profit_lock_capture", "90%"), ("exit_expiry_eve_lock_capture", "80%"),
                        ("exit_giveback_arm_capture", "70%"), ("exit_giveback_drop", "35 points")):
        assert f"{base[name] * 100:.0f}" == re.match(r"\d+", value).group() and value in exits
    assert floors == {"CONSERVATIVE": 35, "NEUTRAL": 38, "AGGRESSIVE": 35}, "update the risk-profiles card"
    assert iv["CONSERVATIVE"] == max(iv.values()) and iv["AGGRESSIVE"] == min(iv.values()), "update the risk-profiles card"
    assert f"{base['rps_breach_simulation_paths']:,}" in BY_KEY["breach-probability"]
    assert base["target_delta"] == -0.2 and base["strike_width"] == 100
    scorecard = (ROOT / "apps/scorecard/instances.py").read_text(encoding="utf-8")
    assert '"min_days_cagr": 350, "min_days_any": 90' in scorecard and '"min_trades": 20' in scorecard


def test_links_are_real_pages():
    links = {c["link"] for c in CARDS if c["link"]}
    assert "/dashboard" in links
    if not FRONTEND.exists():
        pytest.skip("the website code is not next to the backend here")
    routes = {"/" + r for r in re.findall(r'<Route path="([^":*]+)"', (FRONTEND / "routes/AppRoutes.tsx").read_text(encoding="utf-8"))}
    assert links <= routes, links - routes


def test_terms_are_the_same_as_on_the_screens():
    if not FRONTEND.exists():
        pytest.skip("the website code is not next to the backend here")
    text = (FRONTEND / "features/intelligence/glossary.ts").read_text(encoding="utf-8").split("GLOSSARY")[1].split("\n}\n")[0]
    screen = {k.replace("\\'", "'"): v.replace("\\'", "'") for k, v in re.findall(r"^  '((?:[^'\\]|\\.)*)': '((?:[^'\\]|\\.)*)',", text, re.M)}
    assert sources.glossary() == screen


def test_nothing_secret_or_internal_is_in_the_guide():
    text = "\n".join(p.read_text(encoding="utf-8") for p in sources.CONTENT.iterdir())
    for pattern in (r"https?://", r"\b[A-Z]+_[A-Z_]+\b", r"\bsk[-_]\w+", r"\b\d{1,3}(\.\d{1,3}){3}\b", r"SECRET|TOKEN|API_KEY", r"sha256", r"admin123"):
        assert not re.search(pattern, text), pattern
