"""대화 API — 상태·이력·전송·선발화. 전 엔드포인트 Bearer 인증."""
from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Any

import time

from fastapi import APIRouter, Depends, Header, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.db import get_session
from app.core.rate_limit import per_user
from app.core.security import get_current_user
from app.models.idempotency_key import RESERVED_KEY_PREFIXES
from app.schemas.chat import (
    ChatStateResponse,
    GreetingResponse,
    MessagesResponse,
    PostMessageRequest,
    PostMessageResponse,
)
from app.schemas.topics import PrepareTopicRequest, TopicEntryResponse
from app.services.conversation import chat as chat_service
from app.services.conversation import topic_entries

router = APIRouter(prefix="/chat", tags=["chat"])

# 한 턴씩만 진행되고 토큰 한도가 있어도, 한도 밖 요청마다 DB 왕복과 위기 판정이 붙으므로 횟수를 묶는다.
_message_rate = per_user(lambda: chat_service.settings.rate_limit_chat_messages_per_minute, 60.0)


@router.post("/topic-entries", response_model=TopicEntryResponse, operation_id="prepareTopicEntry")
async def prepare_topic_entry(
    req: PrepareTopicRequest,
    request: Request,
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    x_app_timezone: str | None = Header(default=None),
):
    if not idempotency_key or not idempotency_key.strip():
        raise errors.validation("Idempotency-Key 헤더가 필요해요.")
    try:
        result = await topic_entries.prepare(
            session, user_id, req, idempotency_key,
            banner_catalog=getattr(request.app.state, "banner_catalog", None),
            topic_catalog=getattr(request.app.state, "topic_catalog", None),
            now=datetime.now(timezone.utc), timezone_name=x_app_timezone,
        )
        await session.commit()
        return result
    except Exception:
        await session.rollback()
        raise


@router.get("/state", response_model=ChatStateResponse)
async def get_state(
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await chat_service.get_state(session, user_id)


@router.get("/messages", response_model=MessagesResponse)
async def get_messages(
    limit: int = Query(30, ge=1, le=100),
    cursor: str | None = Query(None),
    direction: str = Query("older", pattern="^(older|newer)$"),
    anchor_date: date | None = Query(None),
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    capabilities: str | None = Header(default=None, alias="X-Moly-Capabilities"),
) -> dict[str, Any]:
    return await chat_service.get_messages(
        session, user_id, limit=limit, cursor=cursor, direction=direction, anchor_date=anchor_date,
        capabilities=capabilities,
    )


@router.post("/messages", response_model=PostMessageResponse, dependencies=[Depends(_message_rate)])
async def post_message(
    req: PostMessageRequest,
    request: Request,
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key", max_length=128),
    capabilities: str | None = Header(default=None, alias="X-Moly-Capabilities"),
) -> PostMessageResponse:
    if not idempotency_key or not idempotency_key.strip():
        raise errors.validation("Idempotency-Key 헤더가 필요해요.")
    # raw key 저장소를 다른 endpoint와 공유하므로 예약 prefix 위장을 차단한다.
    if idempotency_key.startswith(RESERVED_KEY_PREFIXES):
        raise errors.validation("사용할 수 없는 Idempotency-Key 형식이에요.")
    started = getattr(request.state, "started_monotonic", time.monotonic())
    deadline = started + chat_service.settings.agent_turn_deadline_s
    return await chat_service.post_message(
        session,
        user_id,
        req,
        idempotency_key,
        deadline=deadline,
        pressure_deadline=started + 12.0,
        capabilities=capabilities,
        topic_catalog=getattr(request.app.state, "topic_catalog", None),
    )


@router.get("/greeting", response_model=GreetingResponse)
async def get_greeting(
    context: str = Query(...),
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    return await chat_service.get_greeting(session, user_id, context)
