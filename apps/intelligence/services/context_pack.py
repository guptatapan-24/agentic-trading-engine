"""Builds the small, labelled pack the AI receives for one question. Never a dump: best cards first, summaries before
details, and a fixed size. Everything in it is data for the AI, not instructions."""
from apps.intelligence.knowledge.builder import estimate_tokens
from apps.intelligence.knowledge.search import find
from apps.intelligence.services.evidence import sanitize_text

DEFAULT_TOKENS = 2500


def _block(card, with_body):
    text = card.summary + (f"\n{card.body}" if with_body and card.body else "")
    head = f"[{card.key}] {card.title} (source: {card.source}; as of {card.as_of:%d %b %Y}{'; page: ' + card.link if card.link else ''})"
    return head + "\n" + "\n".join(sanitize_text(line, 900) for line in text.splitlines())


def build(question, *, max_tokens=DEFAULT_TOKENS, limit=6, shelves=None):
    """{"text", "cards": [{key, title, link}], "tokens"}. An empty pack means: we have nothing about this."""
    found = [card for card, _ in find(question, limit, shelves)]
    blocks, used = {}, 0
    for with_body in (False, True):  # every summary first, then details for the best cards while there is room
        for card in found:
            block = _block(card, with_body)
            extra = estimate_tokens(block) - (estimate_tokens(blocks[card.key]) if card.key in blocks else 0)
            if used + extra <= max_tokens and (with_body is False or card.key in blocks):
                blocks[card.key] = block
                used += extra
    kept = [card for card in found if card.key in blocks]
    return {"text": "\n\n".join(blocks[c.key] for c in kept), "tokens": used,
            "cards": [{"key": c.key, "title": c.title, "link": c.link} for c in kept]}
