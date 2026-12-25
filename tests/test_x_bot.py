"""The X bot posts in public, so its limits are tested without touching the network."""

import re
from types import SimpleNamespace

import httpx
import pytest

from agents.poster import twitter
from packages.common.celery_app import celery_app

TOKEN = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
REPORT = {
    "verdict": "larp",
    "risk_score": 12.4,
    "coverage": 0.8,
    "llm_reasoning": {"summary": "LLM WROTE THIS"},
}


class FakeRedis:
    def __init__(self):
        self.data = {}

    def get(self, key):
        return self.data.get(key)

    def set(self, key, value, nx=False, ex=None):
        if nx and key in self.data:
            return None
        self.data[key] = value
        return True

    def delete(self, key):
        self.data.pop(key, None)

    def incr(self, key):
        self.data[key] = self.data.get(key, 0) + 1
        return self.data[key]

    def expire(self, key, ttl):
        pass

    def sadd(self, key, member):
        self.data.setdefault(key, set()).add(member)

    def sismember(self, key, member):
        return member in self.data.get(key, set())


@pytest.fixture
def bot(monkeypatch):
    state = SimpleNamespace(redis=FakeRedis(), sent=[], posts=[], mentions=[], investigations=0)

    def investigate(token):
        state.investigations += 1
        return "case-1", "Tok", REPORT

    settings = SimpleNamespace(
        x_bearer_token="b", x_agent_username="SCOUT", x_daily_reply_limit=2, public_web_url=""
    )
    monkeypatch.setattr(twitter, "settings", settings)
    monkeypatch.setattr(twitter, "_redis", state.redis)
    monkeypatch.setattr(twitter, "_can_post", lambda: True)
    monkeypatch.setattr(twitter, "_fetch_mentions", lambda since: ("me", state.mentions))
    monkeypatch.setattr(twitter, "_fresh_or_new_report", investigate)
    monkeypatch.setattr(
        twitter, "_post_tweet", lambda text, reply_to_id=None: state.posts.append(text)
    )
    monkeypatch.setattr(
        twitter.celery_app, "send_task", lambda name, args, queue: state.sent.append(args)
    )
    return state


def mention(id_, text, author="u1"):
    return {"id": id_, "text": text, "author_id": author}


def test_worker_registers_the_bot_tasks():
    celery_app.loader.import_default_modules()
    assert {
        "agents.poster.post_verdict",
        "agents.poster.check_mentions",
        "agents.poster.investigate_and_reply",
    } <= set(celery_app.tasks)


def test_first_poll_skips_old_mentions_then_answers_new_ones(bot):
    bot.mentions = [mention("5", f"@SCOUT {TOKEN}")]
    twitter.check_mentions.run()
    assert bot.sent == []

    bot.mentions = [mention("9", f"@SCOUT {TOKEN}"), mention("10", f"@SCOUT {TOKEN}", "me")]
    twitter.check_mentions.run()
    assert bot.sent == [[TOKEN, "9", "u1"]]  # its own post is ignored
    assert bot.redis.get(twitter.SINCE_KEY) == "10"


def test_first_ever_mention_after_a_quiet_start_is_answered(bot):
    twitter.check_mentions.run()
    bot.mentions = [mention("5", f"@SCOUT {TOKEN}")]
    twitter.check_mentions.run()
    assert len(bot.sent) == 1


def test_stop_opts_the_author_out(bot):
    twitter.check_mentions.run()
    bot.mentions = [mention("6", "@SCOUT STOP")]
    twitter.check_mentions.run()
    bot.mentions = [mention("7", f"@SCOUT {TOKEN}")]
    twitter.check_mentions.run()
    assert bot.sent == []
    assert twitter.investigate_and_reply.run(TOKEN, "8", "u1")["reason"] == "opted_out"


def test_one_reply_per_mention_and_a_daily_cap(bot):
    twitter.investigate_and_reply.run(TOKEN, "1", "u1")
    twitter.investigate_and_reply.run(TOKEN, "1", "u1")
    assert len(bot.posts) == 1
    twitter.investigate_and_reply.run(TOKEN, "2", "u1")
    assert twitter.investigate_and_reply.run(TOKEN, "3", "u1")["reason"] == "daily_limit"
    assert bot.investigations == 2


def test_timed_out_reply_is_never_retried(bot, monkeypatch):
    def timeout(*args, **kwargs):
        raise httpx.ReadTimeout("slow")

    monkeypatch.setattr(twitter, "_post_tweet", timeout)
    assert twitter.investigate_and_reply.run(TOKEN, "1", "u1")["reason"] == "timeout"
    assert twitter.investigate_and_reply.run(TOKEN, "1", "u1")["reason"] == "already_handled"


def test_replies_contain_no_llm_text_or_live_links(bot):
    reply = twitter._build_reply("c", "@victim https://scam.xyz $TOK", REPORT)
    assert "LLM WROTE THIS" not in reply
    assert "@" not in reply
    assert "scam[.]xyz" in reply
    assert not re.search(r"\w\.[a-z]{2,}", reply)


def test_partial_thread_is_kept_not_repeated(monkeypatch):
    calls = []

    def post(text, reply_to_id=None):
        calls.append((text, reply_to_id))
        if len(calls) == 2:
            raise httpx.ConnectError("down")
        return {"data": {"id": str(len(calls))}}

    monkeypatch.setattr(twitter, "_post_tweet", post)
    assert twitter._post_thread(["a", "b", "c"]) == ["1"]

    def rejected(text, reply_to_id=None):
        raise httpx.ConnectError("down")

    monkeypatch.setattr(twitter, "_post_tweet", rejected)
    with pytest.raises(twitter.NotPosted):
        twitter._post_thread(["a"])


def test_trim_uses_x_weighted_length():
    trimmed = twitter._trim("🚨" * 200)
    assert sum(map(twitter._weight, trimmed)) <= 280


def test_dollar_amounts_survive_but_cashtags_do_not():
    assert twitter._plain("Liquidity: $50,000 in $RUG") == "Liquidity: $50,000 in RUG"
