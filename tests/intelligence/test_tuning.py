"""Intelligence v2 phase 6: chat never takes the last AI slot, so trade reviews are never delayed by chat."""
import threading

import pytest

from apps.intelligence.llm import runner
from apps.intelligence.llm.base import LlmClient, LlmResult, LlmUsage
from apps.intelligence.llm.limiter import ConcurrencyLimiter
from apps.intelligence.models import LlmRunLog

SCHEMA = {"type": "object", "required": ["ok"], "properties": {"ok": {"type": "boolean"}}}


def local_limiter(name, size):
    limiter = ConcurrencyLimiter(name, max_concurrency=size)
    limiter._redis_failed = True  # per-process slots, no Redis in tests
    return limiter


class Slow(LlmClient):
    """Holds a slot of its own shared limiter while it waits for `release`, like a real provider call."""
    provider = "slowfake"

    def __init__(self, limiter):
        self.limiter, self.inside, self.release = limiter, threading.Semaphore(0), threading.Event()

    def generate_json(self, system, user, schema, model):
        with self.limiter.slot(wait_seconds=5):
            self.inside.release()
            self.release.wait(5)
        return LlmResult(parsed={"ok": True}, raw_text="{}", usage=LlmUsage(10, 2), model=model, latency_ms=1)


LOGS = []


@pytest.fixture(autouse=True)
def _fresh(monkeypatch, settings):
    settings.INTELLIGENCE_DAILY_BUDGET_USD = 0
    LOGS.clear()
    monkeypatch.setattr(runner, "_log_chat", lambda client, scope, model, status, **kw: LOGS.append((scope, status, kw.get("code"))))
    monkeypatch.setattr(runner, "_chat_limiters", {})
    monkeypatch.setattr(runner, "CHAT_WAIT_SECONDS", 0.3)
    monkeypatch.setattr(ConcurrencyLimiter, "_client", lambda self: None)


def ask(client, results):
    results.append(runner.run_chat_json(client=client, scope="CHAT", system="s", user="u", schema=SCHEMA, model="m")[0])


def test_chat_leaves_one_slot_free_for_reviews():
    client = Slow(local_limiter("shared-test", 3))
    results = []
    threads = [threading.Thread(target=ask, args=(client, results)) for _ in range(3)]
    for t in threads:
        t.start()
    assert client.inside.acquire(timeout=5) and client.inside.acquire(timeout=5)
    assert not client.inside.acquire(timeout=0.6)   # the third chat call waits for a chat slot and gives up
    with client.limiter.slot(wait_seconds=0.1):     # a trade review still gets a slot at once
        pass
    client.release.set()
    for t in threads:
        t.join(5)
    assert sorted(results, key=bool) == [None, {"ok": True}, {"ok": True}]
    assert sorted(LOGS, key=str) == sorted([("CHAT", LlmRunLog.Status.ERROR, "BUSY"), ("CHAT", LlmRunLog.Status.OK, None),
                                            ("CHAT", LlmRunLog.Status.OK, None)], key=str)


def test_clients_without_a_limiter_are_not_gated():
    class Plain(LlmClient):
        provider = "fake"

        def generate_json(self, system, user, schema, model):
            return LlmResult(parsed={"ok": True}, raw_text="{}", usage=LlmUsage(1, 1), model=model, latency_ms=1)

    assert runner.run_chat_json(client=Plain(), scope="CHAT", system="s", user="u", schema=SCHEMA, model="m")[0] == {"ok": True}
    assert runner._chat_limiters == {}


def test_a_one_slot_pool_still_lets_chat_through():
    client = Slow(local_limiter("tiny", 1))
    assert runner._chat_limiter(client).max == 1


# ---- starter questions skip the planning call ----------------------------------------------------------------------------
from tests.intelligence.test_assistant import NOW, Scripted, run  # noqa: E402
from apps.intelligence.knowledge import builder  # noqa: E402

GOOD = {"answer": "Nothing needs attention.", "blocks": [], "followups": []}


@pytest.fixture
def chat_on(settings):
    from django.core.cache import cache

    settings.INTELLIGENCE_ENABLED = settings.INTELLIGENCE_KNOWLEDGE_ENABLED = settings.INTELLIGENCE_CHAT_ENABLED = True
    settings.INTELLIGENCE_PREDICTIONS_ENABLED = True
    settings.INTELLIGENCE_MODEL_REVIEW, settings.INTELLIGENCE_MODEL_DEEP = "quick-model", "deep-model"
    for shelf in ("SYSTEM", "PAGE"):
        builder.refresh_shelf(shelf)
    cache.clear()


@pytest.mark.django_db
def test_a_starter_question_uses_its_fixed_lookups_and_one_ai_call(chat_on):
    client = Scripted(GOOD)
    events, answer = run("What needs my attention today?", client)
    assert len(client.calls) == 1 and "LOOKUPS:" not in client.calls[0]["system"]
    assert [c["lookup"] for e in events if e["type"] == "cards" for c in e["cards"]] == ["broker", "positions", "system"]
    assert answer["ai"] is True and answer["planned_by_ai"] is False


@pytest.mark.django_db
def test_the_month_starter_reads_trades_from_the_first_of_the_month(chat_on, monkeypatch):
    from apps.intelligence.assistant import agent, tools

    seen = []
    real = tools.run
    monkeypatch.setattr(tools, "run", lambda name, args, now: (seen.append((name, args)), real(name, args, now))[1])
    run("How did our strategies do this month?", Scripted(GOOD))
    assert ("trades", {"from": f"{agent.facts.today(NOW):%Y-%m}-01"}) in seen and ("performance", {}) in seen


@pytest.mark.django_db
def test_with_a_conversation_behind_it_the_planner_decides(chat_on):
    client = Scripted({"lookups": [{"name": "positions"}], "open": None, "go": False}, GOOD)
    run("What are we holding right now?", client, history=[{"role": "user", "text": "Hi"}, {"role": "assistant", "text": "Hello"}])
    assert len(client.calls) == 2 and "LOOKUPS:" in client.calls[0]["system"]


def test_the_starter_buttons_are_the_fixed_questions():
    from apps.intelligence import views_assistant
    from apps.intelligence.assistant import agent

    assert views_assistant.starters() == list(agent.STARTERS) and len(agent.STARTERS) == 6


# ---- "Explain so far" is reused for 5 minutes unless something important changed ---------------------------------------
@pytest.mark.django_db
def test_live_commentary_is_reused_for_five_minutes_unless_something_changed(settings):
    settings.INTELLIGENCE_ENABLED = settings.INTELLIGENCE_REVIEWS_ENABLED = True
    settings.INTELLIGENCE_LLM_PROVIDER, settings.INTELLIGENCE_MODEL_REVIEW = "fake", "fake-flash"
    from datetime import timedelta

    from apps.intelligence.llm.fake import FakeLLMClient
    from apps.intelligence.models import EpisodeLiveSnapshot, LiveAlert
    from apps.intelligence.services import commentary, live
    from tests.intelligence.test_phase4 import open_condor, quote_condor

    pf, underlying, instance, legs, episode = open_condor()
    quote_condor(underlying, legs)
    live.monitor_episode(episode)
    fake = FakeLLMClient("valid", {"commentary": "The trade is open and far from the short strikes.", "watch_items": []})

    def newer(material):
        last = EpisodeLiveSnapshot.objects.filter(episode=episode).order_by("-observed_at").first()
        return EpisodeLiveSnapshot.objects.create(episode=episode, observed_at=last.observed_at + timedelta(minutes=1),
                                                  quote_freshness=last.quote_freshness, marks=last.marks, mark_pnl=last.mark_pnl,
                                                  distances=last.distances, flags=last.flags, material=material)

    first = commentary.comment_on(episode, client=fake)
    assert first["commentary"] and len(fake.calls) == 1
    newer(material=False)                                  # a routine minute-by-minute snapshot
    assert commentary.comment_on(episode, client=fake)["snapshot_id"] == first["snapshot_id"] and len(fake.calls) == 1
    changed = newer(material=True)                         # something important moved
    assert commentary.comment_on(episode, client=fake)["snapshot_id"] == changed.pk and len(fake.calls) == 2

    newer(material=False)
    at = commentary.LlmRunLog.objects.latest("created_at").created_at + timedelta(seconds=1)
    LiveAlert.objects.create(episode=episode, rule_id="TEST_RULE", severity="HIGH", text="Close to the short strike",
                             dedupe_key="test", first_seen=at, last_seen=at)
    commentary.comment_on(episode, client=fake)            # a new alert came in
    assert len(fake.calls) == 3

    commentary.LlmRunLog.objects.filter(scope="LIVE_COMMENTARY").update(created_at=commentary.LlmRunLog.objects.latest("created_at").created_at - timedelta(minutes=6))
    before = len(fake.calls)
    newer(material=False)
    commentary.comment_on(episode, client=fake)            # older than 5 minutes: a fresh look
    assert len(fake.calls) == before + 1
