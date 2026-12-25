"""X/Twitter poster agent — autonomous verdict posting + @mention response.

NOUS posts:
- Verdict threads when confidence >= threshold
- Score-gated: Legitimate threads (score > 70) vs LARP callouts (score < 30)
- Responds to @mentions with on-demand investigations

X policy constraints this module relies on:
- AI-written replies need X's prior approval, so replies are templated from
  scored data and never include LLM text.
- One reply per mention, and "stop" opts the author out.
- Referral links may only go to people who ask for them, so none are posted.

Auth: OAuth 1.0a required for posting (Bearer Token for reading mentions).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import time
import uuid
from base64 import b64encode
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import quote

import httpx
import redis

from packages.common.celery_app import celery_app
from packages.common.config import settings
from packages.common.database import get_sync_session
from packages.common.enums import CasePriority, CaseStatus, TriggerSource, Verdict
from packages.common.models import Case, Project, ProjectAlias, Report

logger = logging.getLogger(__name__)

CONFIDENCE_THRESHOLD = 0.75
POST_URL = "https://api.x.com/2/tweets"
USER_URL = "https://api.x.com/2/users/by/username/{username}"
MENTIONS_URL = "https://api.x.com/2/users/{user_id}/mentions"

CLAIM_TTL = 30 * 86400
REPORT_FRESH_FOR = timedelta(hours=24)
SINCE_KEY = "nous:x:since_id"
NO_MENTIONS_YET = "none"
OPT_OUT_KEY = "nous:x:opted_out"
OPT_OUT_RE = re.compile(r"\b(stop|unsubscribe|opt[ -]?out)\b", re.IGNORECASE)

_redis = redis.Redis.from_url(settings.redis_url, decode_responses=True)

VERDICT_EMOJI = {
    Verdict.LEGITIMATE.value: "✅",
    Verdict.SUSPICIOUS.value: "⚠️",
    Verdict.HIGH_RISK.value: "🚨",
    Verdict.LARP.value: "💀",
}


# ── Celery Tasks ───────────────────────────────────────────────────────────


@celery_app.task(name="agents.poster.post_verdict", bind=True, max_retries=2)
def post_verdict(self, case_id: str) -> dict:
    """Post a verdict thread to X/Twitter. Score-gated + confidence-gated."""
    if not _can_post():
        logger.info("X credentials not configured — skipping post")
        return {"status": "skipped", "reason": "no_credentials"}

    with get_sync_session() as db:
        case = db.query(Case).filter(Case.case_id == case_id).first()
        if not case:
            return {"status": "error", "reason": "case_not_found"}

        report = (
            db.query(Report)
            .filter(Report.case_id == case_id)
            .order_by(Report.version.desc())
            .first()
        )
        if not report:
            return {"status": "error", "reason": "no_report"}

        project = db.query(Project).filter(Project.project_id == case.project_id).first()
        if not project:
            return {"status": "error", "reason": "no_project"}

        confidence = report.confidence or 0
        score = report.credibility_score or 0

        # Skip if below confidence threshold
        if confidence < CONFIDENCE_THRESHOLD:
            logger.info(
                "Skipping post for %s: confidence %.2f < %.2f",
                project.canonical_name, confidence, CONFIDENCE_THRESHOLD,
            )
            return {"status": "skipped", "reason": "below_confidence_threshold", "confidence": confidence}

        # Skip mid-range scores (not interesting enough to post)
        if 30 <= score <= 70:
            logger.info(
                "Skipping post for %s: mid-range score %.0f (30-70 range)",
                project.canonical_name, score,
            )
            return {"status": "skipped", "reason": "mid_range_score", "score": score}

        thread = _build_thread(project, report)
        report_id = report.report_id

    # Celery redelivers tasks, so each report may be claimed for posting once.
    if not _claim(f"thread:{report_id}"):
        return {"status": "skipped", "reason": "already_posted"}

    try:
        tweet_ids = _post_thread(thread)
        logger.info("Posted %d-tweet thread for %s", len(tweet_ids), project.canonical_name)
        return {"status": "posted", "tweets": len(tweet_ids), "thread": thread}
    except NotPosted as exc:
        _release(f"thread:{report_id}")
        raise self.retry(exc=exc, countdown=60) from exc


@celery_app.task(name="agents.poster.check_mentions", bind=True, max_retries=1)
def check_mentions(self) -> dict:
    """
    Poll X/Twitter for @mentions of NOUS and respond with investigations.
    Runs every 5 minutes via Celery Beat.
    """
    if not settings.x_bearer_token or not settings.x_agent_username:
        return {"status": "skipped", "reason": "no_credentials"}

    since_id = _redis.get(SINCE_KEY)
    try:
        agent_id, mentions = _fetch_mentions(None if since_id == NO_MENTIONS_YET else since_id)
    except httpx.HTTPError as exc:
        logger.warning("Failed to fetch mentions: %s", exc)
        raise self.retry(exc=exc, countdown=30) from exc

    if not mentions:
        _redis.set(SINCE_KEY, NO_MENTIONS_YET, nx=True)
        return {"status": "ok", "mentions_processed": 0, "dispatched": 0}

    newest_id = max(mentions, key=lambda m: int(m["id"]))["id"]
    if since_id is None:
        # First run: start from now instead of answering old mentions.
        _redis.set(SINCE_KEY, newest_id)
        return {"status": "ok", "mentions_processed": 0, "dispatched": 0}

    dispatched = 0
    for mention in mentions:
        author_id = mention["author_id"]
        text = mention.get("text", "")
        if author_id == agent_id:
            continue

        token_address = _extract_token_from_mention(text)
        if not token_address:
            if OPT_OUT_RE.search(text):
                _redis.sadd(OPT_OUT_KEY, author_id)
            continue
        if _redis.sismember(OPT_OUT_KEY, author_id):
            continue

        celery_app.send_task(
            "agents.poster.investigate_and_reply",
            args=[token_address, mention["id"], author_id],
            queue="reporting",
        )
        dispatched += 1

    # Advance only after dispatching; a redelivered mention is caught by its claim.
    _redis.set(SINCE_KEY, newest_id)
    return {"status": "ok", "mentions_processed": len(mentions), "dispatched": dispatched}


@celery_app.task(
    name="agents.poster.investigate_and_reply",
    bind=True,
    max_retries=2,
    soft_time_limit=300,
    time_limit=360,
)
def investigate_and_reply(self, token_address: str, reply_to_id: str, author_id: str) -> dict:
    """
    Investigate a mentioned token and reply once to the mention.
    A report from the last 24 hours is reused rather than paid for again.
    """
    if not _can_post():
        return {"status": "skipped", "reason": "no_credentials"}
    if _redis.sismember(OPT_OUT_KEY, author_id):
        return {"status": "skipped", "reason": "opted_out"}

    claim = f"reply:{reply_to_id}"
    if not _claim(claim):
        return {"status": "skipped", "reason": "already_handled"}
    if not _within_daily_reply_limit():
        logger.warning("Daily X reply limit reached; ignoring mention %s", reply_to_id)
        return {"status": "skipped", "reason": "daily_limit"}

    try:
        case_id, name, report = _fresh_or_new_report(token_address)
        _post_tweet(_build_reply(case_id, name, report), reply_to_id=reply_to_id)
    except httpx.TimeoutException:
        # The post may have gone out, so never risk a second reply.
        logger.warning("Timed out replying to %s; not retrying", reply_to_id)
        return {"status": "unknown", "reason": "timeout"}
    except Exception as exc:
        logger.exception("investigate_and_reply failed for %s: %s", token_address, exc)
        _release(claim)
        raise self.retry(exc=exc, countdown=30) from exc

    return {"status": "replied", "token": token_address, "verdict": report.get("verdict")}


def _fresh_or_new_report(token_address: str) -> tuple[str, str, dict[str, Any]]:
    """Return (case_id, project name, report JSON), investigating only if needed."""
    from workers.fetch.investigate import run_investigation

    with get_sync_session() as db:
        project = (
            db.query(Project).filter(Project.primary_contract == token_address).first()
        )
        if project:
            recent = (
                db.query(Report)
                .join(Case, Report.case_id == Case.case_id)
                .filter(
                    Case.project_id == project.project_id,
                    Report.created_at >= datetime.now(timezone.utc) - REPORT_FRESH_FOR,
                )
                .order_by(Report.created_at.desc())
                .first()
            )
            if recent:
                return str(recent.case_id), project.canonical_name, recent.report_json
        else:
            project = Project(
                canonical_name=f"unknown-{token_address[:8]}",
                chain="solana",
                primary_contract=token_address,
            )
            db.add(project)
            db.flush()
            db.add(ProjectAlias(
                project_id=project.project_id,
                alias_type="contract",
                alias_value=token_address,
            ))

        case = Case(
            project_id=project.project_id,
            trigger_source=TriggerSource.SOCIAL_MENTION.value,
            priority=CasePriority.HIGH.value,
            status=CaseStatus.CREATED.value,
        )
        db.add(case)
        db.flush()
        report = run_investigation(db, case, project)
        db.commit()
        return str(case.case_id), project.canonical_name, report


def _build_reply(case_id: str, name: str, report: dict[str, Any]) -> str:
    """Templated from scored data only: no LLM text, see the module docstring."""
    verdict = report.get("verdict", "unknown")
    lines = [
        f"{VERDICT_EMOJI.get(verdict, '🔍')} {_plain(name)[:40]}: "
        f"{verdict.upper().replace('_', ' ')}",
        f"Score {report.get('risk_score', 0):.0f}/100, "
        f"evidence coverage {report.get('coverage', 0) * 100:.0f}%",
    ]
    if settings.public_web_url:
        lines.append(f"{settings.public_web_url}/report/{case_id}")
    lines.append("Automated assessment, not financial advice. Reply STOP to opt out.")
    return _trim("\n".join(lines))


# ── Idempotency and Limits ─────────────────────────────────────────────────


class NotPosted(Exception):
    """Nothing reached X, so retrying cannot duplicate a post."""


def _claim(key: str) -> bool:
    return bool(_redis.set(f"nous:x:{key}", "1", nx=True, ex=CLAIM_TTL))


def _release(key: str) -> None:
    _redis.delete(f"nous:x:{key}")


def _within_daily_reply_limit() -> bool:
    key = f"nous:x:replies:{datetime.now(timezone.utc):%Y-%m-%d}"
    count = _redis.incr(key)
    _redis.expire(key, 2 * 86400)
    return count <= settings.x_daily_reply_limit


# ── Thread Builder ─────────────────────────────────────────────────────────


def _build_thread(project: Project, report: Report) -> list[str]:
    """
    Build a NOUS verdict thread. Tone varies by score.

    High score (>70): Legitimate signal thread
    Low score (<30): LARP/rug callout thread
    """
    report_data = report.report_json or {}
    verdict = report.verdict or "unknown"
    score = report.credibility_score or 0
    emoji = VERDICT_EMOJI.get(verdict, "🔍")
    name = _plain(project.canonical_name)[:40]
    symbol = f"({_plain(project.symbol)[:12]})" if project.symbol else ""
    llm = report_data.get("llm_reasoning") or {}
    thread_hook = _plain(llm.get("thread_hook") or "")
    summary = _plain(llm.get("summary") or "")
    findings = llm.get("supporting_findings") or report_data.get("top_findings") or []
    contradictions = llm.get("contradictions") or report_data.get("contradictions") or []
    open_qs = llm.get("open_questions") or report_data.get("open_questions") or []

    thread = []

    # Tweet 1: Hook + verdict
    hook = thread_hook or f"NOUS investigated {name} {symbol}."
    tweet1 = (
        f"{emoji} {hook}\n\n"
        f"Score: {score:.0f}/100 — {verdict.upper().replace('_', ' ')}\n"
        f"Evidence coverage: {(report.confidence or 0) * 100:.0f}%\n\n"
        f"Thread 🧵"
    )
    thread.append(_trim(tweet1))

    # Tweet 2: Summary
    if summary:
        thread.append(_trim(f"📋 FINDING\n\n{summary}"))

    # Tweet 3: Key signals
    if findings:
        lines = "\n".join(f"• {_plain(f)}" for f in findings[:5])
        thread.append(_trim(f"📊 EVIDENCE\n\n{lines}"))

    # Tweet 4: Contradictions (only if any)
    if contradictions:
        lines = "\n".join(f"⚡ {_plain(c)}" for c in contradictions[:3])
        thread.append(_trim(f"🔥 CONTRADICTIONS\n\n{lines}"))

    # Tweet 5: Score breakdown
    breakdown = report_data.get("score_breakdown") or []
    if breakdown:
        top_cats = sorted(breakdown, key=lambda x: x.get("earned", 0), reverse=True)[:3]
        lines = "\n".join(
            f"• {c['category'].replace('_', ' ').title()}: {c['earned']:.0f}/{c['max']}"
            for c in top_cats
        )
        thread.append(_trim(f"🏆 TOP SCORING CATEGORIES\n\n{lines}"))

    # Tweet 6: Open questions
    if open_qs:
        lines = "\n".join(f"❓ {_plain(q)}" for q in open_qs[:2])
        thread.append(_trim(f"UNVERIFIED\n\n{lines}"))

    # Tweet 7: CTA
    thread.append(
        "NOUS is an automated on-chain analysis bot. Scores come from public data "
        "and can be wrong. Not financial advice.\n#NOUS #Solana #DYOR"
    )

    return thread


def _plain(text: str) -> str:
    """Token names and findings are attacker-controlled: no live links, tags or @s."""
    text = re.sub(r"https?://", "", text)
    text = re.sub(r"(?<=\w)\.(?=[^\W\d_]{2,})", "[.]", text)
    return " ".join(re.sub(r"[@#＠＃]|\$(?=[A-Za-z])", "", text).split())


def _weight(char: str) -> int:
    """X counts most Latin text as 1 and everything else, emoji included, as 2."""
    c = ord(char)
    return 1 if c <= 4351 or 8192 <= c <= 8205 or 8208 <= c <= 8223 or 8242 <= c <= 8247 else 2


def _trim(text: str, limit: int = 280) -> str:
    """Trim to X's weighted character limit."""
    if sum(map(_weight, text)) <= limit:
        return text
    used, kept = 3, []
    for char in text:
        used += _weight(char)
        if used > limit:
            break
        kept.append(char)
    return "".join(kept).rstrip() + "..."


# ── X API Helpers ──────────────────────────────────────────────────────────


def _can_post() -> bool:
    """Check if OAuth 1.0a credentials are configured for posting."""
    return bool(
        settings.x_api_key
        and settings.x_api_secret
        and settings.x_access_token
        and settings.x_access_token_secret
    )


def _post_thread(tweets: list[str]) -> list[str]:
    """
    Post a thread, chaining replies. Raises NotPosted only if X rejected the
    first tweet; a later failure keeps the partial thread rather than repeat it.
    """
    tweet_ids: list[str] = []

    for tweet_text in tweets:
        try:
            result = _post_tweet(tweet_text, reply_to_id=tweet_ids[-1] if tweet_ids else None)
        except (httpx.HTTPStatusError, httpx.ConnectError) as exc:
            if not tweet_ids:
                raise NotPosted(str(exc)) from exc
            logger.warning("Thread stopped after %d tweets: %s", len(tweet_ids), exc)
            break
        except httpx.HTTPError as exc:
            logger.warning("Thread outcome unknown after %d tweets: %s", len(tweet_ids), exc)
            break
        tweet_ids.append(result["data"]["id"])

    return tweet_ids


def _post_tweet(text: str, reply_to_id: str | None = None) -> dict[str, Any]:
    """Post a single tweet using OAuth 1.0a."""
    body: dict[str, Any] = {"text": text}
    if reply_to_id:
        body["reply"] = {"in_reply_to_tweet_id": reply_to_id}

    auth_header = _oauth1_header("POST", POST_URL)

    with httpx.Client(timeout=30) as client:
        response = client.post(
            POST_URL,
            headers={
                "Authorization": auth_header,
                "Content-Type": "application/json",
            },
            json=body,
        )
        response.raise_for_status()
        return response.json()


def _fetch_mentions(since_id: str | None) -> tuple[str, list[dict[str, Any]]]:
    """Return (agent user ID, mentions newer than since_id) using the app-only token."""
    params: dict[str, Any] = {"max_results": 100, "tweet.fields": "author_id,text,created_at"}
    if since_id:
        params["since_id"] = since_id

    headers = {"Authorization": f"Bearer {settings.x_bearer_token}"}
    with httpx.Client(timeout=15, headers=headers) as client:
        # /users/me rejects app-only tokens, so look the account up by name.
        user = client.get(USER_URL.format(username=settings.x_agent_username.lstrip("@")))
        user.raise_for_status()
        agent_id = user.json()["data"]["id"]

        response = client.get(MENTIONS_URL.format(user_id=agent_id), params=params)
        response.raise_for_status()
        return agent_id, response.json().get("data", [])


def _extract_token_from_mention(text: str) -> str | None:
    """
    Extract a Solana token address from a tweet.
    Solana addresses are 32-44 base58 chars.
    """
    # Solana address pattern: 32-44 chars, base58 (no 0, O, I, l)
    pattern = r'\b[1-9A-HJ-NP-Za-km-z]{32,44}\b'
    matches = re.findall(pattern, text)
    if matches:
        return matches[0]
    return None


def _oauth1_header(method: str, url: str) -> str:
    """Generate OAuth 1.0a Authorization header for X API."""
    oauth_params = {
        "oauth_consumer_key": settings.x_api_key,
        "oauth_nonce": uuid.uuid4().hex,
        "oauth_signature_method": "HMAC-SHA1",
        "oauth_timestamp": str(int(time.time())),
        "oauth_token": settings.x_access_token,
        "oauth_version": "1.0",
    }

    # Build signature base string
    sorted_params = "&".join(
        f"{quote(k, safe='')}={quote(v, safe='')}"
        for k, v in sorted(oauth_params.items())
    )
    signature_base = (
        f"{method.upper()}&{quote(url, safe='')}&{quote(sorted_params, safe='')}"
    )

    # Sign with HMAC-SHA1
    signing_key = (
        f"{quote(settings.x_api_secret, safe='')}"
        f"&{quote(settings.x_access_token_secret, safe='')}"
    )
    signature = b64encode(
        hmac.new(
            signing_key.encode(),
            signature_base.encode(),
            hashlib.sha1,
        ).digest()
    ).decode()

    oauth_params["oauth_signature"] = signature

    # Build header
    header_parts = ", ".join(
        f'{quote(k, safe="")}="{quote(v, safe="")}"'
        for k, v in sorted(oauth_params.items())
    )
    return f"OAuth {header_parts}"
