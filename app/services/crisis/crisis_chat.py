"""위기 판정(crisis_guard) 실행·비용 기록·설정 해석.

chat.py는 `recorded_decision`으로 판정을 먼저 끝낸 뒤 답변을 생성한다.
"""
from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta, timezone
import logging
import math
import time

from sqlalchemy import text as sql_text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.crisis import context_safety, crisis_guard
from app.services.quota import usage_ledger

_log = logging.getLogger("moly-backend")
_cost_tasks: set[asyncio.Task] = set()


def _finish_cost(awaitable: Awaitable) -> None:
    task = asyncio.create_task(awaitable)
    _cost_tasks.add(task)

    def completed(done):
        _cost_tasks.discard(done)
        if not done.cancelled():
            try:
                done.result()
            except Exception as exc:
                _log.warning("crisis_cost_close error=%s", type(exc).__name__)
    task.add_done_callback(completed)


async def drain_cost_tasks(timeout_s: float = 1.0) -> None:
    if _cost_tasks:
        _, pending = await asyncio.wait(tuple(_cost_tasks), timeout=timeout_s)
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

CONFIG_KEYS = (
    "crisis_guard_enabled", "crisis_guard_policy_version", "crisis_guard_timeout_s",
    "crisis_guard_history_messages",
)


@dataclass(frozen=True)
class GuardConfig:
    enabled: bool = False
    timeout_s: float = 2.0
    history_messages: int = 6
    policy_version: str = ""


def effective_config(raw: Mapping) -> GuardConfig:
    def bounded(name: str, default: float, low: float, high: float) -> float:
        value = raw.get(name, getattr(settings, name, default))
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return default
        value = float(value)
        return value if math.isfinite(value) and low <= value <= high else default

    policy_version = raw.get("crisis_guard_policy_version", settings.crisis_guard_policy_version)
    enabled = (raw.get("crisis_guard_enabled", settings.crisis_guard_enabled) is True
               and policy_version == crisis_guard.QUESTION_VERSION)
    return GuardConfig(
        enabled=enabled,
        timeout_s=bounded("crisis_guard_timeout_s", 2.0, 0.01, 2.0),
        history_messages=6,
        policy_version=policy_version if isinstance(policy_version, str) else "",
    )


def ledger_tokens(raw: Mapping) -> dict[str, int] | None:
    total = raw.get("input_tokens")
    details = raw.get("input_tokens_details", {})
    if not isinstance(details, Mapping):
        return None
    read, write = details.get("cached_tokens", 0), details.get("cache_write_tokens", 0)
    if any(isinstance(v, bool) or not isinstance(v, int) or v < 0
           for v in (total, read, write)) or read + write > total:
        return None
    return {"input_tokens": total - read - write,
            "cached_input_tokens": read, "cache_write_tokens": write}


# 하루 토큰 한도를 다 쓴 뒤의 판정은 원장에 이 목적으로 따로 남겨 사용자·하루 단위로 센다.
OVER_LIMIT_PURPOSE = "crisis_decision_over_limit"

# 공개본: 실제 SQL은 생략했다.
_OVER_LIMIT_USAGE_SQL = sql_text("[공개본에서는 SQL 본문을 생략함: 당일 전경 위기 판정 호출 수와 마지막 시각 집계]")


async def over_limit_checks_exhausted(session: AsyncSession, user_id, activity_date) -> bool:
    """한도를 다 쓴 사용자의 이번 메시지를 판정 없이 넘길지.

    하루 over_limit_crisis_checks_per_day회까지는 매번 판정한다. 그 뒤에도 마지막 판정에서
    over_limit_crisis_check_interval_s가 지나면 다시 판정해, 그날 늦게 온 메시지도 판정을 받는다.
    """
    used, last_at = (await session.execute(_OVER_LIMIT_USAGE_SQL, {
        "user_id": user_id, "activity_date": activity_date, "purpose": OVER_LIMIT_PURPOSE,
    })).one()
    if (used or 0) < settings.over_limit_crisis_checks_per_day or last_at is None:
        return False
    interval = timedelta(seconds=settings.over_limit_crisis_check_interval_s)
    return datetime.now(timezone.utc) - last_at < interval


def decision_without_check(text: str, language: str | None) -> crisis_guard.DecisionResult:
    """판정을 부르지 않거나 판정이 실패한 한도 초과 턴은 context_safety 규칙으로만 고정 안전 안내 여부를 고른다."""
    route = "safety" if context_safety.is_continuing_distress(text, language) else "normal"
    return crisis_guard.DecisionResult("skipped", route=route)


async def recorded_decision(
    text: str, recent: Sequence[crisis_guard.GuardMessage], *, config: GuardConfig,
    deadline: float, ledger: usage_ledger.LedgerContext, over_limit: bool = False,
) -> crisis_guard.DecisionResult:
    """판정 비용은 사용자 응답 토큰과 구분해 회사 원장에 남긴다."""
    check_deadline = min(deadline, time.monotonic() + config.timeout_s)
    purpose = OVER_LIMIT_PURPOSE if over_limit else "crisis_decision"
    # The opening request survives a fast classification; the cost finalizer waits
    # for its actual id rather than dropping known usage on an arbitrary DB timeout.
    opened = asyncio.create_task(usage_ledger.open_call(
        replace(usage_ledger.with_purpose(ledger, purpose), prompt_version=crisis_guard.QUESTION_VERSION),
        provider="openai", model=crisis_guard.MODEL,
    ))

    async def finalize(verdict=None):
        async with asyncio.timeout(10.0):
            call_id = await opened
            if verdict is None:
                await usage_ledger.close_unknown(call_id, error_code="crisis_decision_interrupted")
                return
            usage = ledger_tokens(verdict.raw_usage) if verdict.raw_usage is not None else None
            if usage is None:
                await usage_ledger.close_unknown(call_id, error_code=f"crisis_decision_{verdict.status}")
            else:
                await usage_ledger.close_call(
                    call_id, provider="openai", model=verdict.model,
                    **usage, output_tokens=0, provider_request_id=verdict.request_id,
                    latency_ms=round(verdict.latency_ms), preserve_on_cancel=True,
                )

    try:
        decision = await crisis_guard.decide(
            text, recent, api_key=settings.openai_api_key, deadline=check_deadline,
            timeout_s=config.timeout_s,
            history_limit=config.history_messages,
        )
    except BaseException:
        _finish_cost(finalize())
        raise
    _finish_cost(finalize(decision))
    _log.info(
        "crisis_guard route=%s status=%s followup=%s method_status=%s question_history_status=%s latency_ms=%d",
        decision.route, decision.status, decision.followup, decision.method_status,
        decision.question_history_status, round(decision.latency_ms),
    )
    return decision
