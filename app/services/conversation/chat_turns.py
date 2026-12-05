"""채팅 추론 lease와 Phase-B publish CAS.

한 사용자에게 동시에 하나의 외부 추론만 허용한다. lease는 DB 트랜잭션보다 길게 살지만 만료가
있어 프로세스가 죽어도 영구 봉쇄되지 않는다. 최종 저장은 lease token과 context revision을 다시
대조한 뒤에만 허용한다.
"""
from __future__ import annotations

import hashlib
import json
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.services.conversation.chat_content_encryption import parse_mode


@dataclass(frozen=True)
class Lease:
    token: uuid.UUID
    turn_seq: int
    base_context_revision: int


def diary_reference_capable(capabilities: str | None) -> bool:
    """응답 형태를 바꾸는 capability만 exact token으로 해석한다."""
    return "diary-reference-v1" in {
        token.strip() for token in (capabilities or "").split(",") if token.strip()
    }


def request_hash(
    *,
    text_value: str,
    greeting_id: str | None,
    diary_references: bool = False,
    context_ref: dict | None = None,
    topic_entry_id: str | None = None,
    locale: str | None = None,
) -> str:
    payload = {
            "text": text_value,
            "greeting_id": greeting_id,
            "diary_references": diary_references,
            "context_ref": context_ref,
        }
    # Keep legacy digests byte-identical when neither additive field is present.
    if topic_entry_id is not None:
        payload["topic_entry_id"] = str(topic_entry_id)
    if locale is not None:
        payload["locale"] = locale
    wire = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(wire.encode("utf-8")).hexdigest()


# 공개본: 실제 SQL은 생략했다.
_ENSURE_CONTEXT = text("[공개본에서는 SQL 본문을 생략함: 대화 컨텍스트 행이 없으면 생성(ON CONFLICT DO NOTHING)]")

# 공개본: 실제 SQL은 생략했다.
_ACQUIRE = text("[공개본에서는 SQL 본문을 생략함: 다음 턴 번호로 진행 중 턴 임대 획득(조건부 INSERT)]")

# 공개본: 실제 SQL은 생략했다.
_VERIFY = text("[공개본에서는 SQL 본문을 생략함: 임대 토큰·만료·컨텍스트 리비전이 맞는지 확인]")

# 공개본: 실제 SQL은 생략했다.
_VERIFY_ENCRYPTED = text("[공개본에서는 SQL 본문을 생략함: 임대 확인과 암호화 상태 공유 잠금(FOR SHARE)을 한 번에 읽기]")

# 공개본: 실제 SQL은 생략했다.
_PUBLISH = text("[공개본에서는 SQL 본문을 생략함: 기준 리비전이 일치할 때만 컨텍스트 리비전 증가(낙관적 잠금)]")

# 공개본: 실제 SQL은 생략했다.
_RELEASE = text(
    "[공개본에서는 SQL 본문을 생략함: 임대 토큰이 일치하는 진행 중 턴 해제]"
)


async def acquire(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    idempotency_key: str,
    request_digest: str,
    lease_seconds: float,
) -> Lease:
    await session.execute(_ENSURE_CONTEXT, {"user_id": user_id})
    token = uuid.uuid4()
    lease_until = datetime.now(timezone.utc) + timedelta(seconds=max(10.0, lease_seconds))
    row = (
        await session.execute(
            _ACQUIRE,
            {
                "user_id": user_id,
                "key": idempotency_key,
                "request_hash": request_digest,
                "token": token,
                "lease_until": lease_until,
            },
        )
    ).first()
    if row is None:
        raise errors.AppError(
            "CHAT_TURN_IN_PROGRESS",
            409,
            "앞선 답변을 마무리하고 있어요. 잠시 후 같은 키로 다시 시도해 주세요.",
            {"retry_after_seconds": 2},
        )
    return Lease(token=row[0], turn_seq=int(row[1]), base_context_revision=int(row[2]))


async def verify_publish(
    session: AsyncSession, *, user_id: uuid.UUID, lease: Lease,
    memory_generation: int | None = None,
    encryption_mode: bool = False,
):
    # Hold the context row through publish: a generation change cannot race an anchor
    # update made from checkpoint coverage read before inference.
    row = (
        await session.execute(_VERIFY_ENCRYPTED if encryption_mode else _VERIFY, {
            "user_id": user_id, "token": lease.token, "memory_generation": memory_generation,
        })
    ).first()
    if row is None:
        raise errors.AppError(
            "CHAT_TURN_STALE", 409, "답변 순서가 바뀌었어요. 같은 요청을 다시 보내 주세요."
        )

    if encryption_mode:
        mode = parse_mode(row[2])
        if mode.started:
            from app.core.content_crypto import initialize_content_crypto
            initialize_content_crypto(required_key_ids=mode.required_key_ids)
        return mode
    return None


async def finish_publish(
    session: AsyncSession, *, user_id: uuid.UUID, lease: Lease, now: datetime
) -> int:
    # last_active_at은 반드시 턴의 :now — now()로 바꾸면 저녁 푸시의 활동일 판정이 어긋난다.
    revision = (
        await session.execute(
            _PUBLISH,
            {
                "user_id": user_id,
                "turn_seq": lease.turn_seq,
                "base_revision": lease.base_context_revision,
                "now": now,
            },
        )
    ).scalar()
    if revision is None:
        raise errors.AppError(
            "CHAT_TURN_STALE", 409, "답변 순서가 바뀌었어요. 같은 요청을 다시 보내 주세요."
        )
    await session.execute(_RELEASE, {"user_id": user_id, "token": lease.token})
    return int(revision)


async def release(session: AsyncSession, *, user_id: uuid.UUID, lease: Lease) -> None:
    await session.execute(_RELEASE, {"user_id": user_id, "token": lease.token})
