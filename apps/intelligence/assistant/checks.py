"""Checks every sentence of an Assistant answer before anyone sees it (R3, R20).

A sentence may quote only numbers found in the facts it cites, may not name internal keys, may not say news caused
something, may not give buy or sell advice or promise a result, and may link only to our own pages.
"""
import re
from datetime import date, datetime

from apps.intelligence.services import grounding
from apps.intelligence.services.market_day import IST

ISO_TIME = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}")
ISO_DAY = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ADVICE = re.compile(
    r"\b(?:you should|you must|i recommend|we recommend|i suggest|i advise|we advise|my advice)\b[^.]{0,40}?\b(?:buy|sell|short|go long|"
    r"enter|exit|close|open|add|increase|reduce|put money|invest|trade)\b|\b(?:buy|sell) now\b|\bstrong (?:buy|sell)\b",
    re.IGNORECASE)
PROMISE = re.compile(
    r"\b(?:guarantee[ds]?|certain(?:ly)? to|sure to|risk[- ]free|can(?:no|')t lose|will (?:definitely |surely )?"
    r"(?:rise|fall|go up|go down|drop|rally|crash|make|earn|lose|gain|profit|return|win|beat))\b", re.IGNORECASE)
LINK = re.compile(r"(?<![\w/])/(?:[a-z0-9-]+)(?:/[a-z0-9-]+)*(?:\?[\w=&.%-]*)?", re.IGNORECASE)
MAX_BLOCK_WORDS = 90
NOW_ORDER = re.compile(r"\b(?:clos(?:e|es|ing)|exit(?:s|ing)?|sell(?:s|ing)?|buy(?:s|ing)?|squar(?:e|ing) off|book(?:s|ing)?|roll(?:s|ing)?|"
                       r"adjust(?:s|ing)?|hedg(?:e|es|ing))\b[^.]{0,40}\b(?:now|today|immediately|right away|"
                       r"this trade|the open trade|before expiry|tomorrow)\b", re.IGNORECASE)


def sanitize_title(value):
    text = " ".join(str(value or "").split())[:60]
    return text if text and not LINK.search(text) and not grounding.has_internal_key(text) else ""


def readable(value):
    """The same facts with times as people read them in India: "17 Dec 2026, 10:15 IST" and "17 Dec 2026"."""
    if isinstance(value, dict):
        return {k: readable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [readable(v) for v in value]
    if isinstance(value, datetime):
        value = value.isoformat()
    if isinstance(value, date):
        value = value.isoformat()
    if isinstance(value, str):
        if ISO_TIME.match(value):
            try:
                moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return value
            if moment.tzinfo is not None:
                moment = moment.astimezone(IST)
            return f"{moment:%d %b %Y}, {moment:%H:%M} IST"
        if ISO_DAY.match(value):
            try:
                return f"{date.fromisoformat(value):%d %b %Y}"
            except ValueError:
                return value
    return value


def flatten(value, prefix=""):
    out = {}
    if isinstance(value, dict):
        for k, v in value.items():
            out.update(flatten(v, f"{prefix}.{k}" if prefix else str(k)))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            out.update(flatten(v, f"{prefix}.{i}"))
    else:
        out[prefix] = value
    return out


def allowed_for(found, cited=None):
    """Numbers that sentences citing `cited` (fact ids) may quote. No citation: every fact counts."""
    picked = [f for fid, f in found.items() if not cited or fid in cited]
    numbers = set()
    for item in picked:
        flat = flatten(item["data"], "data")
        flat["title"], flat["as_of"] = item["title"], item["as_of"]
        numbers |= grounding.allowed_numbers({k: v for k, v in flat.items() if not k.endswith(("link", "url"))})
    return numbers


def links_in(found, page_links):
    """Every link the answer may use: our page guide, and links the facts themselves carry."""
    allowed = set(page_links)
    for item in found.values():
        if item.get("link"):
            allowed.add(item["link"])
        for key, value in flatten(item["data"]).items():
            if key.split(".")[-1] == "link" and isinstance(value, str) and value.startswith("/"):
                allowed.add(value)
    return allowed


def sentence_problems(text, allowed_numbers, *, max_words=MAX_BLOCK_WORDS):
    problems = grounding.text_problems(text, allowed_numbers, max_words=max_words)
    if ADVICE.search(text or ""):
        problems.append("gives trading advice")
    if PROMISE.search(text or ""):
        problems.append("promises a result")
    if any(len(link) > 2 for link in LINK.findall(text or "")):
        problems.append("writes a link into the text (use the open field)")
    return problems


def check(parsed, found, page_links, *, drop_bad_blocks=False):
    """(clean answer or None, problems). Bad follow-ups are dropped; a bad sentence makes the whole answer go back for repair.
    With drop_bad_blocks (after the repair round), a detail paragraph that still fails is left out instead (R20: only checked
    text is shown); the headline answer must still pass, and at least one paragraph must remain when there were any."""
    if drop_bad_blocks:
        keep = []
        for block in parsed.get("blocks") or []:
            cited = [s for s in block.get("sources") or [] if s in found]
            unknown = [s for s in block.get("sources") or [] if s not in found]
            if not unknown and not sentence_problems((block.get("text") or "").strip(), allowed_for(found, cited) if cited else allowed_for(found)):
                keep.append(block)
        if parsed.get("blocks") and not keep:
            return None, ["blocks: no paragraph could be checked"]
        parsed = {**parsed, "blocks": keep}
    problems = []
    every = allowed_for(found)
    head = (parsed.get("answer") or "").strip()
    for p in sentence_problems(head, every, max_words=40):
        problems.append(f"answer: {p}")
    blocks = []
    for i, block in enumerate(parsed.get("blocks") or []):
        cited = [s for s in block.get("sources") or [] if s in found]
        unknown = [s for s in block.get("sources") or [] if s not in found]
        if unknown:
            problems.append(f"blocks[{i}]: cites facts that do not exist: {unknown[:3]}")
        text = (block.get("text") or "").strip()
        for p in sentence_problems(text, allowed_for(found, cited) if cited else every):
            problems.append(f"blocks[{i}]: {p}")
        blocks.append({"title": sanitize_title(block.get("title")), "text": text, "sources": cited})
    suggestions = []
    for item in parsed.get("suggestions") or []:
        text = (item.get("text") or "").strip() if isinstance(item, dict) else ""
        cited = [s for s in (item.get("sources") or []) if s in found] if isinstance(item, dict) else []
        # An idea to test, never an order on a live trade: a failing suggestion is dropped, it does not sink the answer.
        if text and not NOW_ORDER.search(text) and not sentence_problems(text, allowed_for(found, cited) if cited else every, max_words=60):
            suggestions.append({"text": text, "sources": cited})
    followups = [f.strip() for f in parsed.get("followups") or [] if isinstance(f, str) and f.strip()
                 and not grounding.bad_numbers(f, every) and not ADVICE.search(f) and len(f) <= 120][:3]
    target = parsed.get("open") or None
    if target:
        link = str(target.get("link") or "")
        if link not in links_in(found, page_links):
            problems.append(f"open: the link {link[:60]} is not one of our pages")
    missing = [m.strip() for m in parsed.get("missing") or [] if isinstance(m, str) and m.strip()][:4]
    for m in missing:
        if grounding.bad_numbers(m, every) or grounding.has_internal_key(m):
            problems.append("missing: names a number or an internal key")
    if problems:
        return None, problems
    return {"answer": head, "blocks": blocks, "suggestions": suggestions[:3], "followups": followups, "missing": missing,
            "open": {"link": target["link"], "label": str(target.get("label") or "Open")[:40]} if target else None}, []
