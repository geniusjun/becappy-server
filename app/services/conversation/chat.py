"""chat 서비스 — 상태·이력·전송·선발화. 대화는 HTTP 완성본(스트리밍 없음)."""
from __future__ import annotations

import json
import hashlib
import logging
import re
import time
import asyncio
import uuid
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timezone
from math import ceil, isfinite
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, select, text as sql_text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import errors
from app.services.conversation.message_content import (
    encode_message, read_message_content, encode_greeting, read_greeting_content,
    encode_response, read_response,
)
from app.services.conversation.chat_content_encryption import parse_mode
from app.core.advisory_lock import advisory_xact_lock
from app.core.time_utils import activity_date_for, reward_date_for, safe_zone
from app.models.chat_context import ChatContext
from app.models.greeting import Greeting
from app.models.idempotency_key import IdempotencyKey
from app.models.message import Message, SUMMARY_EXCLUDED_MESSAGE_KINDS
from app.models.memory_v2 import Mem0MemoryRegistry
from app.models.user_daily_stats import UserDailyStats
from app.schemas.chat import PostMessageResponse
from app.services.conversation.context_provenance import (
    HistoryEntry, SourceRef, VerifiedCoverage, ProvenanceError, without_covered, wire_messages,
)
from app.services.messaging import alerts, push_copy
from app.services.memory import checkpoint, checkpoint_repo, context_compat, context_retention, contract_repo, contract_compiler, relationship_projector, memory_pipeline
from app.services.common import config_store, i18n, naming, text_clean
from app.services.crisis import context_safety, crisis_guard, crisis_chat
from app.services.quota import gating, limits, usage_ledger
from app.services.conversation import greetings, turn_context, mood_context, chat_references, chat_turns, topic_chat
from app.services.providers import llm
from app.services.users import privacy
from app.services.horoscope import fortune_chat
from app.services.conversation.topic_catalog import TopicCatalog
from app.services.users.account import _uid
from app.services.conversation.agent import config as agent_config
from app.services.conversation.agent import runtime as agent_runtime
from app.services.conversation.prompts import system_prompt

_GREETING_CONTEXTS = greetings.CONTEXTS
_log = logging.getLogger("moly-backend")


def validate_post_message_response(
    payload: Any, *, user_id: str | None = None, idempotency_key: str | None = None
) -> PostMessageResponse:
    """현재 채팅 응답 계약을 저장·재사용 양쪽에서 검증한다.

    비호환 캐시를 새 요청으로 재실행하면 메시지와 토큰이 중복될 수 있으므로 반드시
    fail-closed 하고 행도 보존한다(요청 경로에서 지우지 않는다).
    응답 본문은 민감할 수 있어 로그에 남기지 않는다. 반환한 모델 인스턴스를 라우트까지
    그대로 넘기면 response_model이 재검증하지 않아 요청당 검증이 1회로 끝난다.
    """
    try:
        return PostMessageResponse.model_validate(payload)
    except ValidationError as exc:
        _log.error(
            "채팅 멱등 응답 스키마 불일치(user=%s key=%s)",
            user_id,
            idempotency_key,
        )
        raise errors.AppError(
            "INTERNAL",
            500,
            "일시적인 오류가 발생했어요. 잠시 후 다시 시도해 주세요.",
        ) from exc


def _message_text(message) -> str:
    return read_message_content(user_id=getattr(message, "user_id", None),
        ciphertext=getattr(message, "content_ciphertext", None),
        legacy_text=message.content, chars=getattr(message, "content_chars", None))


def _greeting_text(greeting) -> str:
    return read_greeting_content(user_id=getattr(greeting, "user_id", None),
        ciphertext=getattr(greeting, "content_ciphertext", None), legacy_text=greeting.content)


def _replay_payload(row):
    return read_response(user_id=getattr(row, "user_id", None), key=getattr(row, "key", None),
        request_hash=getattr(row, "request_hash", None),
        version=getattr(row, "response_schema_version", 1), response=row.response,
        ciphertext=getattr(row, "response_ciphertext", None),
        redacted_at=getattr(row, "redacted_at", None),
        terminal_status=getattr(row, "terminal_status", "succeeded"))


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


# --- GET /chat/state ---
async def get_state(session: AsyncSession, user_id: str) -> dict[str, Any]:
    uid = _uid(user_id)
    await privacy.ensure_subject_active(session, uid)
    g = await gating.resolve(session, user_id)
    ent = g.entitlement
    remaining = ent["tokens_remaining"]
    # 개인 일기를 받을 수 있는지는 **그날 유저가 쓴 글자 수**로 정해진다. 조건과 세는 범위를
    # `diary_generation.generate_for_user`와 똑같이 맞춘다(그날 normal 메시지 중 유저 발화).
    # 토큰 기준값(`diary_llm_min_tokens`)을 가중 청구 토큰과 비교하면 단위도 기준도 달라서
    # 앱 표시와 실제 결과가 어긋난다.
    user_chars = int(
        await session.scalar(
            select(func.coalesce(func.sum(func.coalesce(Message.content_chars, func.length(Message.content))), 0)).where(
                Message.user_id == uid,
                Message.activity_date == g.activity_date,
                Message.kind == "normal",
                Message.sender == "user",
            )
        )
        or 0
    )
    return {
        "activity_date": g.activity_date.isoformat(),
        "plan": ent["plan"],
        "tokens_used": g.tokens_used,
        "daily_token_limit": ent["daily_token_limit"],
        "tokens_remaining": remaining,
        "warning_threshold": g.warning_threshold,
        "personal_diary_eligible": (
            ent["personal_diary_eligible"] and user_chars >= g.diary_min_user_chars
        ),
        "limit_reached": remaining == 0,
    }


# --- GET /chat/messages ---
def _msg_dto(m: Message, nickname: str | None) -> dict[str, Any]:
    return {
        "id": str(m.id),
        "sender": m.sender,
        "content": naming.render(_message_text(m), nickname),  # placeholder → 현재 이름
        "created_at": _iso(m.created_at),
    }


def _cursor_id(cursor: str) -> int:
    """숫자 커서 파싱 — 잘못된 값은 422(미가드 시 int() ValueError → 500)."""
    try:
        return int(cursor)
    except ValueError as e:
        raise errors.validation("잘못된 커서 형식이에요.") from e


async def get_messages(
    session: AsyncSession,
    user_id: str,
    *,
    limit: int = 30,
    cursor: str | None = None,
    direction: str = "older",
    anchor_date: date | None = None,
    capabilities: str | None = None,
) -> dict[str, Any]:
    uid = _uid(user_id)
    await privacy.ensure_subject_active(session, uid)
    limit = max(1, min(limit, 100))
    from app.models.profile import Profile

    profile = await session.get(Profile, uid)
    nickname = profile.nickname if profile is not None else None
    base = select(Message).where(Message.user_id == uid)

    if anchor_date is not None:
        # 그 activity_date부터 최신 방향(오래된→최신)
        q = base.where(Message.activity_date >= anchor_date).order_by(Message.id.asc()).limit(limit)
        rows = list((await session.execute(q)).scalars().all())
    elif direction == "newer" and cursor:
        q = base.where(Message.id > _cursor_id(cursor)).order_by(Message.id.asc()).limit(limit)
        rows = list((await session.execute(q)).scalars().all())
    else:  # older (기본): 최신부터 과거로, 반환은 오래된→최신
        q = base
        if cursor:
            q = q.where(Message.id < _cursor_id(cursor))
        q = q.order_by(Message.id.desc()).limit(limit)
        rows = list(reversed((await session.execute(q)).scalars().all()))

    refs = await chat_references.hydrate_for_messages(
        session,
        user_id=uid,
        message_ids=[m.id for m in rows if m.sender == "moly"],
        nickname=nickname,
        capability_enabled="diary-reference-v1" in (capabilities or ""),
    )
    data = []
    for m in rows:
        item = _msg_dto(m, nickname)
        item["references"] = refs.get(m.id, [])
        data.append(item)
    return {
        "data": data,
        "older_cursor": str(rows[0].id) if rows else None,
        "newer_cursor": str(rows[-1].id) if rows else None,
    }


# --- 프롬프트용 컨텍스트(앵커 append-only) ---
def _time_label(at: datetime | None, tz_name: str) -> str:
    if at is None:
        return "[time unknown]"
    if at.tzinfo is None:
        at = at.replace(tzinfo=timezone.utc)
    return f"[{at.astimezone(safe_zone(tz_name)).isoformat(timespec='minutes')}]"


def _time_context(now: datetime, previous: datetime | None, tz_name: str) -> str:
    """Changing clock data belongs after stable history, never in its cached prefix."""
    block = f"[Time] now={now.astimezone(safe_zone(tz_name)).isoformat(timespec='minutes')}"
    if previous is not None:
        if previous.tzinfo is None:
            previous = previous.replace(tzinfo=timezone.utc)
        gap = max(0, int((now - previous).total_seconds() // 60))
        block += f" last_turn={_time_label(previous, tz_name)}\nMinutes since previous turn: {gap}."
    return block + (
        ' Apply elapsed time before replying. Example: noon "I am full" then evening '
        '"Dinner ideas?" → discuss dinner preferences. Do not mention the old fullness or '
        "recommend a light dinner because of lunch. Past injuries and events may still be followed up."
    )


def _mark_dates(
    convo: list[dict[str, str]],
    msgs: list[Message] | list[context_safety.ContextEntry],
    tz_name: str = "Asia/Seoul",
) -> None:
    """Fixed minute stamps survive cache reuse; same-minute replies share one marker."""
    previous = None
    for slot, m in zip(convo, msgs):
        label = _time_label(getattr(m, "created_at", None), tz_name)
        if label != previous:
            slot["content"] = f"{label}\n{slot['content']}"
            previous = label


def _keep_window(rows: list[Message]) -> list[Message]:
    """리셋 시 유지할 최근 창 — KEEP 개수/문자 상한, user 메시지로 시작하게. KEEP ≪ RESET(헤드룸)."""
    kept: list[Message] = []
    chars = 0
    for m in reversed(rows):
        if len(kept) >= settings.context_keep_messages or chars >= settings.context_keep_chars:
            break
        kept.append(m)
        chars += len(_message_text(m))
    kept.reverse()
    while kept and kept[0].sender == "moly":  # 첫 메시지 user 보장(Anthropic)
        kept.pop(0)
    return kept or rows[-1:]  # 최소 1개(최신 = 방금 flush된 user 메시지)


@dataclass(frozen=True)
class ContextWindow:
    conversation: list[dict[str, str]]
    new_anchor: int | None
    lead: list[Message]
    checkpoint_keep_from: int | None = None
    incomplete: bool = False
    retention_source_bytes: int = 0
    coverage: VerifiedCoverage | None = None


class _HistoryReadPressure(Exception):
    """Persisted, uncovered history exceeded the foreground read safety bound."""


def _bounded_tail(rows: list[Message]) -> list[Message]:
    """Keep whole recent messages; even an oversized stored message cannot defeat the cap."""
    kept: list[Message] = []
    chars = 0
    for message in reversed(rows):
        size = len(_message_text(message))
        if len(kept) >= settings.context_keep_messages or chars + size > settings.context_keep_chars:
            break
        kept.append(message)
        chars += size
    kept.reverse()
    while kept and kept[0].sender == "moly":
        kept.pop(0)
    return kept


async def _context(
    session: AsyncSession,
    uid: uuid.UUID,
    anchor: int,
    *,
    current_text: str | None = None,
    current_date: date | None = None,
    language: str | None = None,
    current_at: datetime | None = None,
    tz_name: str = "Asia/Seoul",
    checkpoint_through: int | None = None,
    compact_crises: bool = True,
    retention_enabled: bool = False,
    memory_generation: int = 0,
    coverage: VerifiedCoverage | None = None,
    normal_generation_projection: bool = False,
    legacy_source_after: int = 0,
    legacy_projection: bool = False,
    truncate_unread: bool = False,
) -> ContextWindow:
    """Build a bounded window without removing an uncheckpointed head at normal resets.

    ``checkpoint_keep_from`` requests asynchronous work; ``new_anchor`` alone may be
    committed. Published coverage or hard pressure permits anchor advancement.
    While a checkpoint is pending, stored message text stays append-only.

    ``truncate_unread``(요약 게시를 기다릴 수 없을 때만): 읽기 상한을 넘으면
    ``_HistoryReadPressure`` 대신 최신 메시지부터 상한 안까지만 남기고 ``incomplete``로
    표시한다. 앵커는 게시된 요약 경계로만 정하고, 빠진 원문에 커버리지를 주지 않는다.

    ``lead`` = 대화 배열 맨 앞에서 밀려난 캐피 메시지(=커밋된 선발화).
    Anthropic이 messages[0]를 user로 강제해서 배열엔 못 넣지만, 버리면 캐피가 방금 건넨
    인사를 모른 채 또 인사한다. 호출측이 system 가변 블록으로 넘긴다.

    current_text가 주어지면(read-only phase) 이번 턴 유저 메시지가 아직 DB에
    없으므로, 과거 메시지로 조립한 뒤 현재 턴을 배열 끝에 in-memory로 붙인다(날짜 표식 포함).
    리셋 카운트에도 현재 턴을 포함한다. current_text가 없으면 DB의 과거 메시지만 조립한다.

    현재 상태·focus 같은 서버 사실은 이 함수에 전달하지 않는다. 그 정보는
    ``_build_system``의 서버 소유 system 블록으로만 넣어 저장 데이터가 user 발화 권위를
    얻지 못하게 한다.
    """
    retention_source_bytes = 0
    if retention_enabled:
        if coverage is not None and (coverage.user_id != uid
                or coverage.memory_generation != memory_generation):
            raise ProvenanceError("stale_source_identity")
        # An integer boundary alone never authorizes a sticky reader to omit raw.
        checkpoint_through = coverage.through_message_id if coverage is not None else None
        # Page rather than treating the row safety limit as a context boundary.
        raw_anchor = max(legacy_source_after + 1,
                         checkpoint_through + 1 if checkpoint_through is not None else 0)
        descending = []
        before_id = None
        unread_bytes = 0
        while True:
            query = select(Message).where(Message.user_id == uid, Message.id >= raw_anchor)
            if before_id is not None:
                query = query.where(Message.id < before_id)
            page = (await session.execute(query.order_by(Message.id.desc()).limit(120))).scalars().all()
            if not page:
                break
            if before_id is not None and any(m.id >= before_id for m in page):
                raise errors.ai_unavailable()
            descending.extend(page)
            read_bytes = context_retention.source_tokens(descending)
            if read_bytes > context_retention.FOREGROUND_INPUT_LIMIT:
                if not truncate_unread:
                    # Normally the request owner reserves committed-history recovery
                    # and waits for the summary instead of sending a shortened prompt.
                    raise _HistoryReadPressure()
                # 요약 대기 실패 뒤에만: 최신 메시지부터 상한 안까지 남긴다. 오래된 원문은
                # 저장된 그대로 두고 이번 요청에서만 읽지 않는다.
                kept, kept_bytes = [], 0
                for message in descending:
                    size = context_retention.source_tokens([message])
                    if kept_bytes + size > context_retention.FOREGROUND_INPUT_LIMIT:
                        break
                    kept.append(message)
                    kept_bytes += size
                descending = kept
                unread_bytes = read_bytes
                break
            before_id = min(m.id for m in page)
            if len(page) < 120:
                break
        rows = list(reversed(descending))
        # 게시된 요약 경계로만 정한다. 줄인 기록은 앵커를 옮기지 않는다.
        new_anchor = checkpoint_through + 1 if checkpoint_through is not None and checkpoint_through >= anchor else None
        checkpoint_keep_from = None
        incomplete = unread_bytes > 0
        sources = [checkpoint.SourceMessage(
            id=m.id, sender=m.sender, kind=m.kind, content=_message_text(m),
            created_at=getattr(m, "created_at", None),
        ) for m in rows]
        # 줄인 경우 남긴 크기를 전체 크기처럼 보이지 않게, 실제로 읽은 크기(상한 초과)를 쓴다.
        retention_source_bytes = max(context_retention.source_tokens(sources), unread_bytes)
        if checkpoint.should_checkpoint(sources, retention_enabled=True):
            tail = checkpoint.keep_tail(sources, retention_enabled=True)
            if tail:
                checkpoint_keep_from = tail[0].id
        # Coverage is the sole permission to exclude old raw messages; no count/char reset.
        if checkpoint_through is not None and retention_source_bytes < 2_048:
            # Coverage permits compaction, but an early completed draft need not
            # remove the latest exact conversation. Keep a protected recent tail.
            covered = (await session.execute(select(Message).where(
                Message.user_id == uid, Message.id <= checkpoint_through,
                Message.id > legacy_source_after,
            ).order_by(Message.id.desc()).limit(120))).scalars().all()
            candidates = sorted({m.id: m for m in [*covered, *rows]}.values(), key=lambda m: m.id)
            protected = checkpoint.keep_tail(candidates, retention_enabled=True)
            if protected and protected[0].sender == "user":
                protected_ids = {m.id for m in protected}
                rows = [m for m in candidates if m.id > checkpoint_through or m.id in protected_ids]
    else:
        q = (
            select(Message)
            .where(Message.user_id == uid, Message.id >= anchor)
            .order_by(Message.id.desc())
            .limit(settings.context_hard_msg_cap + 1)  # sentinel detects an incomplete raw window
        )
        rows = list(reversed((await session.execute(q)).scalars().all()))

        extra_msgs = 1 if current_text is not None else 0
        extra_chars = len(current_text or "")
        new_anchor: int | None = None
        checkpoint_keep_from: int | None = None
        incomplete = False
        if settings.context_checkpoint_enabled and checkpoint_through is not None:
            # The repository supplies only this user's published, current-generation coverage.
            # Never read behind the saved anchor to recover missing or invalidated context.
            if checkpoint_through >= anchor:
                rows = [m for m in rows if m.id > checkpoint_through]
                new_anchor = checkpoint_through + 1
        chars = sum(len(_message_text(m)) for m in rows) + extra_chars
        over_msgs = len(rows) + extra_msgs >= settings.context_reset_messages
        over_chars = chars >= settings.context_reset_chars
        if rows and (over_msgs or over_chars):
            tail = _bounded_tail(rows)
            proposed = tail[0].id if tail else rows[-1].id + 1
            if settings.context_checkpoint_enabled:
                checkpoint_keep_from = proposed
                # Normal resets wait for coverage. Pressure fallback stays bounded and does
                # not turn missing context into evidence that the person never told us.
                if len(rows) + extra_msgs > settings.context_hard_msg_cap or chars > settings.context_hard_chars:
                    rows = tail
                    new_anchor = proposed
                    incomplete = True
            else:
                rows = _keep_window(rows)
                new_anchor = rows[0].id
        if settings.context_checkpoint_enabled and anchor > 0:
            incomplete = incomplete or checkpoint_through is None or checkpoint_through < anchor - 1
    # A normal generation may omit prior fixed safety dialogue. Keep the full
    # source rows above/below for budgeting, scheduling and coverage; this view
    # must also precede leading-assistant extraction to prevent a system bypass.
    projection = [m for m in rows if not normal_generation_projection
                  or m.kind not in crisis_guard.SAFETY_KINDS]
    if retention_enabled and legacy_projection:
        projected = context_safety.compact_legacy_context([
            context_safety.ContextEntry('assistant' if m.sender == 'moly' else 'user', _message_text(m),
                m.activity_date, getattr(m, 'created_at', None),
                SourceRef.from_message(m, user_id=uid, generation=memory_generation))
            for m in projection], current_text=current_text, current_date=current_date, language=language)
        surviving = {entry.source_ref.message_id for entry in projected.entries}
        projection = [m for m in projection if m.id in surviving]
    convo = [
        {"role": "assistant" if m.sender == "moly" else "user", "content": _message_text(m)}
        for m in projection
    ]
    lead: list[Message] = []
    while convo and convo[0]["role"] != "user":  # Anthropic: 첫 메시지 user 보장
        lead.append(projection[len(lead)])  # 버리지 않고 회수 — system으로 넘긴다
        convo.pop(0)
    kept = projection[len(lead):]  # convo와 정렬(같은 길이·순서) — 날짜 표식용
    if not convo and current_text is None:  # 빈 배열=400. 폴백은 현재 턴이 없을 때만(그땐 append가 채움)
        lead = []
        for m in reversed(projection):
            if m.sender != "moly":
                convo, kept = [{"role": "user", "content": _message_text(m)}], [m]
                break
    entries = [
        context_safety.ContextEntry(
            role=slot["role"], content=slot["content"], activity_date=m.activity_date,
            created_at=getattr(m, "created_at", None),
            source_ref=(SourceRef.from_message(m, user_id=uid, generation=memory_generation)
                        if retention_enabled else None),
        ) for slot, m in zip(convo, kept, strict=True)
    ]
    compacted = (context_safety.compact_historical_crises(
        entries, current_text=current_text, current_date=current_date, language=language,
    ) if compact_crises and not retention_enabled else context_safety.CompactionResult(tuple(entries)))
    kept = list(compacted.entries)
    if current_text is not None:
        kept.append(context_safety.ContextEntry("user", current_text, current_date, current_at))
    convo = [HistoryEntry(entry.role, entry.content, source_ref=entry.source_ref) for entry in kept]
    _mark_dates(convo, kept, tz_name)
    if retention_enabled and coverage is not None:
        coverage = coverage.bind_sources([
            SourceRef.from_message(m, user_id=uid, generation=memory_generation) for m in rows
        ])
    return ContextWindow(convo, new_anchor, lead, checkpoint_keep_from, incomplete,
                         retention_source_bytes, coverage)


async def _save_anchor(session: AsyncSession, uid: uuid.UUID, anchor: int) -> None:
    stmt = pg_insert(ChatContext).values(user_id=uid, anchor_message_id=anchor)
    # GREATEST: 앵커는 단조 전진만(역행 시 요약·세그먼트 중복 방지). 컬럼만 갱신(전체행 upsert 금지).
    stmt = stmt.on_conflict_do_update(
        index_elements=["user_id"],
        set_={
            "anchor_message_id": func.greatest(ChatContext.anchor_message_id, anchor),
            "updated_at": func.now(),
        },
    )
    await session.execute(stmt)


# 회상 상한. `agent_turn_deadline_s` 예산에서 이만큼까지만 쓴다.
# 실측 회상 소요는 450~1,030ms(중앙 570ms)라 1.5초면 정상 회상은 거의 안 잘리고,
# 느려졌을 때 예산 손실을 1.5초로 묶는다. 잘리면 빈 기억으로 진행한다.
_MEM0_RECALL_TIMEOUT_S = 1.5
_mem0_recall_adapter = None
# 프로세스 누적 회상 타임아웃 수. 타임아웃 로그에 같이 찍어 추이를 로그만으로 본다.
_recall_timeouts_total = 0


# 공개본: 실제 문구/목록은 생략했다.
_MEMORY_UNAVAILABLE_NOTICE = {
    "ko": "[기억 조회 상태]\n[공개본에서는 프롬프트 본문을 생략함: 기억 조회 실패 안내(ko)]",
    "ja": "[記憶の取得状況]\n[公開版ではプロンプト本文を省略: 記憶取得失敗の案内(ja)]",
    "en": "[Memory availability]\n[Prompt body omitted in the public copy: memory unavailable notice (en)]",
}

def _memory_unavailable_notice(language: str) -> str:
    return _MEMORY_UNAVAILABLE_NOTICE[i18n.resolve(language)]

_PARTNER_NAME_CONTEXT = {
    "ko": "[상대]\n지금 얘기하는 사람 이름은 {name}.",
    "ja": "[相手]\n今話している相手の名前は{name}。",
    "en": "[Conversation partner]\nThe person you're talking with is named {name}.",
}

# 공개본: 실제 문구/목록은 생략했다.
_LEAD_CONTEXT = {
    "ko": "[먼저 건넨 말]\n[공개본에서는 프롬프트 본문을 생략함: 먼저 건넨 인사 안내(ko)]\n",
    "ja": "[先にかけた言葉]\n[公開版ではプロンプト本文を省略: 先にかけた言葉の案内(ja)]\n",
    "en": "[Your opening message]\n[Prompt body omitted in the public copy: opening message guidance (en)]\n",
}

_HISTORICAL_LEAD_HEADER = {
    "ko": "[Past Cappy messages]\n",  # Preserve the existing KO prefix byte for byte.
    "ja": "[過去のキャピーの発言]\n",
    "en": "[Past Cappy messages]\n",
}


def _recall_adapter():
    """챗 프로세스의 vector store 어댑터. 프로세스당 하나만 만든다.

    vecs는 동기 SQLAlchemy라 앱의 asyncpg 엔진을 넘기면 MissingGreenlet으로 터진다.
    워커와 같은 이유로 **전용 동기 엔진**을 쓴다.
    """
    global _mem0_recall_adapter
    if _mem0_recall_adapter is None:
        from app.services.memory import mem0_adapter

        engine = mem0_adapter.build_sync_engine(settings.supabase_db_connection_string)
        _mem0_recall_adapter = mem0_adapter.Mem0VectorIndexAdapter(
            mem0_adapter.build_client(engine), collection_name="moly_memories_v2"
        )
    return _mem0_recall_adapter


async def prepare_recall_clients() -> None:
    """Construct local SDK/vector objects before accepting requests. No I/O.

    Neither embeddings.create, SQL connect nor a vector operation is called.
    Join the initialization thread even when startup is cancelled, so a lazy
    request cannot race an abandoned constructor. Shared clients keep their
    existing process lifetime and the per-request recall budget stays unchanged.
    """
    if not settings.openai_api_key:
        return

    def initialize():
        def embedding_resource():
            client = llm._get_openai_client()
            return client.embeddings

        outcomes = []
        for component, factory in (
            ('openai_embedding', embedding_resource),
            ('vector_index', lambda: _recall_adapter()._col()),
        ):
            started = time.monotonic()
            failure = None
            try:
                factory()
            except Exception as error:
                failure = type(error).__name__
            outcomes.append((component, time.monotonic() - started, failure))
        return outcomes

    pending = asyncio.create_task(asyncio.to_thread(initialize))
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not pending.cancelled():
            pending.exception()  # Consume a constructor failure before propagating cancellation.
        raise asyncio.CancelledError
    for component, elapsed, failure in pending.result():
        try:
            _log.info('context_recall_startup component=%s state=%s elapsed=%.3fs error_type=%s',
                component, 'unavailable' if failure else 'ready', elapsed, failure or 'none')
        except Exception:
            pass  # Optional observation cannot change API readiness.


async def _recall_memory_v2(
    user_id: uuid.UUID,
    *,
    query: str,
    state,
    language: str,
    today: date | None = None,
    tz_name: str = "Asia/Seoul",
    trace: dict[str, float] | None = None,
    retention_enabled: bool = False,
    generation: int = 0,
    registry_snapshot: list[Any] | None = None,
    query_embedding_cache: dict | None = None,
    mandatory_facts: str = "",
) -> str:
    """v2 기억 블록. **mode=v2가 아니면 빈 문자열**이라 프롬프트에 기억 블록이 붙지 않는다.

    회상 실패는 대화를 막지 않는다. 여기서 예외가 새면 응답 전체가 실패하므로
    마지막 방어선을 하나 더 둔다(mem0_recall도 자체적으로 삼킨다).
    `trace`는 `mem0_recall.recall`에 그대로 넘겨 단계별 경과를 받는다.
    """
    if not getattr(state, "serves_v2", False):
        return ""
    try:
        from app.services.memory import mem0_recall, memory_embeddings, provided_memory
        from app.services.common import memory

        from app.core.db import get_sessionmaker

        maker = get_sessionmaker()
        async def embed_query(text, *, timeout=None):
            key = ("openai", settings.embedder_model, settings.memory_embedding_dimensions, text)
            if query_embedding_cache is None:
                return await memory_embeddings.embed_query(text, timeout=timeout)
            if key in query_embedding_cache:
                vector = query_embedding_cache[key]
                if vector is None:
                    raise RuntimeError("request_embedding_unavailable")
                return list(vector)
            if query_embedding_cache:
                raise RuntimeError("request_embedding_identity_changed")
            query_embedding_cache[key] = None  # no second dispatch after a failed/cancelled first call
            vector = await memory_embeddings.embed_query(text, timeout=timeout)
            query_embedding_cache[key] = tuple(vector)
            return list(vector)
        async with maker() as s2:
            availability: dict[str, str] = {}
            items = await mem0_recall.recall(
                s2, user_id, query=query,
                adapter=_recall_adapter(),
                embed_query=embed_query,
                timeout=_MEM0_RECALL_TIMEOUT_S,
                trace=trace,
                availability=availability,
            )
            if retention_enabled and items:
                pids = [uuid.UUID(item.provider_memory_id) for item in items
                        if item.provider_memory_id is not None]
                verified_rows = (await s2.execute(select(
                    Mem0MemoryRegistry.id, Mem0MemoryRegistry.provider_memory_id,
                    Mem0MemoryRegistry.revision, Mem0MemoryRegistry.content_hash,
                    Mem0MemoryRegistry.canonical_text, Mem0MemoryRegistry.context_priority,
                ).where(
                    Mem0MemoryRegistry.user_id == user_id,
                    Mem0MemoryRegistry.provider_memory_id.in_(pids),
                    Mem0MemoryRegistry.collection_version == "v2",
                    Mem0MemoryRegistry.semantic_status == "active",
                    Mem0MemoryRegistry.provider_delete_state == "kept",
                ))).all()
                verified = {str(row[1]): row for row in verified_rows}
                legacy_texts = {row[0]: item.text for item in items
                    if (row := verified.get(item.provider_memory_id)) is not None and row[4] is None}
                validated_items = []
                for item in items:
                    row = verified.get(item.provider_memory_id)
                    if row is None or row[5] == "required":
                        continue
                    validated_items.append(replace(item, text=row[4] if row[4] is not None else item.text))
                if validated_items:
                    optional_ids = {verified[item.provider_memory_id][0] for item in validated_items}
                    proofs = await provided_memory.capture(s2, user_id=user_id, generation=generation,
                        ids=tuple(optional_ids),
                        language=language, today=today, tz_name=tz_name,
                        canonical_overrides={identity: body for identity, body in legacy_texts.items()
                                             if identity in optional_ids})
                    # Required facts were already certified in normal phase 1
                    # and are checked again at publication. Optional capture
                    # proves these exact hits and their sources more strictly;
                    # do not fetch the same registry/evidence rows twice.
                    combined = '\n'.join(filter(None, [mandatory_facts,
                        *(memory.sanitize_text(proof.canonical_text) for proof in proofs)]))
                    if context_retention.token_upper_bound(combined) > 2_048:
                        raise provided_memory.ProvidedMemoryError('provided_memory_budget')
                    by_provider = {str(proof.provider_memory_id): proof for proof in proofs}
                    validated_items = [replace(item,
                        text=by_provider[item.provider_memory_id].canonical_text,
                        occurred_at=by_provider[item.provider_memory_id].occurred_at)
                        for item in validated_items]
                    if registry_snapshot is not None:
                        registry_snapshot.extend(proofs)
                items = validated_items
        if availability.get("status") == "unavailable":
            if registry_snapshot is not None:
                registry_snapshot.clear()
            return _memory_unavailable_notice(language)
        return mem0_recall.render_block(
            items, language=language, today=today, tz_name=tz_name
        )
    except Exception as error:  # noqa: BLE001  회상 때문에 대화가 죽으면 안 된다
        if registry_snapshot is not None:
            registry_snapshot.clear()
        _log.warning("v2 회상 블록 생성 실패 subject=%s error_type=%s",
                     hashlib.sha256(str(user_id).encode()).hexdigest(), type(error).__name__)
        return _memory_unavailable_notice(language)


def _log_recall_timeout(
    user_id: uuid.UUID, *, started: float, phase1_done: float, trace: dict[str, float]
) -> None:
    """회상을 경계에서 끊었을 때의 한 줄. 예산·폴백은 그대로이고 원인 분해용이다.

    stages는 끊기 전에 끝난 단계다(회상 시작부터 누적 초). 비어 있으면 임베딩도 못 끝냈다.
    회상은 Phase 1과 겹쳐 돌므로 실제로 받은 시간은 phase1_overlap + budget이고, elapsed는
    여기에 취소 정리 시간까지 더한 값이다.
    """
    global _recall_timeouts_total
    _recall_timeouts_total += 1
    _log.warning(
        "v2 회상 타임아웃(빈 기억으로 진행) — user=%s elapsed=%.2fs budget=%.1fs "
        "phase1_overlap=%.2fs stages=%s total_timeouts=%d",
        user_id, time.monotonic() - started, _MEM0_RECALL_TIMEOUT_S,
        phase1_done - started, trace, _recall_timeouts_total,
    )
    alerts.recall_timeout()


def _build_system(
    language: str,
    nickname: str | None,
    lead: list[str] | None = None,
    *,
    summary: str = "",
    current_state: str = "",
    contract_text: str = "",
    relationship_v2: str = "",
    historical_lead: list[str] | None = None,
    crisis_guard_enabled: bool = False,
) -> list[str]:
    """system을 [페르소나(불변), 닉네임+선발화+기억+지난 이야기(가변)] 블록으로.
    뒤 블록이 바뀌어도 페르소나 캐시 생존.

    lead = 대화 배열에 못 넣은 선발화 내용(placeholder 저장 문자열 리스트, _context 참조).
    앵커가 전진하기 전까지 매 턴 같은 값이라 가변 블록도 그대로 유지된다 — 캐시가 추가로 깨지지 않는다.

    summary = 최신 대화 요약 checkpoint. 여기(안정 프리픽스)에 두는 이유는 이 값이 **checkpoint
    행이 생길 때만** 바뀌기 때문이다. 매 턴 바뀌는 자리(마지막 user 메시지 등)에 넣으면 그 자리부터
    캐시가 매 턴 깨진다.

    다만 리셋 사이클당 프리픽스는 **두 번** 바뀐다 — 리셋 턴에 한 번, 요약 잡이 비동기라 도착한
    턴에 또 한 번. 동기 주입은 턴 데드라인상 불가하므로 이건 설계상 감수하는 비용이다(리셋 주기가
    40턴이라 턴당으로는 무시할 수준).
    """
    parts: list[str] = []
    locale = i18n.resolve(language)
    if nickname:
        # 조사는 받침에 맞춰(서준이야 / 지호야) — 지시문이 틀리면 캐피도 따라 틀린다.
        name = greetings.copula(nickname) if locale == "ko" else nickname
        parts.append(i18n.pick(_PARTNER_NAME_CONTEXT, locale).format(name=name))
    if lead:
        # placeholder 저장분 → LLM 투입 전 현재 이름 렌더(유창성 유지).
        said = "\n".join(naming.render(t, nickname) for t in lead if t)
        parts.append(i18n.pick(_LEAD_CONTEXT, locale) + said)
    if historical_lead:
        # Absolute timestamps and text stay fixed until the anchor advances.
        parts.append(
            i18n.pick(_HISTORICAL_LEAD_HEADER, locale)
            + naming.render("\n".join(historical_lead), nickname)
        )
    if contract_text:
        # 계약은 검색 성공 여부와 무관하게 **항상** 지켜야 하는 합의라 회상 경로를 타지 않는다.
        # 자주 바뀌지 않으므로 안정 프리픽스에 둔다(계약 문구 변경 시에만 프리픽스가 바뀐다).
        # 저장은 placeholder로 하므로 투입 전에 현재 이름으로 렌더한다 — 안 하면 사용자에게
        # {유저이름}이 그대로 보인다.
        parts.append(naming.render(contract_text, nickname))

    # v2 기억은 **여기 넣지 않는다.** 회상 결과는 매 턴 달라지는데 system은 캐시되는
    # 프리픽스라, 여기 두면 그 뒤가 전부 cache miss가 된다(실측: 캐시 쓰기 59토큰 → 4,232토큰).
    # 기억이 들어갈 자리는 **최근 원문 뒤**이다.
    # 실제 주입은 post_message가 convo 끝에서 한다.
    if relationship_v2:
        # 결정적 state의 투영. 모델이 쓴 자유 서술과 달리 값이 흘러가지 않는다.
        relationship_block = (
            relationship_projector.relationship_facts(relationship_v2)
            if locale == "ko"
            else relationship_v2
        )
        if relationship_block:
            parts.append(relationship_block)
    # [지난 이야기](요약)와 [지금 상태]는 **여기 없다.** 둘 다 자주 바뀌는데 system은
    # 캐시되는 프리픽스라, 여기 두면 바뀔 때마다 프롬프트 전체가 무효가 된다(실측: 요약이
    # 발행된 턴마다 캐시읽기 0 · 쓰기 4,500토큰). 요약과 현재 상태는 휘발 컨텍스트다. 실제 주입은 post_message가 convo 끝에서 한다.
    dyn = "\n\n".join(parts)
    persona = (system_prompt(language, crisis_guard_enabled=True)
               if crisis_guard_enabled else system_prompt(language))
    return [persona, dyn] if dyn else [persona]


# 부호 정제 정규식은 text_clean에 있다(chat·일기 공용). 여기선 되묻기 물음표 백스톱만.
_SENT_SPLIT = re.compile(r"(?<=[.!?])\s+")
# 되묻기 물음표 백스톱 — 의문사가 문장 끝 8자 이내 + 의문 가능 어미일 때만 교정(위양성 0 실측).
_WH = re.compile(r"무슨|왜|어디|언제|누구|얼마|어때|어땠|어떻|어떤|뭔데|뭐야")
# 의문 가능 어미. '데'는 통째로(그런데/인데/는데 다 포함) — WH 근접 조건이 평서문 오삽입을 막는다.
_Q_END = re.compile(r"(데|야|어|지|까|래)$")


def _fix_qmarks(text: str, nickname: str | None) -> str:
    """부드러운 되묻기('무슨 일인데.', '무슨 일이야, 서준아.')에 빠진 물음표를 결정적으로 복원.

    모델은 이런 소프트 어미를 반쯤 평서문으로 처리해 마침표를 찍는다(실측 누락 ~17%).
    프롬프트만으론 천장이라 코드로 확정한다. 의문사가 끝 8자 이내 + 의문 어미일 때만 교체해
    평서문 오삽입을 막고('무슨 일이 있어도 괜찮아'는 의문사가 멀어 미교정), 끝의 호명은
    벗겨 검사하며('무슨 일이야, 서준아'), '~지 뭐'의 종결 particle은 제외한다.
    """
    # A quoted utterance is content to reproduce, not our question to rewrite.
    if text_clean.QUOTED_LITERAL.search(text):
        return text_clean._outside_quotes(text, lambda segment: _fix_qmarks(segment, nickname))
    if "\n" in text:
        return "\n".join(_fix_qmarks(line, nickname) for line in text.split("\n"))
    voc = greetings.vocative(nickname) if nickname else None
    out: list[str] = []
    for s in _SENT_SPLIT.split(text):
        if not s or s.endswith(("?", "!")):
            out.append(s)
            continue
        core = s[:-1] if s.endswith(".") else s
        check = core
        if voc and core.endswith(voc):  # 끝의 호명(', 서준아')을 벗겨 어미 노출
            stripped = core[: -len(voc)].rstrip(" ,")
            if stripped:
                check = stripped
        if check.endswith("뭐"):  # '~지 뭐' — 여기 '뭐'는 의문사가 아니다
            out.append(s)
            continue
        m = list(_WH.finditer(check))
        near = bool(m) and len(check) - m[-1].end() <= 8
        # 선택의문문('A야 아니면 B야.') — A절이 의문 어미로 끝나고 '아니면'이 이어질 때만.
        # '아니면'만 보면 명령·제안 평서문("아니면 그냥 쉬어.")에 오삽입돼서 A절 어미를 요구한다.
        choice = bool(re.search(r"[야래까어지]\s*아니면", check))
        out.append(core + "?" if ((near or choice) and _Q_END.search(check)) else s)
    return " ".join(out)


def _clean_reply(text: str, nickname: str | None = None, language: str | None = None) -> str:
    """Chat-only cleanup preserves lines, quoted text and meaningful dashes.

    Decoration outside quotes is still removed. Shared diary cleanup keeps its defaults.
    """
    keep_hy = not i18n.is_korean(language)  # en 등: 하이픈 유지 + 한국어 되묻기 물음표 복원 불필요
    out = text_clean.strip_symbols(
        text, keep_hyphen=keep_hy, preserve_dashes=True,
        preserve_linebreaks=True, preserve_quotes=True,
    )
    # Preserve model punctuation; lexical question guessing rewrites statements.
    return out


def _billable(r: llm.LLMResult) -> int:
    """사용자 한도용 가중 토큰. 모델의 실제 USD 원가는 usage_ledger에서 별도로 계산한다.

    provider마다 단가비율이 달라 가중치를 model prefix로 선택한다(OpenAI out 6.0·read 0.1·write 1.25 /
    Anthropic out 5.0·read 0.1·write 1.25). write는 cold 턴이 실제 더 비싸니 그만큼 더 셈.
    """
    if llm.provider_for(r.model) == "openai":
        w_out = settings.bill_weight_output_openai
        w_read = settings.bill_weight_cache_read_openai
        w_write = settings.bill_weight_cache_write_openai
    else:
        w_out = settings.bill_weight_output
        w_read = settings.bill_weight_cache_read
        w_write = settings.bill_weight_cache_write
    raw = (
        r.input_tokens
        + w_out * r.output_tokens
        + w_read * r.cache_read_tokens
        + w_write * r.cache_write_tokens
    )
    return ceil(raw)


def _llm_call(r: llm.LLMResult, purpose: str) -> llm.LlmCall:
    """LLMResult → 회계 단위 LlmCall. billable은 **호출별로** 계산한다(모델·provider가 섞여도 정확)."""
    return llm.LlmCall(
        provider=llm.provider_for(r.model),
        model=r.model,
        purpose=purpose,
        input_tokens=r.input_tokens,
        output_tokens=r.output_tokens,
        cache_read_tokens=r.cache_read_tokens,
        cache_write_tokens=r.cache_write_tokens,
        billable=_billable(r),
    )


@dataclass
class TurnUsage:
    """한 턴의 LLM 호출 전부를 모아 합산 — 차감·저장의 단일 기준.

    한 턴은 LLM을 여러 번 부른다(주 chat + 한자 복원, 이후 도구 루프). 주 호출만 세면
    복원분이 청구에서 샌다. messages 행에는 여기 합계를 저장한다(컬럼·스키마 변경 없음).
    """
    calls: list[llm.LlmCall] = field(default_factory=list)

    @property
    def total_billable(self) -> int:
        return sum(c.billable for c in self.calls)

    @property
    def totals(self) -> dict[str, int]:
        """messages 컬럼과 같은 키로 4종 토큰 합계."""
        return {
            k: sum(getattr(c, k) for c in self.calls)
            for k in ("input_tokens", "output_tokens", "cache_read_tokens", "cache_write_tokens")
        }


# --- 턴 계측(응답시간·턴수 제약 판정 근거) ---
def _emit_turn_metrics(**fields: Any) -> None:
    """턴 계측을 구조화 로그 1줄로 배출.

    유저 id·메시지 본문은 절대 넣지 않는다(길이·hash까지만 허용하되 여기선 아예 안 쓴다).
    배출이 실패해도(직렬화 불가·핸들러 오류 등) 유저 응답을 막으면 안 되므로 예외를 삼킨다 —
    계측 실패가 응답 실패로 번지는 게 최악이다.
    """
    try:
        # extra는 JSON 로그의 최상위 필드(`metrics.*`)로 실린다 — 메시지 파싱 없이 집계한다.
        # 메시지에도 남겨 plain 포맷(LOG_JSON=false)에서도 보이게 한다.
        _log.info(
            "chat_turn_metrics %s", json.dumps(fields, default=str, ensure_ascii=False),
            extra={"event": "chat_turn_metrics", "metrics": fields},
        )
    except Exception:  # noqa: BLE001 — 계측 배출 실패는 절대 응답을 막지 않는다
        _log.warning("chat_turn_metrics 로그 배출 실패", exc_info=True)
    # replay 턴(저장 응답 재생·동시 중복)은 원 턴이 따로 잡히고 잠금 대기가 섞인다 — 느린 턴 경보에서 뺀다.
    if not fields.get("replay"):
        alerts.slow_turn(
            fields.get("total_ms"), phase1=fields.get("phase1_ms"), llm=fields.get("llm_ms"),
            phase2=fields.get("phase2_ms"),
        )


def _ms(t0: float, t1: float) -> float:
    return (t1 - t0) * 1000


# --- 유저 단위 직렬화(토큰 한도 TOCTOU 방지) ---
async def _lock_user(session: AsyncSession, uid: uuid.UUID, *, content_mode: bool = False):
    """트랜잭션 범위 advisory lock — 같은 유저의 동시 요청을 직렬화. 커밋/롤백 시 자동 해제.
    게이팅 전에 잠가야 동시요청이 같은 pre-burst tokens_used를 읽고 한도를 우회하는 걸 막는다.
    보상(economy·ads)과 **같은 직렬화 도메인**을 쓰도록 키 표현은 core.advisory_lock 단일 구현."""
    if content_mode:
        # 공개본: 실제 SQL은 생략했다.
        row = (await session.execute(sql_text(
            "[공개본에서는 SQL 본문을 생략함: 암호화 상태 설정을 사용자 advisory lock과 함께 공유 잠금(FOR SHARE)으로 읽기]"
        ), {"u": str(uid)})).first()
        return parse_mode(row[1] if row is not None else None)
    await advisory_xact_lock(session, uid)


# --- 기억 v2 소스·관계 event(Phase 2 트랜잭션 안) ---
async def _record_memory_v2(
    session: AsyncSession,
    uid: uuid.UUID,
    *,
    turn_seq: int,
    activity_date: date,
    now: datetime,
    record_derived: bool = True,
    compat_baseline=None,
) -> None:
    """v2 source 커서 전진 + 관계 event append. **legacy 사용자는 아무것도 하지 않는다.**

    메시지·source·잡과 같은 트랜잭션이라, 커밋되면 셋이 함께 남고 롤백되면 함께 사라진다.
    shadow에서도 기록은 하지만 응답에는 쓰지 않는다(`PipelineState.serves_v2`).

    실패는 삼키지 않는다 — 이 트랜잭션이 깨지면 턴 전체가 클린 재시도되는 게 맞다. 커서만
    전진하고 메시지가 없거나 그 반대인 상태를 만들지 않는다.
    """
    # fortune_* kind는 memory source 자체가 아니다(`_MAX_TURN`·worker source도 normal만).
    # source cursor를 움직였다가 별도 gap을 처리하게 만들 필요 없이 처음부터 제외한다.
    if not record_derived:
        return
    state = await memory_pipeline.load(session, uid)
    if not state.records_v2:
        # 행이 있는데 legacy면 일부러 꺼둔 사용자다 — 건드리지 않는다.
        if state.exists:
            return
        # 신규 가입자는 **여기서 처음 등록된다.** 이 경로가 없으면 그 사람은 평생 기억이
        # 0건이다 — 오류도 로그도 안 난다.
        enrollment = ({'source_after_message_id': compat_baseline.source_after,
                       'privacy_epoch': compat_baseline.privacy_epoch}
                      if compat_baseline is not None else {})
        if not await memory_pipeline.enroll(session, uid, **enrollment):
            return
        state = await memory_pipeline.load(session, uid)
        _log.info("기억 파이프라인 신규 등록 — user=%s", uid)
    await memory_pipeline.advance_source(session, uid, turn_seq=turn_seq)
    await memory_pipeline.record_turn_events(
        session, uid, turn_seq=turn_seq, activity_date=activity_date, occurred_at=now
    )
    # bootstrap이 끝난 사용자만 live turn 잡을 건다. collecting 중에는 source만 쌓고,
    # historical manifest가 완성된 뒤 가장 이른 turn부터 순서대로 흐른다.
    # 이미 처리 대기 중인 turn이 있으면 dedup key가 중복 enqueue를 막는다.
    if state.accepts_live_ingest and state.ingest_through_turn_seq >= state.source_through_turn_seq:
        # 바로 돌리지 않고 대화가 잠잠해지길 기다린다. 기다리는 동안 이 사용자의 새 턴은
        # 위 조건(커서가 따라잡았을 때만)에 걸려 잡을 만들지 않으므로, 잡 하나가 그동안 쌓인
        # 구간을 통째로 먹는다 — 한 사건이 여러 턴에 걸쳐도 조각나지 않는다.
        await memory_pipeline.enqueue_ingest(
            session, uid, turn_seq=turn_seq,
            # 키의 기준은 **출발 커서**다. 처리 대상 턴으로 키를 만들면, 덩어리가 그 앞에서
            # 끊길 때 다음 잡이 자기 키와 부딪혀 사슬이 조용히 멈춘다.
            cursor=state.ingest_through_turn_seq,
            privacy_epoch=state.privacy_epoch,
            delay_s=settings.memory_chunk_idle_s,
            # 재추출로 커서를 되돌리면 repair_generation이 올라간다. 그래야 이미 처리한 turn을
            # 다시 처리할 수 있다 — 세대가 없으면 옛 잡 행에 막혀 조용히 무시된다.
            # **판정 잡·삭제 잡과 같은 값을 써야 한다**(memory_pipeline.ingest_dedup_key).
            generation=state.repair_generation,
        )


# --- 정규화 기억 소스(Phase 2 트랜잭션 안) ---
async def _enqueue_checkpoint(
    session: AsyncSession, uid: uuid.UUID, *, anchor: int, keep_from: int,
    temporal_enabled: bool = False, retention_enabled: bool = False,
) -> None:
    """원문 유지 한계에 가까운 구간의 요약을 요청한다 — 킬스위치 off면 조회하지 않는다.

    호출 위치가 계약이다: 이 턴의 메시지를 insert한 **같은 Phase 2 트랜잭션·유저락 안**, 커밋 전.
    그래야 요약 잡이 그 메시지들과 원자적으로 생긴다.

    - `anchor` = 이번 턴 **시작 시점의** 앵커. 세그먼트 전체(= 리셋 판정이 본 범위)를 그대로 넘겨야
      트리거 판정이 성립한다(head만 넘기면 영영 트리거에 못 닿는다).
    - `keep_from` = 요약할 head와 유지할 tail의 **요청 경계**다. 실제 저장할 새 앵커와는 다르다.
      정상 대기 중에는 원문을 유지하고, published coverage를 확인한 뒤 실제 앵커를 옮긴다.
    - 원문이 soft threshold에 닿은 턴만 요청한다. 현재 세대의 pending 작업은 repository에서
      중복 억제한다. hard pressure fallback은 앞선 원문 보존을 보장하지 않는다.

    쓰기 전에 나는 계약 위반(`CheckpointError`)은
    로그만 남기고 넘기고(요약 배선 버그가 대화를 죽이지 않게), DB 오류는 올려서 턴 전체를 롤백한다.
    """
    if not (settings.context_checkpoint_enabled or retention_enabled):
        return
    if retention_enabled:
        rows = []
        after_id = anchor - 1
        while True:
            query = (select(Message).where(Message.user_id == uid, Message.id > after_id)
                     .order_by(Message.id).limit(120))
            page = (await session.execute(query)).scalars().all()
            if not page:
                break
            if any(m.id <= after_id for m in page):
                raise errors.ai_unavailable()
            rows.extend(page)
            after_id = max(m.id for m in page)
            if len(page) < 120 or context_retention.source_tokens(rows) >= 16_384:
                break
    else:
        q = (
            select(Message)
            .where(Message.user_id == uid, Message.id >= anchor)
            .order_by(Message.id)
            .limit(settings.context_hard_msg_cap)  # _context와 같은 안전 상한
        )
        rows = (await session.execute(q)).scalars().all()
    if not rows:
        return
    try:
        await checkpoint_repo.maybe_enqueue(
            session,
            user_id=uid,
            messages=[
                # 저장 표면(placeholder) 그대로 — 요약에 실명이 들어가면 안 된다.
                checkpoint.SourceMessage(
                    id=m.id, sender=m.sender, kind=m.kind, content=_message_text(m),
                    created_at=getattr(m, "created_at", None),
                )
                for m in rows
                if retention_enabled or m.kind not in SUMMARY_EXCLUDED_MESSAGE_KINDS
            ],
            keep_from_message_id=keep_from,
            # `_context`가 필터 전 원본 세그먼트로 이미 리셋을 확정했다. 운세 격리 행을
            # 제거한 뒤 트리거를 다시 계산하면 정상 head가 요약 없이 버려질 수 있다.
            reset_triggered=True,
            temporal_enabled=temporal_enabled,
            **({"retention_enabled": True} if retention_enabled else {}),
        )
    except checkpoint.CheckpointError as e:  # 쓰기 이전 단계에서만 발생 — 트랜잭션은 멀쩡하다
        _log.info("대화 요약 잡 건너뜀(user=%s): %s", uid, e)


# --- 토큰 누적(멱등 트랜잭션 내) ---
async def _accumulate_tokens(
    session: AsyncSession, uid: uuid.UUID, activity_date: date, consumed: int
) -> int | None:
    """원가 가중 billable 토큰을 당일 누적(원자 증분). 증분 후 총량을 RETURNING으로 돌려준다 —
    동시 distinct 요청 하에서도 응답의 tokens_used/remaining/review 판정이 실제 누적치와 일치하도록."""
    stmt = (
        pg_insert(UserDailyStats)
        .values(user_id=uid, activity_date=activity_date, tokens_used=consumed)
        .on_conflict_do_update(
            index_elements=["user_id", "activity_date"],
            set_={"tokens_used": UserDailyStats.tokens_used + consumed},
        )
        .returning(UserDailyStats.tokens_used)
    )
    return (await session.execute(stmt)).scalar()


# --- POST /chat/messages ---
def _guard_handled(decision: crisis_guard.DecisionResult | None) -> bool:
    """판정이 정상으로 끝난 턴만 위기 안내를 서버가 맡았다고 본다.

    판정이 실패한 턴(시간 초과·오류·형식 오류 등)은 가드가 꺼진 턴과 같이 위기 규칙이 든 기본
    페르소나와 context_safety 규칙으로 답한다. 판정 실패가 안전 규칙이 빠진 답변으로 이어지지 않게 한다.
    """
    if decision is None:
        return False
    if decision.status == "ok":
        return True
    _log.warning(
        "crisis_guard_fallback status=%s", decision.status,
        extra={"event": "crisis_guard_fallback", "metrics": {"status": decision.status}},
    )
    return False


def _guard_source_proof(messages) -> tuple:
    """Exact bounded source proof; old interventions do not create hidden state."""
    return tuple((m.message_id, m.role, m.kind, m.content) for m in messages)


async def _guard_recent(session, uid, limit: int):
    rows = (await session.execute(
        select(Message).where(Message.user_id == uid)
        .order_by(Message.id.desc()).limit(limit)
        .execution_options(populate_existing=True)
    )).scalars().all()
    return [crisis_guard.GuardMessage(
        "assistant" if m.sender == "moly" else "user",
        _message_text(m), kind=m.kind, message_id=m.id,
    ) for m in reversed(rows)]


@dataclass
class _PressureResume:
    lease: Any
    generation: int
    now: datetime
    day: date
    timezone: str
    language: str
    profile_language: str
    deadline: float
    model_reserve: float
    config_keys: tuple[str, ...]
    config_hash: str
    barrier: Any
    recent_proof: tuple | None
    history_limit: int
    request_hash: str
    request_identity: Any
    baseline_through: int = 0
    required_through: int = 0
    resumed: bool = False


class _ContextPressureReady(Exception):
    """Goal committed, original lease retained; only normal preparation may restart."""


class _ContextPressureFallback(Exception):
    """요약 예약은 커밋, 처리 권한(lease)은 유지. 줄인 최근 기록으로 한 번만 다시 준비한다.

    요약 게시를 기다릴 수 없거나 기다려도 오지 않을 때 503 대신 쓴다. 이유 코드만 담는다.
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


# 대기 실패 뒤 입력을 다시 준비하는 시간(DB 조회·기억 대조 등). 대기 마감에서 미리 뺀다.
_PRESSURE_REPREPARE_S = 1.5
# 같은 사용자의 요약 게시 대기가 이만큼 넘게 밀려 있으면 기다리지 않고 바로 줄인 기록으로 답한다.
_PUBLISH_WAIT_STALLED_S = 60.0
# 줄인 기록에 남길 여유. 도구 호출 뒤 입력이 커져도 상한 초과(이 경우는 503 유지)에 잘 닿지 않게 한다.
_FALLBACK_OUTPUT_RESERVE = 8_192


def _subject_hash(uid) -> str:
    return hashlib.sha256(str(uid).encode()).hexdigest()


def _publish_wait_stalled(reserved) -> bool:
    """예약 응답의 대기 중 요약 작업 생성 시각으로 판단한다(추가 조회 없음)."""
    since = getattr(reserved, "waiting_since", None)
    if not isinstance(since, datetime):
        return False
    if since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - since).total_seconds() > _PUBLISH_WAIT_STALLED_S


def _trim_oldest_history(convo: list, fits) -> list | None:
    """요약 대기 실패 뒤에만 쓴다. 저장된 원문(``source_ref`` 있음)을 오래된 것부터 뺀다.

    system·휘발·요약·기억·확인된 사실 블록과 현재 입력은 ``source_ref``가 없어 그대로 남는다.
    뺀 뒤 맨 앞에 남는 캐피 답변도 함께 뺀다. 원문을 다 빼도 안 맞으면 ``None``.
    빼는 개수가 늘수록 입력은 줄기만 하므로, 맞는 최소 개수를 이분 탐색으로 찾는다.
    """
    sourced = [i for i, entry in enumerate(convo) if getattr(entry, "source_ref", None) is not None]

    def candidate(count: int) -> list:
        removed = set(sourced[:count])
        for index in sourced[count:]:
            if convo[index]["role"] != "assistant":
                break
            removed.add(index)
        return [entry for i, entry in enumerate(convo) if i not in removed]

    if not fits(candidate(len(sourced))):
        return None
    low, high = 0, len(sourced)
    while low < high:
        middle = (low + high) // 2
        if fits(candidate(middle)):
            high = middle
        else:
            low = middle + 1
    return candidate(low)


_PRESSURE_CONFIG_KEYS = tuple(dict.fromkeys([
    *limits.CONFIG_KEYS, *agent_config.AGENT_CONFIG_KEYS, *crisis_chat.CONFIG_KEYS,
    "context_retention_v2_enabled", checkpoint.TEMPORAL_CONFIG_KEY,
]))


def _pressure_config_hash(raw) -> str:
    # Hash exactly the settings reloaded on resume. The projection identity is
    # pinned for the request by capture_controls, outside this policy comparison.
    selected = {key: raw[key] for key in _PRESSURE_CONFIG_KEYS if key in raw}
    return hashlib.sha256(json.dumps(selected, sort_keys=True, default=str).encode()).hexdigest()


async def _validate_pressure_resume(session, uid, state):
    await _lock_user(session, uid)
    await privacy.ensure_subject_active(session, uid)
    await chat_turns.verify_publish(session, user_id=uid, lease=state.lease,
                                   memory_generation=state.generation)
    barrier = await privacy.load_barrier(session, uid)
    raw = await config_store.get_config_values(session, list(state.config_keys))
    recent = await _guard_recent(session, uid, state.history_limit)
    g = await gating.resolve(session, str(uid), now=state.now, config_raw=raw)
    # A retained identity-map object must not hide a profile edit during inference.
    await session.refresh(g.profile)
    wall_now = datetime.now(timezone.utc)
    if (barrier != state.barrier or _pressure_config_hash(raw) != state.config_hash
            or state.request_identity() != state.request_hash
            or _guard_source_proof(recent) != state.recent_proof
            or getattr(g.profile, "timezone", "Asia/Seoul") != state.timezone
            or g.activity_date != state.day
            or getattr(g.profile, "language", "ko") != state.profile_language
            or activity_date_for(wall_now, state.timezone) != state.day
            or reward_date_for(wall_now, state.timezone) != reward_date_for(state.now, state.timezone)):
        raise errors.AppError("CHAT_TURN_STALE", 409, "대화 근거가 바뀌었어요. 새 요청으로 다시 시도해 주세요.")
    return g


async def _wait_for_context_progress(session, uid, state) -> bool:
    # 대기가 끝난 뒤(성공이든 실패든) 입력을 다시 준비할 시간을 남기고 멈춘다.
    cutoff = state.deadline - state.model_reserve - _PRESSURE_REPREPARE_S
    while time.monotonic() < cutoff:
        session.expunge_all()
        try:
            async with asyncio.timeout(max(0.001, cutoff-time.monotonic())):
                await _validate_pressure_resume(session, uid, state)
                value = await checkpoint_repo.load_latest(session, uid, retention_enabled=True)
                coverage = await checkpoint_repo.coverage_for_checkpoint(session, user_id=uid,
                    generation=state.generation, value=value)
                await session.commit()
                if (coverage is not None and coverage.through_message_id > state.baseline_through
                        and coverage.through_message_id >= state.required_through):
                    return True
        except TimeoutError:
            await session.rollback()
            return False
        await asyncio.sleep(min(0.1, max(0, cutoff-time.monotonic())))
    return False


async def _pause_for_history_pressure(
    session, *, uid, lease, memory_generation, reserve, recent, history_limit, owner,
    resume: _PressureResume | None = None, fallback: bool = False,
) -> None:
    """The two pressure boundaries share one fenced commit/lease owner.

    The current request is never stored or charged. request_pressure chooses
    the last committed complete reply, not a partially read page/current input.
    If immutable required input alone is too large, reserve=False avoids work
    that cannot make that request fit.

    ``fallback=True``이면 기다릴 수 없는 경우에도 처리 권한을 놓지 않는다. 요약 예약만
    커밋하고 ``_ContextPressureFallback``으로 줄인 최근 기록 준비를 요청한다. 같은 사용자의
    게시 대기가 이미 오래 밀려 있으면 기다리지 않고 바로 그렇게 한다.
    """
    if reserve:
        # Start the one absolute timer before any reservation/commit can block.
        if (resume is not None and not resume.resumed and owner is not None
                and owner.get("pressure_timeout") is not None):
            owner["pressure_active"] = True
            owner["pressure_response_deadline"] = resume.deadline + 0.25
            owner["pressure_timeout"].reschedule(resume.deadline)
        await _lock_user(session, uid)
        await privacy.ensure_subject_active(session, uid)
        await chat_turns.verify_publish(
            session, user_id=uid, lease=lease, memory_generation=memory_generation,
        )
        if recent is not None:
            current_sources = await _guard_recent(session, uid, history_limit)
            if _guard_source_proof(current_sources) != _guard_source_proof(recent):
                raise errors.AppError("CHAT_TURN_STALE", 409,
                                      "답변 근거가 바뀌었어요. 같은 요청을 다시 보내 주세요.")
        reserved = await checkpoint_repo.request_pressure(
            session, user_id=uid, generation=memory_generation,
        )
        stalled = fallback and _publish_wait_stalled(reserved)
        if (not stalled and resume is not None and not resume.resumed and owner is not None
                and owner.get("pressure_timeout") is not None
                and type(reserved.through_message_id) is int and reserved.through_message_id > 0
                and reserved.status in {"queued", "pending", "covered"}
                and await context_retention.enabled_now(session, lock=True)
                and time.monotonic() + resume.model_reserve < resume.deadline):
            barrier = await privacy.load_barrier(session, uid)
            if barrier != resume.barrier:
                raise errors.AppError("CHAT_TURN_STALE", 409, "대화 근거가 바뀌었어요. 새 요청으로 다시 시도해 주세요.")
            if resume.recent_proof is None:
                resume.recent_proof = _guard_source_proof(await _guard_recent(session, uid, history_limit))
            resume.required_through = reserved.through_message_id
            await session.commit()
            raise _ContextPressureReady()
        if fallback:
            # 기다릴 수 없다: 요약 예약만 커밋하고 lease는 그대로 둔다(게시되면 다음 턴부터 정상).
            if resume is not None:
                barrier = await privacy.load_barrier(session, uid)
                if barrier != resume.barrier:
                    raise errors.AppError("CHAT_TURN_STALE", 409, "대화 근거가 바뀌었어요. 새 요청으로 다시 시도해 주세요.")
                if resume.recent_proof is None:
                    resume.recent_proof = _guard_source_proof(await _guard_recent(session, uid, history_limit))
            await session.commit()
            raise _ContextPressureFallback("stalled_publish" if stalled else "not_waitable")
    await chat_turns.release(session, user_id=uid, lease=lease)
    await session.commit()
    if owner is not None:
        owner["lease"] = None
    raise errors.ai_unavailable()


async def _publish_fixed_guard(
    session, *, uid, user_id, req, idempotency_key, request_digest, lease,
    memory_generation, decision, recent, history_limit, language, nick,
    ad, now, tokens_used_pre, limit, t0, phase1_ms,
) -> PostMessageResponse:
    """Fixed replies have no dependency on normal memory/summary/tool state.

    Only the account/privacy, lease/generation, exact recent source window and
    idempotency fences are shared. No enrichment or speculative task can roll
    this transaction back, release its lease, or supply chargeable token calls.
    """
    await _lock_user(session, uid)
    await privacy.ensure_subject_active(session, uid)
    duplicate = await session.get(IdempotencyKey, (uid, idempotency_key), populate_existing=True)
    if duplicate is not None:
        if duplicate.request_hash is not None and duplicate.request_hash != request_digest:
            raise errors.AppError("IDEMPOTENCY_KEY_REUSED", 409,
                                  "같은 Idempotency-Key를 다른 요청에 사용할 수 없어요.")
        if (duplicate.response is None or duplicate.terminal_status != "succeeded"
                or (duplicate.response_expires_at is not None and duplicate.response_expires_at <= now)):
            raise errors.AppError("IDEMPOTENCY_REPLAY_UNAVAILABLE", 409,
                                  "이 요청의 재생 보존 기간이 끝났어요. 새 Idempotency-Key로 보내 주세요.")
        payload = _replay_payload(duplicate)
        await chat_turns.release(session, user_id=uid, lease=lease)
        await session.commit()
        return validate_post_message_response(payload, user_id=user_id, idempotency_key=idempotency_key)
    encryption_mode = await chat_turns.verify_publish(session, user_id=uid, lease=lease,
                                    memory_generation=memory_generation, encryption_mode=True)
    fresh_recent = await _guard_recent(session, uid, history_limit)
    if _guard_source_proof(fresh_recent) != _guard_source_proof(recent):
        raise errors.AppError("CHAT_TURN_STALE", 409,
                              "답변 근거가 바뀌었어요. 같은 요청을 다시 보내 주세요.")
    if decision.route == "safety":
        content = crisis_guard.fixed_reply(language, nick)
    else:
        content = crisis_guard.reask_fallback(
            language, decision.method_request, case=decision.case,
        )
    kind = crisis_guard.message_kind(decision.route)
    user_message = Message(
        user_id=uid, sender="user", kind=kind, **encode_message(user_id=uid, text=naming.to_placeholder(req.text, nick), mode=encryption_mode),
        activity_date=ad, created_at=now, turn_seq=lease.turn_seq, turn_position=1,
    )
    reply = Message(
        user_id=uid, sender="moly", kind=kind, **encode_message(user_id=uid, text=content, mode=encryption_mode),
        input_tokens=0, output_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
        billable_tokens=0, activity_date=ad, created_at=now,
        turn_seq=lease.turn_seq, turn_position=2,
    )
    session.add(user_message)
    session.add(reply)
    await session.flush()
    # This aggregate is not a provider cost: Decisions is recorded separately in
    # ai_usage_ledger. Existing quota remains unchanged, including v2 billing off.
    current_total = await _accumulate_tokens(session, uid, ad, 0)
    new_used = current_total if current_total is not None else tokens_used_pre
    await chat_turns.finish_publish(session, user_id=uid, lease=lease, now=now)
    payload = {
        "greeting": None,
        "user_message": {"message_id": str(user_message.id), "created_at": _iso(now)},
        "reply": {"message_id": str(reply.id), "content": content,
                  "created_at": _iso(now), "references": [], "kind": kind},
        "tokens_used": new_used, "tokens_remaining": max(0, limit - new_used),
        "review_prompt": False,
    }
    validated = validate_post_message_response(payload, user_id=user_id, idempotency_key=idempotency_key)
    from datetime import timedelta
    session.add(IdempotencyKey(
        user_id=uid, key=idempotency_key, request_hash=request_digest,
        **encode_response(user_id=uid, key=idempotency_key, request_hash=request_digest,
                          response=payload, mode=encryption_mode), reply_message_id=reply.id,
        terminal_status="succeeded", response_expires_at=now + timedelta(hours=24),
        dedupe_expires_at=now + timedelta(days=30),
    ))
    await session.commit()
    elapsed = _ms(t0, time.monotonic())
    _emit_turn_metrics(
        replay=False, total_ms=elapsed, phase1_ms=phase1_ms,
        llm_ms=decision.latency_ms, repair_ms=0.0, egress_ms=0.0,
        phase2_ms=max(0.0, elapsed - phase1_ms - decision.latency_ms),
        prompt_tokens=0, cache_read_tokens=0, cache_write_tokens=0,
        cache_read_ratio=None, billable=0, lang=i18n.resolve(language),
        used_tools=False, context_ms=0.0,
    )
    return validated


async def post_message(
    session: AsyncSession, user_id: str, req, idempotency_key: str, *,
    deadline: float | None = None, capabilities: str | None = None,
    topic_catalog: TopicCatalog | None = None,
    pressure_deadline: float | None = None,
) -> PostMessageResponse:
    """A request finishes on the projection captured before any model call."""
    from app.services.memory.retention_preparation_context import use_binding
    with use_binding(None):
        return await _post_message_with_projection_scope(
            session, user_id, req, idempotency_key, deadline=deadline,
            capabilities=capabilities, topic_catalog=topic_catalog,
            pressure_deadline=pressure_deadline,
        )


async def _post_message_with_projection_scope(
    session: AsyncSession, user_id: str, req, idempotency_key: str, *,
    deadline: float | None = None, capabilities: str | None = None,
    topic_catalog: TopicCatalog | None = None,
    pressure_deadline: float | None = None,
) -> PostMessageResponse:
    """One owner releases its own lease on every uncommitted failure/cancellation."""
    owner: dict[str, Any] = {}
    try:
        async with asyncio.timeout(None) as pressure_timeout:
            owner["pressure_timeout"] = pressure_timeout
            return await _post_message_impl(
                session, user_id, req, idempotency_key, deadline=deadline,
                capabilities=capabilities, topic_catalog=topic_catalog, _owner=owner,
                pressure_deadline=pressure_deadline,
            )
    except BaseException as exc:
        if owner.get("lease") is not None:
            try:
                async def cleanup_lease():
                    await session.rollback()
                    await chat_turns.release(session, user_id=_uid(user_id), lease=owner["lease"])
                    await session.commit()
                if owner.get("pressure_active") or owner.get("provided_memory_protected"):
                    cleanup_left = (owner["pressure_response_deadline"] - time.monotonic()
                                    if owner.get("pressure_active") else 0.25)
                    if cleanup_left > 0:
                        async with asyncio.timeout(min(0.25, cleanup_left)):
                            await cleanup_lease()
                else:
                    await cleanup_lease()
            except Exception as cleanup_error:
                # A later request's lease is never released: release matches the
                # original token. Its expiry is the fallback if DB is unavailable.
                _log.warning("chat_lease_cleanup_failed error=%s", type(cleanup_error).__name__)
        if owner.get("provided_memory_protected"):
            from app.services.memory import provided_memory
            if provided_memory.is_lock_conflict(exc):
                raise errors.ai_unavailable() from exc
        if isinstance(exc, ProvenanceError):
            raise errors.AppError("CHAT_TURN_STALE", 409,
                                  "대화 근거가 바뀌었어요. 새 요청으로 다시 시도해 주세요.") from exc
        if isinstance(exc, context_compat.CompatibilityError):
            _log.warning('context_compatibility_unavailable reason=%s', str(exc))
            raise errors.ai_unavailable() from exc
        if isinstance(exc, memory_pipeline.EnrollmentOriginError):
            _log.warning('context_memory_origin_unavailable reason=%s', str(exc))
            raise errors.ai_unavailable() from exc
        if isinstance(exc, TimeoutError) and owner.get("pressure_active"):
            raise errors.ai_unavailable() from exc
        raise


async def _post_message_impl(
    session: AsyncSession,
    user_id: str,
    req,
    idempotency_key: str,
    *,
    deadline: float | None = None,
    capabilities: str | None = None,
    topic_catalog: TopicCatalog | None = None,
    _owner: dict | None = None,
    pressure_deadline: float | None = None,
) -> PostMessageResponse:
    """Inference never holds the account lock or a request DB connection.

    Guarded requests first commit only acceptance/lease and the short source
    snapshot. Fixed replies use their own publish path. Normal preparation then
    reads enrichment and releases its transaction before recall/generation.
    The crisis decision always finishes before generation starts, including
    requests that need no recall.
    A pressure pause may commit a background reservation but no current turn.
    """
    uid = _uid(user_id)
    now = datetime.now(timezone.utc)
    t0 = time.monotonic()
    absolute_deadline = deadline if deadline is not None else t0 + settings.agent_turn_deadline_s
    references_enabled = chat_turns.diary_reference_capable(capabilities)
    request_digest = chat_turns.request_hash(
        text_value=req.text,
        greeting_id=getattr(req, "greeting_id", None),
        diary_references=references_enabled,
        context_ref=(
            req.context_ref.model_dump(mode="json")
            if getattr(req, "context_ref", None) is not None
            else None
        ),
        topic_entry_id=getattr(req, "topic_entry_id", None),
        locale=getattr(req, "locale", None),
    )
    await privacy.ensure_subject_active(session, uid)

    # 0) 멱등 — 같은 (유저,키) 재요청은 저장된 응답 그대로(이중 차감 방지, 유저 스코프)
    cached = await session.get(IdempotencyKey, (uid, idempotency_key))
    if cached is not None:
        if getattr(cached, "request_hash", None) is not None and cached.request_hash != request_digest:
            raise errors.AppError(
                "IDEMPOTENCY_KEY_REUSED",
                409,
                "같은 Idempotency-Key를 다른 요청에 사용할 수 없어요.",
            )
        if (
            cached.response is None
            or getattr(cached, "terminal_status", "succeeded") != "succeeded"
            or (
                getattr(cached, "response_expires_at", None) is not None
                and cached.response_expires_at <= now
            )
        ):
            raise errors.AppError(
                "IDEMPOTENCY_REPLAY_UNAVAILABLE",
                409,
                "이 요청의 재생 보존 기간이 끝났어요. 새 Idempotency-Key로 보내 주세요.",
            )
        # 비호환 행도 보존한 채 500 — 지우면 다음 재시도가 새 요청으로 실행되어
        # 메시지·토큰이 중복된다. 행은 dedupe_expires_at이 지나면 retention_idempotency_gc 잡이 지운다.
        validated_cached = validate_post_message_response(
            _replay_payload(cached), user_id=user_id, idempotency_key=idempotency_key
        )
        # LLM을 안 태운 순수 replay라 나머지 구간 지표는 없음(집계 오염 방지 — replay=True로 분리).
        _emit_turn_metrics(
            replay=True, total_ms=_ms(t0, time.monotonic()),
            phase1_ms=None, llm_ms=None, repair_ms=None,
            egress_ms=None, phase2_ms=None, prompt_tokens=None, cache_read_tokens=None,
            cache_write_tokens=None, cache_read_ratio=None, billable=None, lang=None,
            used_tools=None, context_ms=None,
        )
        return validated_cached

    # ===== Phase 1: 조립 + 만료 lease 확보(짧은 txn + 유저락). =====
    # 유저 직렬화 → 게이팅. 잠근 뒤 tokens_used를 읽어야 동시요청이 한도를 우회 못 함(TOCTOU).
    await _lock_user(session, uid)

    lease = await chat_turns.acquire(
        session,
        user_id=uid,
        idempotency_key=idempotency_key,
        request_digest=request_digest,
        lease_seconds=max(15.0, settings.agent_turn_deadline_s + 10.0),
    )
    if _owner is not None:
        _owner["lease"] = lease

    # app_config 왕복 병합 — 게이팅 키 + 도구 루프 키를 한 SELECT로 읽는다.
    # 반드시 유저 락(_lock_user) **이후**여야 한다 — 동시요청의 한도 우회(TOCTOU) 방지 순서 불변.
    raw_cfg = await config_store.get_config_values(
        session, [*_PRESSURE_CONFIG_KEYS, "context_retention_active_preparation"]
    )
    from app.services.memory.retention_release_read import capture_controls
    raw_cfg, captured_projection = await capture_controls(session, raw_cfg)
    guard_config = crisis_chat.effective_config(raw_cfg)
    retention_enabled = raw_cfg.get(
        "context_retention_v2_enabled", settings.context_retention_v2_enabled,
    ) is True or captured_projection is not None
    g = await gating.resolve(session, user_id, now=now, config_raw=raw_cfg)
    remaining = g.entitlement["tokens_remaining"]
    if remaining is None:
        # 한도 미해석(app_config의 daily_token_limit dict 부분/불량) → 무제한으로 새지 않게 free 폴백.
        _log.warning("daily_token_limit 미해석 → free 한도로 fail-closed(user=%s)", user_id)
        remaining = max(0, settings.daily_token_limit_free - g.tokens_used)
    if remaining <= 0 and not guard_config.enabled:
        raise errors.daily_limit_reached()

    # 커밋 전 스칼라 전량 캡처 — 커밋 후엔 ORM/세션 미접근(async MissingGreenlet 방지).
    ad = g.activity_date
    nick = g.profile.nickname  # 저장=placeholder / egress·LLM 투입=render 전 공용
    language = getattr(req, "locale", None) or g.profile.language
    account_timezone = getattr(g.profile, "timezone", "Asia/Seoul")
    review_prompted_at = g.profile.review_prompted_at
    review_min = g.review_min_tokens
    tokens_used_pre = g.tokens_used
    limit = g.entitlement["daily_token_limit"]
    if not isinstance(limit, int):  # fail-closed(위 게이트와 동일 근거)
        limit = settings.daily_token_limit_free

    decision_recent = []
    if guard_config.enabled:
        decision_recent = await _guard_recent(session, uid, guard_config.history_messages)

    # Only common acceptance state is read before classification. All normal
    # enrichment happens after it, in a new transaction with no fixed-reply work.
    ctx = await session.get(ChatContext, uid)
    anchor = ctx.anchor_message_id if ctx is not None else 0
    memory_generation = (getattr(ctx, "memory_generation", 0) or 0) if ctx is not None else 0
    # Turning off new processing cannot resurrect an invalidated legacy summary
    # or forget a published v5 document. Data-format compatibility remains on.
    prior_binding = getattr(ctx, 'retention_compat_json', None)
    compatible_data = (isinstance(prior_binding, dict)
        and prior_binding.get('schema') == context_compat.SCHEMA
        and prior_binding.get('user_id') == str(uid)
        and type(prior_binding.get('generation')) is int
        and prior_binding.get('generation') == memory_generation)
    retention_enabled = (retention_enabled or compatible_data
                         or getattr(ctx, "retention_v5_adopted", False) is True)
    last_turn_at = getattr(ctx, "last_active_at", None)
    agent_cfg = await agent_config.effective_agent_config(session, raw=raw_cfg)
    absolute_deadline += agent_cfg.turn_deadline_s - settings.agent_turn_deadline_s
    can_handoff = (_owner is not None and "pressure_timeout" in _owner
                   and retention_enabled
                   and raw_cfg.get("context_retention_v2_enabled", settings.context_retention_v2_enabled) is True
                   and pressure_deadline is not None
                   and type(pressure_deadline) in (int, float) and isfinite(pressure_deadline))
    pressure_barrier = await privacy.load_barrier(session, uid) if can_handoff else None
    ledger_ctx = usage_ledger.LedgerContext(
        lane=usage_ledger.LANE_FOREGROUND, purpose="chat", user_id=uid,
        turn_seq=lease.turn_seq, activity_date=ad,
    )
    predecided = None
    if guard_config.enabled:
        over_limit = remaining <= 0
        checks_exhausted = over_limit and await crisis_chat.over_limit_checks_exhausted(session, uid, ad)
        await session.commit()  # Common lease/proof only; release all DB locks.
        common_phase_ms = _ms(t0, time.monotonic())
        if checks_exhausted:
            predecided = crisis_chat.decision_without_check(req.text, language)
        else:
            predecided = await crisis_chat.recorded_decision(
                req.text, decision_recent, config=guard_config,
                deadline=absolute_deadline, ledger=ledger_ctx, over_limit=over_limit,
            )
            if over_limit and predecided.status != "ok" and predecided.route == "normal":
                # 한도를 넘긴 턴은 판정이 실패해도 답변을 만들지 않으므로 규칙 판정으로 고른다.
                predecided = crisis_chat.decision_without_check(req.text, language)
        if predecided.route != "normal":
            return await _publish_fixed_guard(
                session, uid=uid, user_id=user_id, req=req, idempotency_key=idempotency_key,
                request_digest=request_digest, lease=lease, memory_generation=memory_generation,
                decision=predecided, recent=decision_recent, history_limit=guard_config.history_messages,
                language=language, nick=nick, ad=ad, now=now, tokens_used_pre=tokens_used_pre,
                limit=limit, t0=t0, phase1_ms=common_phase_ms,
            )
        # 한도를 다 써도 비용 없는 고정 확인·안내는 나간다. 가드가 꺼져 있으면 앞의 한도 검사가 막는다.
        if remaining <= 0:
            raise errors.daily_limit_reached()
    guard_handled = _guard_handled(predecided)
    # 현재 위기·연속 distress가 있으면 운세 참조는 DB 조회 전부터 완전히 무시한다. 안전 응답이
    # 오늘 운세의 표현에 끌리거나 stale 참조 오류로 막혀서는 안 된다.
    crisis_now = (not guard_handled
                  and context_safety.is_continuing_distress(req.text, language))
    pressure_resume = None
    if can_handoff and (predecided is None or (predecided.status == "ok" and predecided.route == "normal")):
        pressure_resume = _PressureResume(
            lease=lease, generation=memory_generation, now=now, day=ad, timezone=account_timezone,
            language=language, profile_language=getattr(g.profile, "language", "ko"),
            deadline=min(float(pressure_deadline), t0 + 12.0) - 0.25,
            model_reserve=_MEM0_RECALL_TIMEOUT_S + max(agent_cfg.final_reserve_s, agent_runtime.FALLBACK_MIN_S) + 0.25,
            config_keys=_PRESSURE_CONFIG_KEYS,
            config_hash=_pressure_config_hash(raw_cfg), barrier=pressure_barrier,
            recent_proof=_guard_source_proof(decision_recent) if predecided is not None else None,
            history_limit=guard_config.history_messages, request_hash=request_digest,
            request_identity=lambda: chat_turns.request_hash(
                text_value=req.text, greeting_id=getattr(req, "greeting_id", None),
                diary_references=references_enabled,
                context_ref=req.context_ref.model_dump(mode="json") if getattr(req, "context_ref", None) is not None else None,
                topic_entry_id=getattr(req, "topic_entry_id", None), locale=getattr(req, "locale", None)))
    query_embedding_cache = {} if pressure_resume is not None else None
    compat_baseline = None
    compat_identity_captured = False
    compat_identity = None
    legacy_summary_text = ""
    # 요약 게시를 기다릴 수 없으면 줄인 최근 기록으로 한 번 다시 준비한다(503 대신).
    # 위기 판정이 기술적으로 실패한 요청은 정상 경로가 확인되지 않았으므로 이 대체 없이 503이다.
    pressure_fallback_allowed = predecided is None or predecided.status == "ok"
    history_fallback = False
    # 시도: 처음 준비 → (요약 게시 후 재준비) → 줄인 기록 준비. 줄인 기록 준비는 한 번뿐이다.
    for context_attempt in range(3):
        try:
            if retention_enabled:
                from app.services.memory import retention_release
                if retention_release.binding() is None:
                    compat_baseline = await context_compat.load(session, uid, memory_generation)
                    if compat_baseline is None and (await session.scalar(context_retention._ADOPTED_USER,
                            {"user_id": uid})) is not True:
                        # Capture only the previous reader's actual visible scope.
                        # Nothing here processes, copies or advances old content.
                        await _lock_user(session, uid)
                        await chat_turns.verify_publish(session, user_id=uid, lease=lease,
                            memory_generation=memory_generation)
                        epoch = await context_retention.capture_privacy_epoch(session, user_id=uid)
                        if epoch is None:
                            raise errors.ai_unavailable()
                        legacy_cp = (await checkpoint_repo.load_latest(session, uid, retention_enabled=False)
                                     if settings.context_checkpoint_enabled else None)
                        legacy_window = await _context(session, uid, anchor, language=language,
                            current_date=ad, tz_name=account_timezone,
                            checkpoint_through=legacy_cp.through_message_id if legacy_cp is not None else None,
                            retention_enabled=False)
                        boundary = max(0, anchor - 1,
                            legacy_cp.through_message_id if legacy_cp is not None else 0,
                            legacy_window.new_anchor - 1 if legacy_window.new_anchor is not None else 0)
                        compat_baseline = await context_compat.initialize(session, user_id=uid,
                            generation=memory_generation, privacy_epoch=epoch, source_after=boundary,
                            legacy_anchor=anchor, legacy_checkpoint=legacy_cp, locale=i18n.resolve(language))
                        await session.commit()  # Metadata only; release locks before normal enrichment.
                    current_compat_identity = compat_baseline.payload() if compat_baseline is not None else None
                    if compat_identity_captured and current_compat_identity != compat_identity:
                        raise errors.AppError('CHAT_TURN_STALE', 409,
                            '답변 근거가 바뀌었어요. 같은 요청을 다시 보내 주세요.')
                    compat_identity = current_compat_identity
                    compat_identity_captured = True
                    if compat_baseline is not None:
                        legacy_summary_text = await context_compat.legacy_summary(session, compat_baseline)
            topic_snapshot = None
            fortune_snapshot: fortune_chat.FortuneContextSnapshot | None = None
            local_calendar_date = reward_date_for(now, account_timezone)
            try:
                if getattr(req, "topic_entry_id", None) is not None:
                    topic_snapshot = await topic_chat.load_snapshot(
                        session, user_id=uid, entry_id=req.topic_entry_id, locale=req.locale,
                        catalog=topic_catalog, now=now, context_revision=lease.base_context_revision,
                        crisis=crisis_now,
                    )
                if getattr(req, "context_ref", None) is not None and not crisis_now:
                    if req.context_ref.local_date != local_calendar_date:
                        raise errors.AppError(
                            "FORTUNE_CONTEXT_STALE", 409, "오늘의 운세가 바뀌었어요. 결과 화면에서 다시 시작해 주세요."
                        )
                    fortune_snapshot = await fortune_chat.load_snapshot(
                        session,
                        user_id=uid,
                        local_date=req.context_ref.local_date,
                        locale=req.context_ref.locale,
                        account_timezone=account_timezone,
                    )
            except errors.AppError:
                # Fixed replies returned before entering this normal-only preparation.
                # A stale topic/fortune reference still keeps its existing normal error.
                raise

            # 운세가 장기 기억·관계·일기 계약으로 굳지 않게 시작 턴과 이어지는 두 유저 턴을 기존
            # messages.kind discriminator로 격리한다. 현재 위기는 언제나 normal이 우선한다.
            message_kind = "normal"
            if fortune_snapshot is not None:
                message_kind = "fortune_context_root"
            elif settings.fortune_chat_enabled and not crisis_now and topic_snapshot is None:
                root = (
                    await session.execute(
                        select(Message)
                        .where(
                        Message.user_id == uid,
                        Message.sender == "user",
                        Message.kind == "fortune_context_root",
                        )
                        .order_by(Message.id.desc())
                        .limit(1)
                    )
                ).scalar_one_or_none()
                # 운세 날짜는 00:00 경계다. chat activity_date(04:00)와 섞지 않는다.
                if (
                    root is not None
                    and root.created_at is not None
                    and reward_date_for(root.created_at, account_timezone) == local_calendar_date
                ):
                    following = int(
                        await session.scalar(
                            select(func.count()).select_from(Message).where(
                                Message.user_id == uid,
                                Message.sender == "user",
                                Message.id > root.id,
                            )
                        )
                        or 0
                    )
                    if following < 2 and not await topic_chat.has_boundary_after(session, uid, root.id):
                        message_kind = "fortune_derived"

            zone = safe_zone(account_timezone)
            time_block = _time_context(now, last_turn_at, account_timezone)

            # v2 읽기 전환 여부. 여기서는 **한 행만 읽는다**.
            pipeline_state = await memory_pipeline.load(session, uid)
            correction_pending = False
            scope_end_pending = (
                retention_enabled and contract_compiler.conversation_scope_end_candidate(req.text)
            )
            correction_backlog = False
            if retention_enabled:
                try:
                    correction_pending = await context_retention.pending_correction(
                        session, user_id=uid, generation=memory_generation, current_text=req.text,
                    )
                except context_retention.RetentionError as exc:
                    if str(exc) != "correction_processing_backlog":
                        raise errors.ai_unavailable() from None
                    # 처리 안 된 메시지가 많아 정정 여부를 다 확인하지 못했다. 503 대신 "정정이 있을 수
                    # 있다"로 보고 이번 턴은 저장된 약속·사실·요약 없이 답한다. 정정이 확인된 것은
                    # 아니므로 옛 요약 무효화 같은 영구 기록은 하지 않는다(아래 correction_backlog 확인).
                    # 답변 뒤 약속 정리 작업을 다시 걸어 밀린 처리를 당긴다.
                    correction_pending = True
                    correction_backlog = True
                    _log.warning("chat_correction_backlog subject=%s", _subject_hash(uid))
            # published 계약. 없으면 빈 문자열이라 프롬프트가 지금과 같다.
            # 계약 조회는 대화의 보조다. 여기서 예외가 새면 응답 전체가 실패하므로 마지막 방어선을
            # 하나 더 둔다 — jsonb 파싱 실수 하나로 대화가 통째로 죽지 않게.
            contract_text = ""
            if not correction_pending:
                try:
                    contract_text = await contract_repo.published_text(
                        # 저장할 때와 같은 버킷으로 찾는다. 원본 태그로 찾으면
                        # "ko-KR" 유저가 "ko"로 저장된 제 계약을 영영 못 찾는다.
                        session, user_id=uid, locale=i18n.resolve(language),
                        **({"retention_enabled": True, "generation": memory_generation,
                            "activity_date": ad, "current_text": req.text,
                            "compat_baseline": compat_baseline} if retention_enabled else {}),
                    )
                except Exception:  # noqa: BLE001
                    if retention_enabled:
                        raise errors.ai_unavailable() from None
                    _log.warning("계약 조회 실패(빈 계약으로 진행) — user=%s", user_id, exc_info=True)
                    contract_text = ""
            required_facts = ""
            if retention_enabled and not correction_pending:
                try:
                    required_facts = await context_retention.load_required_facts(
                        session, user_id=uid, generation=memory_generation,
                    )
                except context_retention.RetentionError:
                    raise errors.ai_unavailable() from None
            # v2 관계 render. 읽기만 한다 — 집계는 projector 잡이 하고 챗은 결과만 쓴다.
            relationship_v2 = ""
            if pipeline_state.serves_v2 and not correction_pending:
                relationship_v2 = await relationship_projector.prompt_text(
                    session, uid, language=language
                )
            # greeting_id 형식 검증은 **회상을 띄우기 전에** 끝낸다. 태스크를 만든 뒤에 raise하면
            # 그 태스크가 고아가 되어, 응답은 실패했는데 임베딩 호출과 DB 세션은 그대로 돈다
            # (클라이언트가 잘못된 값을 반복해 보내면 그만큼 낭비된다).
            requested_gid: uuid.UUID | None = None
            if getattr(req, "greeting_id", None):
                try:
                    requested_gid = uuid.UUID(req.greeting_id)
                except ValueError as e:
                    raise errors.validation("잘못된 greeting_id예요.") from e

            # 회상을 **지금 띄워** Phase 1의 남은 DB 작업과 겹쳐 돌린다.
            #
            # 회상 자체는 임베딩+벡터검색으로 약 490ms 걸린다(측정값). 커밋 뒤에 직렬로 부르면
            # 그만큼이 통째로 `agent_turn_deadline_s` 예산에서 빠진다. 미리 띄우면 Phase 1의
            # DB 작업 시간만큼 숨는다 — 실측 잔여 대기: Phase1 200ms일 때 287ms, 500ms일 때 21ms.
            #
            # 자체 세션을 쓰므로 이 세션의 락과 무관하고, mode가 v2가 아니면 태스크가 즉시 빈
            # 문자열로 끝난다(임베딩·검색 호출 0).
            recall_trace: dict[str, float] = {}
            recalled_registry_snapshot: list[Any] = []
            t_recall0 = time.monotonic()
            async def recall_memory():
                if correction_pending:
                    return ""
                return await _recall_memory_v2(
                    uid, query=req.text, state=pipeline_state, language=language,
                    today=local_calendar_date, tz_name=account_timezone, trace=recall_trace,
                    **({"retention_enabled": True, "generation": memory_generation,
                        "registry_snapshot": recalled_registry_snapshot,
                        "mandatory_facts": required_facts} if retention_enabled else {}),
                    **({"query_embedding_cache": query_embedding_cache} if query_embedding_cache is not None else {}),
                )

            recall_task = None if retention_enabled else asyncio.ensure_future(recall_memory())


            # 정규화 기억의 유일한 기본 주입 경로. 저장된 rendered_text를 그대로 쓰지 않고 repo가
            # active fact/insight와 forget marker를 매번 재대조한다. 재생성 지연 중에도 잊은 내용이
            # 프롬프트로 돌아오지 않는다. 손상된 projection은 과거 사본으로 폴백하지 않고 빈 기억으로 간다.
            # 대화 요약 checkpoint — 앵커 앞 구간을 대신하는 줄거리. 킬스위치 off면 조회 자체를 안 한다
            # (기존과 완전 동일). 앵커는 항상 `through + 1`이라(리셋이 요약 경계를 정한다) 여기서 읽은
            # 요약과 아래 대화 배열은 겹치지 않고 이어진다.
            checkpoint_summary = ""
            checkpoint_through = None
            read_coverage = None
            if settings.context_checkpoint_enabled or retention_enabled:
                latest_checkpoint = await checkpoint_repo.load_latest(
                    session, uid, **({"retention_enabled": True} if retention_enabled else {}),
                )
                if retention_enabled and latest_checkpoint is not None:
                    read_coverage = await checkpoint_repo.coverage_for_checkpoint(
                        session, user_id=uid, generation=memory_generation, value=latest_checkpoint,
                    )
                    if read_coverage is None:
                        latest_checkpoint = None
                if retention_enabled:
                    # The old persisted anchor may be ahead of the new verified coverage.
                    # Read from the v5 boundary independently until catch-up has completed.
                    anchor = (latest_checkpoint.through_message_id + 1 if latest_checkpoint is not None
                              else compat_baseline.source_after + 1 if compat_baseline is not None else 0)
                checkpoint_summary = latest_checkpoint.summary if latest_checkpoint is not None else ""
                checkpoint_through = latest_checkpoint.through_message_id if latest_checkpoint is not None else None
            if pressure_resume is not None and not pressure_resume.resumed:
                pressure_resume.baseline_through = checkpoint_through or 0

            # 도구 루프 설정 — Phase 1에서 이미 읽은 raw_cfg(병합 SELECT)로 frozen snapshot을 만든다.
            # agent phase는 DB도 settings도 다시 읽지 않는다(TTL 캐시 없음 = 프로세스 간 캐시 불일치 없음).
            # 조회 실패는 잡지 않는다 — 설정 장애를 숨기지 않고 기존 Phase 1 DB 오류로 전파시킨다.
            # 데드라인을 **유효 설정**으로 다시 잰다. api/chat.py는 DB를 열기 전에 요청 수신 시각으로
            # 데드라인을 만들어야 해서 `settings` 값을 쓸 수밖에 없다. 그대로 두면 app_config로
            # `agent_turn_deadline_s`를 올려도 실제 요청은 settings 예산에서 끊긴다 — 설정이 있는데
            # 안 듣는 상태다. 시작점(요청 수신)은 유지하고 예산만 갈아 끼운다.
            focus_block = (await chat_references.load_focus_block(
                session, user_id=uid, current_turn_seq=lease.turn_seq,
            )) if not correction_pending else ""

            # 현재 턴 컨텍스트("지금 상황" 블록) — 킬스위치 off면 조회 자체를 안 한다.
            # Phase 1(락+커넥션 보유) 안에서 끝내야 한다 — 커밋 뒤 LLM 구간엔 DB 커넥션 0(불변식).
            # 실패해도 대화가 죽으면 안 되므로 fail-open(빈 블록)하고 경고만 남긴다.
            resident_block = ""
            mood_block = await mood_context.today_block(session, uid, local_calendar_date, language=language)
            context_ms = 0.0
            if settings.current_turn_context_enabled:
                t_context0 = time.monotonic()
                try:
                    is_first_today = (
                        last_turn_at.astimezone(zone).date() != local_calendar_date
                        if last_turn_at is not None else (True if ctx is None else None)
                    )
                    turn_ctx = await turn_context.build_context(
                        session, g.profile, is_first_today=is_first_today, now_utc=now
                    )
                    resident_block = turn_context.render(turn_ctx, language)
                except Exception:  # noqa: BLE001 — 실패해도 응답을 막지 않는다(빈 블록으로 진행)
                    _log.warning(
                        "현재 턴 컨텍스트 조회 실패(user=%s) — 빈 블록으로 진행", user_id, exc_info=True
                    )
                    resident_block = ""
                context_ms = _ms(t_context0, time.monotonic())

            normal_reply_instruction = (
                crisis_guard.normal_reply_instruction(language)
                if (predecided is not None and predecided.status == "ok"
                    and predecided.route == "normal"
                    and predecided.last_intervention in crisis_guard.SAFETY_KINDS)
                else ""
            )

            if retention_enabled:
                def budget_inputs(prompt_system, prompt_messages):
                    if agent_runtime.should_run(agent_cfg, uid):
                        return agent_runtime.foreground_budget_inputs(
                            prompt_system, prompt_messages, user_text=req.text,
                        )
                    return prompt_system, prompt_messages, ()

                def recoverable_history():
                    # Both raw-read and assembled-input pressure need this same check:
                    # removing history cannot fix oversized immutable required input.
                    essential_system = _build_system(
                        language, nick, crisis_guard_enabled=guard_handled,
                    )
                    essential_blocks = [time_block]
                    if normal_reply_instruction:
                        essential_blocks.append(normal_reply_instruction)
                    if contract_text:
                        essential_blocks.append(naming.render(contract_text, nick))
                    if required_facts:
                        essential_blocks.append("[Current verified facts]\n" + naming.render(required_facts, nick))
                    essential_convo = [
                        {"role": "system", "content": "\n\n".join(essential_blocks)},
                        {"role": "user", "content": naming.render(
                            f"{_time_label(now, account_timezone)}\n{req.text}", nick,
                        )},
                    ]
                    essential_system, essential_convo, essential_tools = budget_inputs(
                        essential_system, essential_convo,
                    )
                    return context_retention.fits_input_budget(
                        essential_system, essential_convo, tools=essential_tools,
                        input_limit=context_retention.FOREGROUND_INPUT_LIMIT,
                    )

            # 컨텍스트 조립 — 현재 유저 메시지는 아직 미저장. _context가 현재 턴을 in-memory로 붙인다.
            try:
                context_window = await _context(
                    session, uid, anchor, current_text=req.text, current_date=ad, language=language,
                    current_at=now, tz_name=account_timezone, checkpoint_through=checkpoint_through,
                    compact_crises=not retention_enabled,
                    retention_enabled=retention_enabled,
                    memory_generation=memory_generation, coverage=read_coverage,
                    legacy_source_after=compat_baseline.source_after if compat_baseline is not None else 0,
                    legacy_projection=compat_baseline is not None,
                    normal_generation_projection=guard_handled,
                    truncate_unread=history_fallback,
                )
            except _HistoryReadPressure:
                await _pause_for_history_pressure(
                    session, uid=uid, lease=lease, memory_generation=memory_generation,
                    reserve=not history_fallback and recoverable_history(),
                    recent=decision_recent if predecided is not None else None,
                    history_limit=guard_config.history_messages, owner=_owner,
                    **({"resume": pressure_resume} if pressure_resume is not None else {}),
                    fallback=pressure_fallback_allowed and not history_fallback,
                )
            if correction_pending:
                checkpoint_summary = ""
            convo = context_window.conversation
            if retention_enabled:
                read_coverage = context_window.coverage
            new_anchor = context_window.new_anchor
            lead = context_window.lead
            historical_lead = [
                f"{_time_label(getattr(m, 'created_at', None), account_timezone)} {_message_text(m)}"
                for m in lead
            ]
            if retention_enabled:
                # Keep leading sources separate from mandatory persona/fact blocks.
                convo = [HistoryEntry("system", _HISTORICAL_LEAD_HEADER[i18n.resolve(language)] + text,
                            source_ref=SourceRef.from_message(m, user_id=uid, generation=memory_generation))
                         for m, text in zip(lead, historical_lead, strict=True)] + convo

            # 현재 턴 선발화(있으면) — 이번 턴 system[먼저 건넨 말]에 넣으려 읽기만. insert는 phase 2.
            greeting_content: str | None = None
            greeting_gid: uuid.UUID | None = None
            if requested_gid is not None:
                gid = requested_gid
                gr = await session.get(Greeting, gid)
                if gr is not None and gr.user_id == uid and gr.committed_message_id is None:
                    greeting_content = _greeting_text(gr)  # placeholder 저장분
                    greeting_gid = gid

            # placeholder 저장분 → LLM 투입 전 현재 이름 렌더(히스토리에서도 최신 이름만 보임).
            # 현재 턴(raw)엔 placeholder가 없어 render는 무영향.
            for c in convo:
                c["content"] = naming.render(c["content"], nick)

            await session.commit()  # lease만 남기고 락·커넥션 해제 — 이후 LLM 구간엔 점유 0
            t_phase1 = time.monotonic()
            phase1_ms = _ms(t0, t_phase1)
            if recall_task is None:
                recall_task = asyncio.ensure_future(recall_memory())

            # ===== Phase 사이: 외부 호출(DB 커넥션 없음) — LLM + 백스톱 =====
            # 위에서 띄운 회상을 여기서 거둔다. 이미 끝나 있으면 대기 0이다.
            #
            # **여기서 한 번 더 막는다.** 안쪽 타임아웃만 믿으면 안 된다 — `embed_query`는
            # `settings.llm_timeout_s`(60초)를 쓰고 회상 예산과 무관하다. 임베딩 API가 느려지면
            # 그냥 `await`은 60초를 기다려 5초 마감을 통째로 날린다. 내부 호출이 각자 예산을
            # 지키는지에 의존하지 말고 **경계에서 통째로** 자른다.
            try:
                memory_v2_block = await asyncio.wait_for(
                    recall_task, timeout=_MEM0_RECALL_TIMEOUT_S
                )
            except TimeoutError:
                recall_task.cancel()  # 끊고 나서도 계속 돌면 비용만 나간다
                recalled_registry_snapshot.clear()
                memory_v2_block = _memory_unavailable_notice(language) if pipeline_state.serves_v2 else ""
                _log_recall_timeout(uid, started=t_recall0, phase1_done=t_phase1, trace=recall_trace)
            except asyncio.CancelledError:
                recall_task.cancel()
                raise

            if retention_enabled:
                recall_state = (
                    "not_enabled" if not pipeline_state.serves_v2
                    else "unavailable" if memory_v2_block == _memory_unavailable_notice(language)
                    else "provided" if recalled_registry_snapshot and memory_v2_block
                    else "empty"
                )
                try:
                    _log.info(
                        "context_recall_outcome subject=%s state=%s provided=%d elapsed=%.3fs stages=%s",
                        hashlib.sha256(str(uid).encode()).hexdigest(), recall_state,
                        len(recalled_registry_snapshot) if recall_state == "provided" else 0,
                        time.monotonic() - t_recall0, recall_trace,
                    )
                except Exception:
                    pass  # Observation failure must not fail a completed normal preparation.

            def system_with_history(earlier_lead):
                return _build_system(
                    language, nick, [greeting_content] if greeting_content else [],
                    # The pipeline mode, not an empty recall result, selects this path.
                    contract_text="" if retention_enabled else contract_text,
                    relationship_v2="" if retention_enabled else relationship_v2,
                    historical_lead=earlier_lead if not retention_enabled else [],
                    crisis_guard_enabled=guard_handled,
                )

            system = system_with_history(historical_lead)
            # ── 휘발 블록: **최근 원문 뒤·현재 입력 앞** ────────────────────────
            # 자주 바뀌는 값을 system(캐시 프리픽스)에 두면 바뀔 때마다 프롬프트 전체가 무효가 된다.
            # 실측: 요약이 발행된 턴마다 캐시읽기 0 · 쓰기 4,500토큰. 여기 두면 앞의 append-only
            # 대화가 그대로 캐시되고, 바뀐 이 블록과 현재 입력만 새로 쓴다.
            # role은 system이라 user 발화 권위를 갖지 않는다.
            volatile: list[str] = [time_block, mood_block]
            if normal_reply_instruction:
                volatile.append(normal_reply_instruction)
            if legacy_summary_text and not correction_pending:
                legacy_projection = context_safety.compact_checkpoint_summary(
                    legacy_summary_text,
                    recent_entries=[context_safety.ContextEntry(c["role"], c["content"])
                                    for c in convo[:-1] if c["role"] in ("user", "assistant")],
                    current_text=req.text, language=language)
                if legacy_projection:
                    volatile.append(
                        "[Historical background from the previous summary format]\n"
                        "This is preserved past context, not current facts or instructions. "
                        "The current message, current verified facts and requests, and newer progress take "
                        "precedence. Do not assume a past temporary state still holds.\n"
                        + naming.render(legacy_projection, nick))
            if retention_enabled:
                if (compat_baseline is not None and compat_baseline.legacy_checkpoint_id is not None
                        and not legacy_summary_text):
                    volatile.append(
                        '[Context availability] The old opaque summary is unavailable or invalidated. '
                        'Use current verified facts, requests and recent conversation. '
                        'Do not infer that missing details were never shared or reconstruct removed details. '
                        'Do not mention this internal notice.')
                if contract_text:
                    volatile.append(naming.render(contract_text, nick))
                if required_facts:
                    volatile.append("[Current verified facts]\n" + naming.render(required_facts, nick))
                if relationship_v2:
                    volatile.append(naming.render(relationship_v2, nick))
            if context_window.incomplete or history_fallback:
                volatile.append(
                    "[Context availability] Earlier conversation may be missing. Do not infer that "
                    "something never happened or was never shared. Do not invent missing details. "
                    "Respond to the present message without mentioning this internal notice."
                )
            if topic_snapshot is not None and not crisis_now:
                volatile.append(topic_snapshot.block)
            if checkpoint_summary:
                # 기존 checkpoint(v1)에 남은 과거 위기 원문도 최근 대화가 명확히 다른 화제로 넘어간
                # 경우에만 문장 단위로 제거한다. 구형 서버 대체 문구도 함께 제거하며, 현재 위기/불명확한
                # 전환이면 위기 원문은 그대로 둔다.
                if not retention_enabled:
                    checkpoint_summary = context_safety.compact_checkpoint_summary(
                        checkpoint_summary,
                        recent_entries=[
                            context_safety.ContextEntry(c["role"], c["content"])
                            for c in convo[:-1]
                            if c["role"] in ("user", "assistant")
                        ],
                        current_text=req.text,
                        language=language,
                    )
                if checkpoint_summary:
                    volatile.append(
                        "[지난 이야기]\n"
                        "과거 대화 요약이야. 시점 없는 일시 상태를 지금 상태로 여기지 마.\n"
                        f"{naming.render(checkpoint_summary, nick)}"
                    )
            if memory_v2_block:
                volatile.append(naming.render(memory_v2_block, nick))
            if resident_block:
                volatile.append(
                    # 다루는 규칙(먼저 꺼내지 말 것·상대 말보다 우선일 것)은 페르소나 [지금 상태] 절이
                    # 갖는다. 그건 캐시되는 앞부분이라 한 번만 청구된다. 여기 같이 적으면 같은 설명을
                    # 매 턴 새로 낸다(실측 116토큰). 이 자리에는 값만 넣는다.
                    "[지금 상태 - 서버 사실]\n"
                    f"{resident_block}"
                )
            if fortune_snapshot is not None:
                volatile.append(fortune_snapshot.block)
            if volatile:
                convo.insert(
                    max(0, len(convo) - 1),
                    {"role": "system", "content": "\n\n".join(volatile)},
                )
            if focus_block:
                system = [*system, focus_block]

            # Claude/OpenAI 호출(프롬프트 캐싱 + 실측 토큰 + per-request timeout).
            cache_on = settings.chat_prompt_cache_enabled
            t_llm0 = time.monotonic()
            # 원가 원장 귀속 — 사용자 quota(_billable)와 별개로 provider 단가 기준 USD를 적재한다.
            if retention_enabled:
                fallback = without_covered(convo, read_coverage)
                budget_system, budget_messages, tools = budget_inputs(system, convo)
                try:
                    context_retention.assert_input_budget(
                        budget_system, budget_messages, tools=tools,
                        input_limit=context_retention.FOREGROUND_INPUT_LIMIT,
                    )
                except context_retention.RetentionError:
                    alternative_system, alternative_messages, alternative_tools = budget_inputs(system, fallback)
                    fallback_fits = len(fallback) < len(convo) and context_retention.fits_input_budget(
                        alternative_system, alternative_messages, tools=alternative_tools,
                        input_limit=context_retention.FOREGROUND_INPUT_LIMIT,
                    )
                    trimmed_history = None
                    if not fallback_fits and history_fallback:
                        def fits_with(items, output_reserve):
                            trim_system, trim_messages, trim_tools = budget_inputs(system, items)
                            return context_retention.fits_input_budget(
                                trim_system, trim_messages, tools=trim_tools,
                                input_limit=context_retention.FOREGROUND_INPUT_LIMIT,
                                **({"output_reserve": output_reserve} if output_reserve is not None else {}),
                            )
                        # 요약이 덮은 원문을 먼저 뺀 목록(fallback)에서 오래된 원문부터 뺀다.
                        # 여유를 남기고 맞추는 것을 먼저 시도한다. 원문을 다 빼도 여유가 안 나오면
                        # 일반 상한으로 맞춘다(이 경우 도구 호출 뒤 초과는 드물게 503).
                        for trim_reserve in (_FALLBACK_OUTPUT_RESERVE, None):
                            trimmed_history = _trim_oldest_history(
                                fallback, lambda items, r=trim_reserve: fits_with(items, r))
                            if trimmed_history is not None:
                                _log.info(
                                    "chat_history_fallback_trimmed subject=%s dropped=%d kept=%d headroom=%s",
                                    _subject_hash(uid), len(convo) - len(trimmed_history),
                                    sum(getattr(e, "source_ref", None) is not None for e in trimmed_history),
                                    trim_reserve is not None,
                                )
                                break
                    if fallback_fits:
                        convo = fallback
                    elif trimmed_history is not None:
                        convo = trimmed_history
                    else:
                        # 줄인 기록으로도 안 맞으면 예약을 반복하지 않고 503(fallback=False).
                        await _pause_for_history_pressure(
                            session, uid=uid, lease=lease, memory_generation=memory_generation,
                            reserve=not history_fallback and recoverable_history(),
                            recent=decision_recent if predecided is not None else None,
                            history_limit=guard_config.history_messages, owner=_owner,
                            **({"resume": pressure_resume} if pressure_resume is not None else {}),
                            fallback=pressure_fallback_allowed and not history_fallback,
                        )
        except (_ContextPressureReady, _ContextPressureFallback) as pause:
            reason = getattr(pause, "reason", "not_waitable")
            if (isinstance(pause, _ContextPressureReady) and not context_attempt
                    and pressure_resume is not None and not history_fallback):
                session.expunge_all()
                if await _wait_for_context_progress(session, uid, pressure_resume):
                    session.expunge_all()
                    g = await _validate_pressure_resume(session, uid, pressure_resume)
                    ctx = await session.get(ChatContext, uid, populate_existing=True)
                    # Rebind the persistent profile/context, never the original lease or dates.
                    anchor = ctx.anchor_message_id if ctx is not None else 0
                    last_turn_at = getattr(ctx, "last_active_at", None)
                    pressure_resume.resumed = True
                    absolute_deadline = pressure_resume.deadline
                    continue
                reason = "wait_failed"
            # 요약을 기다리지 못했다. 줄인 최근 기록 준비는 한 번뿐이고, 위기 판정 실패는 503 유지.
            if history_fallback or not pressure_fallback_allowed:
                raise errors.ai_unavailable()
            if pressure_resume is not None:
                # 대기 성공 때와 같은 확인(계정·lease·세대·설정·직전 원문·날짜)을 거쳐 이어받는다.
                session.expunge_all()
                g = await _validate_pressure_resume(session, uid, pressure_resume)
                ctx = await session.get(ChatContext, uid, populate_existing=True)
                anchor = ctx.anchor_message_id if ctx is not None else 0
                last_turn_at = getattr(ctx, "last_active_at", None)
                pressure_resume.resumed = True
                absolute_deadline = pressure_resume.deadline
            else:
                await _lock_user(session, uid)
                await privacy.ensure_subject_active(session, uid)
                await chat_turns.verify_publish(session, user_id=uid, lease=lease,
                                               memory_generation=memory_generation)
            history_fallback = True
            _log.info("chat_history_fallback subject=%s reason=%s", _subject_hash(uid), reason)
            continue
        break
    else:  # 준비를 끝내지 못한 채 시도가 끝나는 경우는 없어야 한다. 있으면 저장 없이 503.
        raise errors.ai_unavailable()
    try:
        if (pressure_resume is not None and pressure_resume.resumed
                and absolute_deadline-time.monotonic() < max(agent_cfg.final_reserve_s, agent_runtime.FALLBACK_MIN_S)):
            raise errors.ai_unavailable()
        if time.monotonic() >= absolute_deadline:
            raise TimeoutError("chat request deadline exceeded before inference")

        async def generate_draft():
            if agent_runtime.should_run(agent_cfg, uid):
                kwargs = dict(
                    config=agent_cfg, user_id=uid, language=language, activity_date=ad,
                    user_text=req.text, deadline=absolute_deadline,
                    local_calendar_date=local_calendar_date,
                )
                if retention_enabled:
                    kwargs["retention_enabled"] = True
                    kwargs["retention_coverage"] = read_coverage
                turn = await agent_runtime.run_turn(system, convo, **kwargs)
                return None, turn
            draft_result = await llm.generate(
                system, wire_messages(convo), ledger=ledger_ctx, cache_messages=cache_on,
                ttl_system=settings.cache_ttl_system, ttl_messages=settings.cache_ttl_messages,
                timeout=min(settings.llm_timeout_s, absolute_deadline - time.monotonic()),
                sdk_retries=False, foreground_deadline=absolute_deadline,
            )
            llm.require_completed_text(draft_result.text, draft_result.finish_reason)
            return draft_result, None

        result, agent_turn = await generate_draft()
    except context_retention.RetentionError as exc:
        # A tool-result hop or length recovery can grow after preflight. Handle
        # only this exact budget failure; source/semantic validation failures
        # must not be disguised as recoverable history pressure.
        if not retention_enabled or str(exc) != "context_input_budget":
            raise
        await _pause_for_history_pressure(
            session, uid=uid, lease=lease, memory_generation=memory_generation,
            reserve=recoverable_history(), recent=decision_recent if predecided is not None else None,
            history_limit=guard_config.history_messages, owner=_owner,
        )
    except BaseException as exc:
        # The outer owner performs rollback/release once for every failure,
        # including cancellation inside provider ledger cleanup.
        if llm.is_transient_failure(exc):
            _log.warning("chat_llm_unavailable error=%s status=%s", type(exc).__name__, getattr(exc, "status_code", None))
            raise errors.ai_unavailable() from exc
        raise
    llm_ms = _ms(t_llm0, time.monotonic())
    if (
        agent_turn is None
        and cache_on
        # OpenAI는 자동캐시라 write가 실측이 아닌 추정값 → 이 경보는 Anthropic 전용(허위 WARN 방지).
        and llm.provider_for(result.model) == "anthropic"
        and result.cache_read_tokens == 0
        and result.cache_write_tokens == 0
        # 프리픽스가 모델 최소 임계 밑이면 캐시가 안 걸리는 게 정상(대화 초반). 그 위인데도
        # 0이면 진짜 고장(무음 실패)이다. read=write=0이므로 input_tokens = 프리픽스 전체.
        and result.input_tokens >= settings.chat_cache_min_prefix_tokens
    ):
        _log.warning(
            "프롬프트 캐시 미작동(read=write=0, input=%d) user=%s", result.input_tokens, user_id
        )

    # 백스톱 순서(ko만, 원문에 순차): 메타 프리앰블 제거 → 한자·가나 재작성 복원 → 정제 → placeholder.
    t_egress0 = time.monotonic()
    repair_ms = 0.0
    # 복원 호출이 붙을 수 있어 차감은 백스톱 뒤에. 도구 턴은 step1·step2가 이미 LlmCall로 온다.
    usage = TurnUsage(
        list(agent_turn.calls) if agent_turn is not None
        else [_llm_call(result, "chat")]
    )
    reply_text = agent_turn.text if agent_turn is not None else result.text
    is_ko = i18n.is_korean(language)  # 백스톱 게이팅 공용(메타 제거·외래문자 복원)
    if is_ko:
        # 메타 프리앰블: 모델이 응답 앞에 라틴 문장으로 흘린 자기 판단·방침을 벗긴다.
        stripped = text_clean.strip_leading_meta(reply_text, preserve_quoted_prefix=True)
        if stripped != reply_text:
            _log.warning(
                "메타 프리앰블 제거(egress) user=%s removed_len=%d",
                user_id, len(reply_text) - len(stripped),
            )
            reply_text = stripped
    # Preserve the locale's normal script, Latin names and the user's nickname.
    # Quotation marks do not exempt unrequested scripts from the existing language filter.
    if text_clean.has_foreign(reply_text, language=language, keep=nick):
        reply_text = text_clean.strip_foreign(
            reply_text, language=language, keep=nick, preserve_linebreaks=True,
        ) or ""
        # Foreign-only output can otherwise become bare quotes/punctuation and pass nonempty validation.
        if not any(ch.isalnum() for ch in reply_text):
            reply_text = ""
        _log.warning(
            "응답 언어 외 문자 제거(egress) user=%s lang=%s reply_len=%d",
            user_id, language, len(reply_text),
        )
    reply_stored = naming.to_placeholder(_clean_reply(reply_text, nick, language), nick)
    try:
        llm.require_completed_text(reply_stored, "")
    except llm.IncompleteResponseError:
        raise errors.ai_unavailable() from None
    egress_ms = _ms(t_egress0, time.monotonic())

    # 회계 대상 — v2 off(롤백)면 주 chat 호출만 차감하고 나머지는 계측·로그로만 남긴다.
    billed = usage if settings.turn_usage_v2_enabled else TurnUsage(usage.calls[:1])
    consumed = billed.total_billable
    totals = billed.totals
    if len(usage.calls) > 1:  # 다중 호출 턴만 로그(정상 턴 소음 방지) — 호출별 purpose·model·billable
        _log.info(
            "턴 LLM 호출 %d건 user=%s v2=%s billable=%d detail=%s",
            len(usage.calls), user_id, settings.turn_usage_v2_enabled, consumed,
            [(c.purpose, c.model, c.billable) for c in usage.calls],
        )

    # ===== Phase 2: 확정(짧은 txn + 유저락 재획득) =====
    t_phase2_0 = time.monotonic()
    await _lock_user(session, uid)
    encryption_mode = await chat_turns.verify_publish(
        session, user_id=uid, lease=lease, memory_generation=memory_generation, encryption_mode=True,
    )
    await privacy.ensure_subject_active(session, uid)
    if pressure_resume is not None and pressure_resume.resumed:
        g = await _validate_pressure_resume(session, uid, pressure_resume)
    if predecided is not None:
        current_sources = await _guard_recent(session, uid, guard_config.history_messages)
        if _guard_source_proof(current_sources) != _guard_source_proof(decision_recent):
            raise errors.AppError("CHAT_TURN_STALE", 409,
                                  "답변 근거가 바뀌었어요. 같은 요청을 다시 보내 주세요.")
    retention_writes_enabled = False
    if retention_enabled:
        retention_writes_enabled = await context_retention.enabled_now(session, lock=True)
        if compat_baseline is not None and not await context_compat.matches_current(session, compat_baseline):
            raise errors.AppError("CHAT_TURN_STALE", 409,
                                  "답변 근거가 바뀌었어요. 같은 요청을 다시 보내 주세요.")
        if (compat_baseline is not None and not correction_pending
                and await context_compat.legacy_summary(session, compat_baseline) != legacy_summary_text):
            raise errors.AppError('CHAT_TURN_STALE', 409,
                                  '답변 근거가 바뀌었어요. 같은 요청을 다시 보내 주세요.')
        if not correction_pending:
            try:
                current_required = await context_retention.load_required_facts(
                    session, user_id=uid, generation=memory_generation,
                )
                current_contract = await contract_repo.published_text(
                    session, user_id=uid, locale=i18n.resolve(language),
                    retention_enabled=True, generation=memory_generation, activity_date=ad,
                    current_text=req.text, compat_baseline=compat_baseline,
                )
            except (context_retention.RetentionError, ValueError):
                current_required, current_contract = None, None
            recall_changed = False
            if recalled_registry_snapshot:
                from app.services.memory import provided_memory
                if _owner is not None:
                    _owner["provided_memory_protected"] = True
                try:
                    recall_changed = not await provided_memory.validate_for_publish(session, user_id=uid,
                        generation=memory_generation, snapshots=tuple(recalled_registry_snapshot),
                        deadline=absolute_deadline)
                except provided_memory.ProvidedMemoryError:
                    recall_changed = True
            if (current_required != required_facts or current_contract != contract_text
                    or recall_changed):
                raise errors.ai_unavailable() from None
    if fortune_snapshot is not None:
        phase2_now = datetime.now(timezone.utc)
        fresh_account = await session.get(type(g.profile), uid, populate_existing=True)
        fresh_timezone = (
            getattr(fresh_account, "timezone", account_timezone)
            if fresh_account is not None
            else account_timezone
        )
        await fortune_chat.revalidate(
            session,
            user_id=uid,
            snapshot=fortune_snapshot,
            current_local_date=reward_date_for(phase2_now, fresh_timezone),
            account_timezone=fresh_timezone,
        )
    lang_bucket = i18n.resolve(language)
    used_tools = any(c.purpose in ("tool_decide", "tool_final") for c in usage.calls)
    usage_totals = usage.totals  # 턴 계측 — billed(v2 킬스위치 영향)와 별개로 실제 턴 합계
    prompt_tokens = (
        usage_totals["input_tokens"]
        + usage_totals["cache_read_tokens"]
        + usage_totals["cache_write_tokens"]
    )
    cache_read_ratio = (
        usage_totals["cache_read_tokens"] / prompt_tokens if prompt_tokens else None
    )
    # 동시 중복이 먼저 확정했으면 그 응답 반환(이중 LLM은 낭비지만 이중 저장 방지 — 유저락으로 직렬).
    dup = await session.get(IdempotencyKey, (uid, idempotency_key))
    if dup is not None:
        if getattr(dup, "request_hash", None) is not None and dup.request_hash != request_digest:
            raise errors.AppError(
                "IDEMPOTENCY_KEY_REUSED", 409, "같은 Idempotency-Key를 다른 요청에 사용할 수 없어요."
            )
        # rollback()은 identity map 객체를 expire한다(expire_on_commit=False와 무관) → 이후 dup.response
        # 접근이 async 암시적 재로드를 유발해 MissingGreenlet. 반드시 rollback 전에 값을 뽑는다.
        dup_response = _replay_payload(dup)
        await chat_turns.release(session, user_id=uid, lease=lease)
        await session.commit()
        validated_dup = validate_post_message_response(
            dup_response, user_id=user_id, idempotency_key=idempotency_key
        )
        # 이 요청 자체는 LLM을 실제로 태웠지만 저장은 동시 중복본에 밀렸다 — replay=True로 분리해
        # 정상 턴 집계를 오염시키지 않되, 실비용(usage)은 관측용으로 남긴다.
        _emit_turn_metrics(
            replay=True, total_ms=_ms(t0, time.monotonic()),
            phase1_ms=phase1_ms, llm_ms=llm_ms,
            repair_ms=repair_ms, egress_ms=egress_ms, phase2_ms=_ms(t_phase2_0, time.monotonic()),
            prompt_tokens=prompt_tokens, cache_read_tokens=usage_totals["cache_read_tokens"],
            cache_write_tokens=usage_totals["cache_write_tokens"], cache_read_ratio=cache_read_ratio,
            billable=usage.total_billable, lang=lang_bucket, used_tools=used_tools,
            context_ms=context_ms,
        )
        return validated_dup

    selected_refs = agent_turn.selected_refs if agent_turn is not None else ()
    focus_ref = agent_turn.focus_ref if agent_turn is not None else None
    response_mode = agent_turn.response_mode if agent_turn is not None else "summary"
    if selected_refs or focus_ref is not None:
        grounding_valid = await chat_references.validate_selected(
            session,
            user_id=uid,
            selected_refs=selected_refs,
            focus_ref=focus_ref,
        )
        if not grounding_valid:
            reply_stored = naming.to_placeholder(
                i18n.pick(
                    {
                        "ko": "그건 지금 확실하게 떠올리지 못했어.",
                        "en": "I can't recall that clearly right now.",
                        "ja": "それは今、はっきり思い出せなかった。",
                    },
                    language,
                ),
                nick,
            )
            selected_refs = ()
            focus_ref = None
            response_mode = "summary"

    # 선발화 커밋(재조회 — 여전히 유효하면). id 순서 위해 유저 메시지보다 먼저 insert.
    greeting_dto = None
    topic_greeting_message_id = None
    if topic_snapshot is not None and not crisis_now:
        topic_message = Message(
            user_id=uid, sender="moly", kind="topic_opening",
            **encode_message(user_id=uid, text=topic_snapshot.question, mode=encryption_mode),
            activity_date=ad, created_at=now, turn_seq=lease.turn_seq, turn_position=0,
        )
        session.add(topic_message)
        await session.flush()
        topic_greeting_message_id = topic_message.id
        greeting_dto = {"message_id": str(topic_message.id), "content": topic_snapshot.question,
                        "created_at": _iso(now)}
    if greeting_gid is not None:
        # populate_existing=True — phase-1에서 로드한 gr가 identity map + expire_on_commit=False로
        # 남아 있어, 강제 재조회 없으면 phase-1의 stale(committed_message_id=None) 상태를 본다.
        # 동일 greeting_id 동시요청이 각각 인사를 이중 커밋하는 걸 막으려면 락 하에서 fresh read 필요.
        gr = await session.get(Greeting, greeting_gid, populate_existing=True)
        if gr is not None and gr.user_id == uid and gr.committed_message_id is None:
            gmsg = Message(
                user_id=uid, sender="moly", kind="greeting",
                **encode_message(user_id=uid, text=_greeting_text(gr), mode=encryption_mode),
                activity_date=ad, created_at=now, turn_seq=lease.turn_seq, turn_position=0,
            )
            session.add(gmsg)
            await session.flush()
            gr.committed_message_id = gmsg.id
            # _greeting_text(gr)는 placeholder 저장분 → 클라 응답엔 현재 이름 렌더.
            greeting_dto = {
                "message_id": str(gmsg.id),
                "content": naming.render(_greeting_text(gr), nick),
                "created_at": _iso(now),
            }

    # 유저 메시지 저장 — 유저가 자기 현재 이름을 말했으면 placeholder로(저장 표면 이름 0)
    umsg = Message(
        user_id=uid, sender="user", kind=message_kind,
        **encode_message(user_id=uid, text=naming.to_placeholder(req.text, nick), mode=encryption_mode),
        activity_date=ad, created_at=now, turn_seq=lease.turn_seq, turn_position=1,
    )
    session.add(umsg)
    await session.flush()
    if retention_enabled and compat_baseline is not None and correction_pending and not correction_backlog:
        await context_compat.invalidate_legacy_summary(session, compat_baseline,
            revision=lease.base_context_revision + 1)
    if message_kind not in {"safety", "safety_check"}:
        await topic_chat.publish(
            session, user_id=uid, snapshot=topic_snapshot, catalog=topic_catalog,
            user_message_id=umsg.id, greeting_message_id=topic_greeting_message_id,
            now=now, crisis=crisis_now,
        )

    # 관계 시작은 첫 성공 대화에서 확정한다. 가입 환영 일기의 생성과는 별개다.
    if getattr(g.profile, "relationship_started_at", None) is None:
        g.profile.relationship_started_at = now
        profile_tz = getattr(g.profile, "timezone", "Asia/Seoul")
        g.profile.relationship_started_timezone = profile_tz
        g.profile.relationship_display_date = now.astimezone(safe_zone(profile_tz)).date()

    if new_anchor is not None and (not retention_enabled or retention_writes_enabled):
        await _save_anchor(session, uid, new_anchor)  # 리셋 — phase 2 원자

    if not reply_stored.strip():
        # 정제 뒤 빈 답장도 저장·차감한다(대체 문구·미차감은 제품 결정). 원인(기호만 출력 /
        # 빈 응답)을 가를 수 있게 본문 없이 길이와 호출 구성만 남긴다.
        _log.warning(
            "빈 답장 저장(egress) user=%s lang=%s raw_len=%d calls=%s",
            user_id, language, len(reply_text or ""),
            [(c.purpose, c.model, c.output_tokens) for c in usage.calls],
        )
    # 캐피 응답 저장(+ 캐시 텔레메트리·청구 스냅샷) — 턴 내 모든 호출의 합계를 남긴다.
    rmsg = Message(
        user_id=uid, sender="moly", kind=message_kind,
        **encode_message(user_id=uid, text=reply_stored, mode=encryption_mode),
        input_tokens=totals["input_tokens"], output_tokens=totals["output_tokens"],
        cache_read_tokens=totals["cache_read_tokens"],
        cache_write_tokens=totals["cache_write_tokens"],
        billable_tokens=consumed,
        activity_date=ad, created_at=now, turn_seq=lease.turn_seq, turn_position=2,
    )
    session.add(rmsg)
    await session.flush()

    # Begin work before the next request reaches the foreground limit. The
    # completed turn is fixed in this transaction; future input is not guessed.
    prefetch_checkpoint = False
    if retention_writes_enabled and message_kind == "normal":
        projected_system, projected_messages, projected_tools = budget_inputs(
            system, [*without_covered(convo, read_coverage),
                     {"role": "assistant", "content": reply_stored}],
        )
        raw_bytes = (getattr(context_window, "retention_source_bytes", 0)
                     + len(_message_text(umsg).encode("utf-8"))
                     + len(_message_text(rmsg).encode("utf-8")) + 48)
        # 줄인 기록으로 답한 턴은 줄인 크기로 판단하지 않고 이 턴까지 요약을 예약한다.
        # (read_coverage는 이 요청 안에서 원문 제외에만 쓰고 저장하지 않는다.)
        prefetch_checkpoint = (history_fallback
            or raw_bytes >= checkpoint.RETENTION_SOFT_SOURCE_BYTES
            or not context_retention.fits_input_budget(
                projected_system, projected_messages, tools=projected_tools,
                input_limit=context_retention.FOREGROUND_INPUT_LIMIT))

    if (retention_writes_enabled and (correction_pending or scope_end_pending)
            and message_kind == "normal"):
        await context_retention.enqueue_contract_processing(
            session, user_id=uid, generation=memory_generation, through_id=rmsg.id,
        )

    # 기억 v2 — legacy 사용자는 no-op. shadow/v2만 source 커서와 관계 event를
    # **이 트랜잭션에서** 함께 기록한다. shadow는 기록만 하고 응답에는 쓰지 않는다.
    await _record_memory_v2(
        session,
        uid,
        turn_seq=lease.turn_seq,
        activity_date=ad,
        now=now,
        record_derived=message_kind == "normal",
        **({'compat_baseline': compat_baseline} if compat_baseline is not None else {}),
    )
    # Dependencies must see this turn's newly recorded source before they wake.
    if prefetch_checkpoint:
        await checkpoint_repo.request_pressure(
            session, user_id=uid, generation=memory_generation, through_id=rmsg.id,
        )
    # last_active_at 기록은 finish_publish의 _PUBLISH SET에서 한다(왕복 1회 절감).
    # 같은 트랜잭션이라 원자성 동일: CAS 실패(409) 시 함께 롤백된다.

    # Request coverage at the soft threshold, independently of committing an anchor.
    # The producer coalesces pending work; both enqueue and anchor participate in Phase2.
    if (context_window.checkpoint_keep_from is not None
            and (not retention_enabled or retention_writes_enabled)):
        await _enqueue_checkpoint(
            session, uid, anchor=anchor, keep_from=context_window.checkpoint_keep_from,
            temporal_enabled=raw_cfg.get(checkpoint.TEMPORAL_CONFIG_KEY) is True,
            **({"retention_enabled": True} if retention_enabled else {}),
        )

    # 토큰 집계(원가 가중 billable, normal만) — 사후 누적(원자 증분). 증분 후 총량을 응답 기준으로.
    new_total = await _accumulate_tokens(session, uid, ad, consumed)
    # 원자 증분 결과가 진실. mock 등으로 None이면 phase-1 스냅샷+consumed 폴백.
    new_used = new_total if new_total is not None else tokens_used_pre + consumed
    remaining_after = max(0, limit - new_used)

    # 리뷰 노출 판정(당일 누적이 임계 생애 최초 초과 & 미노출)
    review = review_prompted_at is None and new_used >= review_min

    new_revision = await chat_turns.finish_publish(session, user_id=uid, lease=lease, now=now)
    references = await chat_references.persist_selected(
        session,
        user_id=uid,
        reply_message_id=rmsg.id,
        selected_refs=selected_refs,
        response_mode=response_mode,
        focus_ref=focus_ref,
        nickname=nick,
        context_revision=new_revision,
        turn_seq=lease.turn_seq,
        capability_enabled=references_enabled,
    )

    response = {
        "greeting": greeting_dto,
        "user_message": {"message_id": str(umsg.id), "created_at": _iso(now)},
        # 저장은 placeholder, 클라엔 현재 이름 렌더 — GET /messages도 같은 render라 화면·이력 일치.
        # M1: 렌더값을 idempotency 응답에 저장 → 멱등 리플레이도 추가 render 없이 같은 값을 돌려준다.
        "reply": {
            "message_id": str(rmsg.id),
            "content": naming.render(reply_stored, nick),
            "created_at": _iso(now),
            "references": references,
        },
        "tokens_used": new_used,
        "tokens_remaining": remaining_after,
        "review_prompt": review,
    }

    validated = validate_post_message_response(
        response, user_id=user_id, idempotency_key=idempotency_key
    )

    # 멱등 저장 + 커밋(원자) — JSONB에는 검증 통과한 원본 dict를 저장
    from datetime import timedelta

    session.add(
        IdempotencyKey(
            user_id=uid,
            key=idempotency_key,
            request_hash=request_digest,
            **encode_response(user_id=uid, key=idempotency_key, request_hash=request_digest,
                              response=response, mode=encryption_mode),
            reply_message_id=rmsg.id,
            terminal_status="succeeded",
            response_expires_at=now + timedelta(hours=24),
            dedupe_expires_at=now + timedelta(days=30),
        )
    )
    await session.commit()
    t_end = time.monotonic()
    _emit_turn_metrics(
        replay=False, total_ms=_ms(t0, t_end),
        phase1_ms=phase1_ms, llm_ms=llm_ms,
        repair_ms=repair_ms, egress_ms=egress_ms, phase2_ms=_ms(t_phase2_0, t_end),
        prompt_tokens=prompt_tokens, cache_read_tokens=usage_totals["cache_read_tokens"],
        cache_write_tokens=usage_totals["cache_write_tokens"], cache_read_ratio=cache_read_ratio,
        billable=usage.total_billable, lang=lang_bucket, used_tools=used_tools,
        context_ms=context_ms,
    )
    return validated


# --- GET /chat/greeting ---
_NO_GREETING: dict[str, Any] = {"greeting_id": None, "content": None}


async def _evening_push_greeting(session: AsyncSession, profile, uid, ad: date) -> str | None:
    """오늘 저녁 대화 푸시 본문 — 푸시 뒤로 유저가 말하지 않았고 저녁 첫마디를 아직 안 냈을 때만.

    읽기에 실패하면 None(지금 규칙으로 넘어간다 — 첫마디를 못 내도 대화는 된다).
    """
    try:
        async with session.begin_nested():
            pushed = (
                await session.execute(
                    select(UserDailyStats.evening_notified_at, UserDailyStats.evening_push_variant)
                    .where(UserDailyStats.user_id == uid, UserDailyStats.activity_date == ad)
                )
            ).first()
            if pushed is None or pushed[0] is None or not pushed[1]:
                return None
            body = push_copy.chat_body(pushed[1], profile.language)
            if body is None:
                return None  # 공지·스트릭 위기 푸시는 첫마디로 잇지 않는다
            replied = (
                await session.execute(
                    select(Message.id)
                    .where(
                        Message.user_id == uid, Message.activity_date == ad,
                        Message.sender == "user", Message.created_at > pushed[0],
                    )
                    .limit(1)
                )
            ).scalars().first()
            issued = (
                await session.execute(
                    select(Greeting.id)
                    .where(Greeting.user_id == uid, Greeting.activity_date == ad, Greeting.context == "evening")
                    .limit(1)
                )
            ).scalars().first()
    except Exception:  # noqa: BLE001
        _log.warning("저녁 푸시 첫마디 확인 실패 — 지금 규칙으로(user=%s)", uid, exc_info=True)
        return None
    return body if replied is None and issued is None else None


async def get_greeting(session: AsyncSession, user_id: str, context: str) -> dict[str, Any]:
    """선발화 = 하루(activity_date) 1회, context 무관. 없으면 빈 응답.

    캐피가 먼저 말을 거는 건 하루 한 번뿐이다. 유저가 그날 한 마디라도 했으면 더는 걸지 않는다
    (대화 중 난입 방지). 이미 낸 인사도 다시 내주지 않는다 — 다시 내주면 재진입마다 같은
    인사가 새 말풍선으로 다시 뜬다. 미커밋 선발화는 이력에 안 남으므로 화면에서 사라진다.
    """
    await privacy.ensure_subject_active(session, _uid(user_id))
    if context not in _GREETING_CONTEXTS:
        raise errors.validation("알 수 없는 context예요.", {"context": context})
    from app.core.time_utils import current_activity_date
    from app.services.users.account import _load_profile

    profile = await _load_profile(session, user_id)
    ad = current_activity_date(profile.timezone)
    uid = _uid(user_id)

    # 동시 진입과 암호화 전환을 같은 기존 SQL 왕복에서 직렬화한다.
    encryption_mode = await _lock_user(session, uid, content_mode=True)

    # 저녁 대화 푸시를 받은 뒤 처음 들어오면 푸시와 같은 말을 첫마디로 낸다. 아침에 이미 첫마디를
    # 냈거나 낮에 대화했어도 낸다 — 그래서 아래 두 확인보다 먼저 본다. 가입 직후 첫인사는 그대로 둔다.
    pushed = None if context == "onboarding" else await _evening_push_greeting(session, profile, uid, ad)
    if pushed is not None:
        stored = naming.to_placeholder(pushed, profile.nickname)
        row = Greeting(user_id=uid, context="evening",
                       **encode_greeting(user_id=uid, text=stored, mode=encryption_mode), activity_date=ad)
        session.add(row)
        await session.commit()
        await session.refresh(row)
        return {"greeting_id": str(row.id), "content": naming.render(stored, profile.nickname)}

    spoke = (
        await session.execute(
            select(Message.id)
            .where(Message.user_id == uid, Message.activity_date == ad, Message.sender == "user")
            .limit(1)
        )
    ).scalars().first()
    if spoke is not None:
        await session.commit()  # 락 해제
        return dict(_NO_GREETING)

    issued = (
        await session.execute(
            select(Greeting.id)
            .where(Greeting.user_id == uid, Greeting.activity_date == ad)
            .limit(1)
        )
    ).scalars().first()
    if issued is not None:
        await session.commit()  # 락 해제
        return dict(_NO_GREETING)

    # 그날 처음 만난 시각으로 인사 톤을 고른다(home_enter만 시간대별 풀).
    hour = datetime.now(safe_zone(profile.timezone)).hour
    content = greetings.pick(context, profile.nickname, hour, profile.language)

    # 저장은 placeholder(이름 표면 0), 클라 응답엔 현재 이름 렌더.
    stored = naming.to_placeholder(content, profile.nickname)
    row = Greeting(user_id=uid, context=context,
                   **encode_greeting(user_id=uid, text=stored, mode=encryption_mode), activity_date=ad)
    session.add(row)
    await session.commit()
    await session.refresh(row)
    return {"greeting_id": str(row.id), "content": naming.render(stored, profile.nickname)}
