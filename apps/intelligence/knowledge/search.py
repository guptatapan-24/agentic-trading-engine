"""Finds the right cards for a question: names first, then weighted word matching (BM25) over the whole card.

The knowledge base is a few hundred short, well-named cards, so this runs in memory, gives the same result on every
database and can be explained. No AI and no outside service.
"""
import math
import re
from collections import Counter

from apps.intelligence.models import KnowledgeCard

WORD = re.compile(r"[a-z0-9]+")
STOP = frozenset("""a about all am an and any are as at be been but by can could did do does doing for from get give got had has
have how i if in is it its just let like make many me mean means much my of on or our please should show so some tell than
that the their them then there these they this those to told us was we were what when where which who why will with would
you your""".split())
SYNONYMS = {
    "nifty50": "nifty", "profits": "profit", "pnl": "profit", "loss": "loss", "losing": "loss", "lost": "loss", "lose": "loss",
    "fee": "charge", "fees": "charge", "cost": "charge", "costs": "charge", "commission": "charge", "screen": "page", "tab": "page",
    "buying": "buy", "selling": "sell", "refused": "reject", "refuse": "reject", "denied": "reject", "declined": "reject",
    "close": "exit", "closes": "exit", "closing": "exit", "closed": "exit", "exited": "exit", "stoploss": "stop",
    "yearly": "annual", "year": "annual", "simulated": "paper", "virtual": "paper", "demo": "paper", "fake": "paper",
    "logged": "login", "signin": "login", "vol": "volatility", "dd": "drawdown", "opens": "open", "opened": "open",
}
WEIGHTS = {"title": 4.0, "aliases": 3.0, "summary": 1.5, "body": 1.0}
K1, B = 1.4, 0.6
NAME_BONUS, MIN_SCORE = 6.0, 2.0
MIN_COVERAGE = 0.4   # without a name match, a card must cover this share of the question's (rarity-weighted) words
DEFINITION = re.compile(r"^\s*(what\s+(is|are)|what's|whats|explain|define|meaning of)\b|\bmean(s|ing)?\b", re.I)
DEFINITION_BONUS = 3.0  # "what is X?" asks for the explanation of X, not for its results


def _stem(word):
    if word in SYNONYMS:
        return SYNONYMS[word]
    for suffix, replacement, keep in (("ies", "y", 3), ("ing", "", 4), ("ed", "", 4), ("es", "", 4), ("s", "", 3)):
        if word.endswith(suffix) and len(word) - len(suffix) >= keep and not word.endswith("ss"):
            word = word[: -len(suffix)] + replacement
            break
    return SYNONYMS.get(word, word[:-1] if word.endswith("e") and len(word) > 4 else word)


def words(text):
    return [_stem(w) for w in WORD.findall(text.lower().replace("'", "").replace("p&l", "profit"))]


def keywords(text):
    raw = WORD.findall(text.lower().replace("'", "").replace("p&l", "profit"))
    return [_stem(w) for w in raw if w not in STOP and len(w) > 1]


class Index:
    def __init__(self, cards):
        self.cards = list(cards)
        self.documents, self.names = [], []
        for card in self.cards:
            fields = {"title": card.title, "aliases": " ".join(card.aliases), "summary": card.summary, "body": card.body}
            counts = Counter()
            for field, text in fields.items():
                for word in keywords(text):
                    counts[word] += WEIGHTS[field]
            self.documents.append(counts)
            self.names.append([tuple(n) for n in (keywords(name) for name in [card.title, *card.aliases]) if n])
        self.lengths = [sum(d.values()) for d in self.documents]
        self.average = sum(self.lengths) / len(self.lengths) if self.lengths else 1
        self.frequency = Counter(word for d in self.documents for word in d)

    def _rarity(self, word):
        n = self.frequency.get(word, 0)
        return math.log(1 + (len(self.cards) - n + 0.5) / (n + 0.5)) if n else 0.0

    def find(self, question, limit=5, shelves=None):
        """[(card, score)] best first; empty when nothing really matches."""
        asked = keywords(question)
        if not asked:
            return []
        wanted, scored = set(asked), []
        unknown = math.log(1 + (len(self.cards) + 0.5) / 0.5)  # a word no card contains is as rare as it gets
        everything = sum(self._rarity(w) or unknown for w in wanted)
        definition = bool(DEFINITION.search(question))
        for card, counts, length, names in zip(self.cards, self.documents, self.lengths, self.names):
            if shelves and card.shelf not in shelves:
                continue
            score = sum(self._rarity(w) * counts[w] * (K1 + 1) / (counts[w] + K1 * (1 - B + B * length / self.average))
                        for w in wanted if w in counts)
            # A question that contains a card's whole name is about that card; longer names are stronger evidence.
            best = max((sum(self._rarity(w) for w in name) for name in names if set(name) <= wanted), default=0.0)
            if best:
                score += NAME_BONUS * best / (best + 4) + best * 0.5
                if definition and card.shelf == "SYSTEM":
                    score += DEFINITION_BONUS
            elif sum(self._rarity(w) for w in wanted if w in counts) < MIN_COVERAGE * everything:
                continue
            if score >= MIN_SCORE:
                scored.append((card, round(score, 3)))
        scored.sort(key=lambda item: (-item[1], item[0].key))
        return scored[:limit]


def load_index():
    return Index(KnowledgeCard.objects.filter(status="ACTIVE").order_by("key"))


def find(question, limit=5, shelves=None):
    return load_index().find(question, limit, shelves)
