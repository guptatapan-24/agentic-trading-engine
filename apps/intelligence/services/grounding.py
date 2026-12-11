"""Grounding validation (R3): nothing the model says reaches an operator unless it cites keys that exist,
quotes only numbers present in the evidence, and (for parameter advice) passes the real strategy plugin.

Item-level problems drop that item and are recorded; a problem in the headline text (verdict or summary) is
fatal for the whole response, which then goes to one repair retry and finally the deterministic fallback.
"""
import json
import re

from django.conf import settings

NUMBER = re.compile(r"(?<![\w.])[-+]?\d[\d,]*(?:\.\d+)?%?")
SMALL_INTS = {0.0, 1.0, 2.0, 3.0, 4.0, 5.0}  # ordinals and counts in prose ("two legs"); everything else must match
REL_TOL, ABS_TOL = 0.001, 0.011  # rounding to a whole number or one decimal is also accepted


def _to_float(token):
    token = token.replace(",", "").rstrip("%")
    try:
        return float(token)
    except ValueError:
        return None


def numbers_in(text):
    out = []
    for token in NUMBER.findall(str(text or "")):
        value = _to_float(token)
        if value is not None:
            out.append((abs(value), token.endswith("%")))
    return out


def allowed_numbers(facts):
    allowed = set()

    def add(value):
        allowed.add(abs(value))
        if abs(value) <= 1.5:
            allowed.add(abs(value) * 100.0)
        if abs(value) >= 1:
            allowed.add(abs(value) / 100.0)

    for key, value in facts.items():
        if (isinstance(value, bool) or value is None or key == "run_config.intent_note"
                or (key.startswith("operator.") and key.endswith(".note"))
                or (key.startswith("context.") and key.endswith((".title", ".reason")))
                or (key.startswith(("news.", "story.news.")) and key.endswith(".title"))):
            continue  # operator free text must never make a number "allowed"
        if isinstance(value, (int, float)):
            add(float(value))
        else:
            for number, _pct in numbers_in(value):
                add(number)
    return allowed


def _matches(number, allowed):
    if number in SMALL_INTS:
        return True
    return any(abs(number - a) <= max(ABS_TOL, REL_TOL * abs(a)) or number in (float(round(a)), round(a, 1))
               for a in allowed)


def bad_numbers(text, allowed):
    return [n for n, _pct in numbers_in(text) if not _matches(n, allowed)]


def _valid_refs(refs, facts):
    good = [r for r in (refs or []) if isinstance(r, str) and r in facts]
    bad = [r for r in (refs or []) if r not in good]
    return good, bad


def _loads(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def _same(a, b):
    try:
        return float(a) == float(b)
    except (TypeError, ValueError):
        return a == b


def _check_parameter(item, instance, plugin, defect_exists, sample_n, min_n):
    """Return (normalized_fields, errors). Uses the real plugin validation (merges defaults, cross-field rules)."""
    errors = []
    key = (item.get("parameter_key") or "").strip()
    properties = (instance.definition.parameter_schema or {}).get("properties") or {}
    if not key or key not in properties:
        return None, [f"parameter_key '{key}' is not in the strategy's parameter schema"]
    current = _loads(item.get("current_value"))
    proposed = _loads(item.get("proposed_value"))
    actual = (instance.parameters or {}).get(key, plugin.default_parameters.get(key))
    if not _same(current, actual):
        errors.append(f"current_value {current!r} does not match the instance's actual value {actual!r}")
    if _same(proposed, actual):
        errors.append("proposed_value equals the current value")
    merged = {**(instance.parameters or {}), key: proposed}
    try:
        plugin.validate_configuration(merged, instance.target_configuration)
    except Exception as exc:  # ValueError from schema or cross-field rules
        errors.append(f"proposed value rejected by the strategy: {str(exc)[:200]}")
    if errors:
        return None, errors
    # R5: a parameter change is only advice without a defect once there is a real sample; otherwise it is a hypothesis.
    force_hypothesis = (not defect_exists) and sample_n < min_n
    return {"current": actual, "proposed": proposed, "force_hypothesis": force_hypothesis}, []


def validate_review(parsed, facts, instance, plugin, defect_exists, sample_n):
    """Return (clean, rejected, fatal). `clean` has normalized mistakes/strengths/suggestions."""
    from apps.intelligence.models import MISTAKE_CATEGORIES

    min_n = int(getattr(settings, "INTELLIGENCE_MIN_EPISODES_FOR_SUGGESTION", 8))
    allowed = allowed_numbers(facts)
    rejected, fatal = [], []
    for field in ("verdict", "summary"):
        bad = bad_numbers(parsed.get(field), allowed)
        if bad:
            fatal.append(f"{field} quotes numbers not in the evidence: {sorted(set(bad))[:5]}")
    clean = {k: parsed.get(k) for k in ("verdict", "process_grade", "outcome_class", "summary", "confidence",
                                        "lesson_proposals", "open_questions")}
    clean["mistakes"], clean["strengths"], clean["suggestions"] = [], [], []

    for index, item in enumerate(parsed.get("mistakes") or []):
        refs, bad_refs = _valid_refs(item.get("evidence_refs"), facts)
        reasons = []
        if item.get("category") not in MISTAKE_CATEGORIES:
            reasons.append("unknown category")
        if not refs and item.get("category") != "NONE":
            reasons.append("no valid evidence key cited")
        bad = bad_numbers(item.get("description"), allowed)
        if bad:
            reasons.append(f"quotes numbers not in the evidence: {sorted(set(bad))[:3]}")
        if reasons:
            rejected.append({"item": f"mistakes[{index}]", "reasons": reasons, "invalid_refs": bad_refs})
            continue
        clean["mistakes"].append({**item, "evidence_refs": refs})

    for index, item in enumerate(parsed.get("strengths") or []):
        refs, bad_refs = _valid_refs(item.get("evidence_refs"), facts)
        bad = bad_numbers(item.get("description"), allowed)
        if not refs or bad:
            rejected.append({"item": f"strengths[{index}]", "invalid_refs": bad_refs,
                             "reasons": (["no valid evidence key cited"] if not refs else [])
                             + ([f"quotes numbers not in the evidence: {sorted(set(bad))[:3]}"] if bad else [])})
            continue
        clean["strengths"].append({**item, "evidence_refs": refs})

    for index, item in enumerate(parsed.get("suggestions") or []):
        refs, bad_refs = _valid_refs(item.get("evidence_refs"), facts)
        reasons = []
        if not refs:
            reasons.append("no valid evidence key cited")
        for text_field in ("rationale", "expected_effect", "risk_of_change", "evidence_needed"):
            bad = bad_numbers(item.get(text_field), allowed)
            if bad:
                reasons.append(f"{text_field} quotes numbers not in the evidence: {sorted(set(bad))[:3]}")
        normalized = dict(item, evidence_refs=refs)
        if item.get("kind") == "PARAMETER" and not reasons:
            fields, errors = _check_parameter(item, instance, plugin, defect_exists, sample_n, min_n)
            if errors:
                reasons.extend(errors)
            else:
                normalized.update(current_value=fields["current"], proposed_value=fields["proposed"])
                if fields["force_hypothesis"]:
                    normalized["is_hypothesis"] = True
        elif item.get("kind") != "PARAMETER":
            normalized.update(parameter_key="", current_value=None, proposed_value=None)
        if reasons:
            rejected.append({"item": f"suggestions[{index}]", "reasons": reasons, "invalid_refs": bad_refs})
            continue
        clean["suggestions"].append(normalized)
    return clean, rejected, fatal


# ---- plain-English explanation (prompt v4, contract §3) -------------------------------------------------
# Internal fact-key prefixes must never appear in operator-facing text.
BANNED_KEY = re.compile(r"(?<![A-Za-z0-9_])(?:opt|margin|exec|outcome|ctx|story|metrics|analyzer|params|news|session)\.[a-z_]")
# Causal wording; rejected when the sentence is about news or an event (R19: news is exposure, not proof of cause).
CAUSAL = re.compile(r"\b(?:caused|causes|cause|causing|because of|due to|led to|leads to|triggered|triggers|drove|drives|driven by|"
                    r"resulted in|on the back of|thanks to|sparked|prompted)\b", re.IGNORECASE)
NEWS_WORDS = re.compile(r"\b(?:news|headlines?|announcements?|announced|RBI|Fed|auction|policy|events?|releases?|budget|"
                        r"inflation|CPI|GDP|rate decision|statement|report(?:ed)?|story|stories)\b", re.IGNORECASE)
HEADLINE_MAX_WORDS = 25
WHY_MAX_WORDS = 25
NEXT_TIME_MAX_WORDS = 20


def has_internal_key(text):
    return bool(BANNED_KEY.search(str(text or "")))


def causal_about_news(text, reason_code=None):
    from .explain import NEWS_CODES

    text = str(text or "")
    if not CAUSAL.search(text):
        return False
    return reason_code in NEWS_CODES or bool(NEWS_WORDS.search(text))


def text_problems(text, allowed, *, max_words=None, reason_code=None):
    """Problems with one operator-facing sentence: invented numbers, internal keys, causal news wording, length."""
    from .explain import words

    problems = []
    if not str(text or "").strip():
        return ["empty text"]
    bad = bad_numbers(text, allowed)
    if bad:
        problems.append(f"quotes numbers not in the evidence: {sorted(set(bad))[:3]}")
    if has_internal_key(text):
        problems.append("contains an internal key name")
    if causal_about_news(text, reason_code):
        problems.append("says news caused something (use during/after)")
    if max_words and words(text) > max_words:
        problems.append(f"longer than {max_words} words")
    return problems


def validate_explain(explain, facts, story, *, expect=True):
    """Return (clean or None, rejected, headline_errors).

    `why` items are checked one by one and dropped individually: `reason_code` must be one of the story's reasons,
    `direction` must equal that reason's direction (a `data` reason is written as neutral), the text must quote only
    numbers in the facts, name no internal key, not claim that news caused anything, and stay short. A problem in the
    headline (or a missing block when one was expected) is returned in `headline_errors`: the caller repairs once and
    then uses the TEMPLATE explanation. The verdict is the story's own (code computes, the model only words it)."""
    from .explain import EXPLAIN_WHY_MAX, NEXT_TIME_MAX, VERDICTS, story_reasons

    if not isinstance(explain, dict):
        return None, [], (["explain block missing"] if expect else [])
    allowed = allowed_numbers(facts)
    rejected, headline_errors = [], []
    headline = explain.get("headline")
    problems = text_problems(headline, allowed, max_words=HEADLINE_MAX_WORDS)
    if problems:
        headline_errors.append("explain.headline " + "; ".join(problems))
    reasons = story_reasons(story)
    by_code = {}
    for index, reason in enumerate(reasons):
        by_code.setdefault(reason["code"], (index, reason))
    why, seen = [], set()
    for index, item in enumerate(explain.get("why") or []):
        if not isinstance(item, dict):
            rejected.append({"item": f"explain.why[{index}]", "reasons": ["not an object"]})
            continue
        code = item.get("reason_code")
        reasons_bad = []
        if code not in by_code:
            reasons_bad.append(f"reason_code {code!r} is not one of the story's reasons")
        else:
            expected = by_code[code][1].get("direction")
            expected = "neutral" if expected == "data" else expected
            if item.get("direction") != expected:
                reasons_bad.append(f"direction {item.get('direction')!r} does not match the story ({expected})")
        if code in seen:
            reasons_bad.append("duplicate reason_code")
        reasons_bad += text_problems(item.get("text"), allowed, max_words=WHY_MAX_WORDS, reason_code=code)
        if reasons_bad:
            refs_given = [r for r in (item.get("evidence_refs") or []) if isinstance(r, str)]
            rejected.append({"item": f"explain.why[{index}]", "reasons": reasons_bad,
                             "invalid_refs": [r for r in refs_given if r not in facts]})
            continue
        seen.add(code)
        refs, _bad = _valid_refs(item.get("evidence_refs"), facts)
        own = f"story.reasons.{by_code[code][0]}.code"
        if own not in refs:
            refs.append(own)
        why.append({"text": str(item["text"]).strip(), "direction": item["direction"], "reason_code": code, "evidence_refs": refs})
        if len(why) >= EXPLAIN_WHY_MAX:
            break
    next_time = []
    for index, line in enumerate(explain.get("next_time") or []):
        problems = text_problems(line, allowed, max_words=NEXT_TIME_MAX_WORDS)
        if problems:
            rejected.append({"item": f"explain.next_time[{index}]", "reasons": problems})
            continue
        next_time.append(str(line).strip())
        if len(next_time) >= NEXT_TIME_MAX:
            break
    note = str(explain.get("analyst_note") or "").strip()
    if note:
        problems = text_problems(note, allowed)
        if problems:
            rejected.append({"item": "explain.analyst_note", "reasons": problems})
            note = ""
    story_verdict = ((story or {}).get("verdict") or {}).get("code")
    verdict = story_verdict if story_verdict in VERDICTS else explain.get("verdict") if explain.get("verdict") in VERDICTS else "NOT_ENOUGH_INFO"
    if headline_errors:
        return None, rejected, headline_errors
    return {"headline": str(headline).strip(), "verdict": verdict, "why": why, "next_time": next_time,
            "analyst_note": note, "source": "AI"}, rejected, []
