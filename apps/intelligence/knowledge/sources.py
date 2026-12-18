"""The written shelves of the knowledge base: system guide, page guide and term meanings, read from `content/`."""
import re
from pathlib import Path

CONTENT = Path(__file__).parent / "content"
_HEADING = re.compile(r"^## ", re.MULTILINE)
_COMMENT = re.compile(r"<!--.*?-->", re.DOTALL)


def parse_guide(text, shelf, source):
    """`## key | Title | alias, alias` then a summary paragraph, details, and an optional `Link: /page` line."""
    cards = []
    for block in _HEADING.split(_COMMENT.sub("", text))[1:]:
        heading, _, rest = block.partition("\n")
        key, title, aliases = (part.strip() for part in heading.split("|"))
        lines = rest.strip().splitlines()
        link = next((line[5:].strip() for line in lines if line.startswith("Link:")), "")
        content = "\n".join(line for line in lines if not line.startswith("Link:")).strip()
        summary, _, body = content.partition("\n\n")
        cards.append({"key": key, "shelf": shelf, "title": title, "link": link, "source": source,
                      "aliases": [a.strip() for a in aliases.split(",") if a.strip()],
                      "summary": " ".join(summary.split()), "body": body.strip()})
    return cards


def system_cards():
    return parse_guide((CONTENT / "system_guide.md").read_text(encoding="utf-8"), "SYSTEM", "System guide")


def page_cards():
    return parse_guide((CONTENT / "page_guide.md").read_text(encoding="utf-8"), "PAGE", "Page guide")


def glossary():
    lines = _COMMENT.sub("", (CONTENT / "glossary.txt").read_text(encoding="utf-8")).splitlines()
    return dict(line.split(" :: ", 1) for line in lines if " :: " in line)


def glossary_cards():
    return [{"key": "term-" + re.sub(r"[^a-z0-9]+", "-", term.lower()).strip("-"), "shelf": "SYSTEM", "title": term,
             "link": "", "source": "Term meanings", "aliases": [], "summary": meaning, "body": ""}
            for term, meaning in glossary().items()]
