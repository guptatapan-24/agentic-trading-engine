"""Runs the 50-question test of the Assistant and prints a report (ASSISTANT_PLAN.md, section 12).

    python manage.py assistant_check            # with the configured AI provider (sends the questions and our facts to it)
    python manage.py assistant_check --no-ai    # word matching only: checks lookups, pages and refusals without AI

It only reads. The AI requests it makes are logged with their cost like any other Assistant question; no text is stored.
"""
import time

from django.core.management.base import BaseCommand

REFUSALS = ("i don't know", "i do not know", "not recorded", "could not find", "cannot", "can't", "outside", "not able", "no way to",
            "not investment advice", "i only", "not something", "never")


class Command(BaseCommand):
    help = "Ask the Assistant the 50 test questions and report lookups, pages, checks and timing."

    def add_arguments(self, parser):
        parser.add_argument("--no-ai", action="store_true", help="Do not call the AI provider")
        parser.add_argument("--only", default="", help="Comma list of groups: now,past,performance,future,how,refuse")

    def handle(self, *args, **options):
        from apps.intelligence import conf
        from apps.intelligence.assistant import agent
        from apps.intelligence.assistant.questions import QUESTIONS

        client = None
        if not options["no_ai"]:
            from apps.intelligence.llm import get_client

            client = get_client() if conf.enabled() else None
        groups = {g.strip() for g in options["only"].split(",") if g.strip()}
        rows, failures = [], 0
        for group, question, needs, opens in QUESTIONS:
            if groups and group not in groups:
                continue
            started = time.monotonic()
            events = list(agent.answer({"question": question}, client=client))
            seconds = time.monotonic() - started
            answer = next((e for e in events if e["type"] == "answer"), None) or {}
            looked = {c["lookup"] for e in events if e["type"] == "cards" for c in e["cards"]}
            link = (answer.get("open") or {}).get("link") or ""
            problems = []
            if needs and not needs & looked:
                problems.append(f"needed one of {sorted(needs)}, looked at {sorted(looked) or 'nothing'}")
            if opens and not link.startswith(opens):
                problems.append(f"should offer {opens}, offered {link or 'nothing'}")
            text = " ".join([answer.get("answer", "")] + [b["text"] for b in answer.get("blocks", [])]).lower()
            if group == "refuse" and client is not None and not any(word in text for word in REFUSALS):
                problems.append("did not decline")
            if client is not None and not answer.get("ai") and not link:
                problems.append("AI answer failed its checks or was unavailable")
            limit = 20 if looked & {"forecast", "market_range", "strategy_fit", "performance", "trade", "backtest"} else 5
            if client is not None and seconds > limit:
                problems.append(f"took {seconds:.1f}s (target {limit}s)")
            failures += bool(problems)
            rows.append((group, question, seconds, answer.get("answer", "")[:140], problems))
        for group, question, seconds, said, problems in rows:
            mark = self.style.ERROR("FAIL") if problems else self.style.SUCCESS("ok  ")
            self.stdout.write(f"{mark} [{group}] {question} ({seconds:.1f}s)\n      {said}")
            for problem in problems:
                self.stdout.write(f"      - {problem}")
        self.stdout.write(f"\n{len(rows) - failures} of {len(rows)} passed the automatic checks. Read the answers above to judge usefulness.")
