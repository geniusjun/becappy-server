"""Suppression-safe diary recall projection and provenance writes."""
from __future__ import annotations

from app.services.conversation import message_content

import hashlib
import logging
import uuid
from collections.abc import Sequence

from sqlalchemy import bindparam, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.advisory_lock import advisory_xact_lock
from app.services.journal import diary_shared_embeddings as shared
from app.services.queue import jobs
from app.services.memory import memory_embeddings

_log = logging.getLogger("moly-backend")

INDEX_VERSION = "diary-recall-v1"
JOB_DIARY_RECALL_EMBED = "diary_recall_embed"

# 공개본: 실제 SQL은 생략했다.
_MESSAGES = text(
    "[공개본에서는 SQL 본문을 생략함: 사용자 메시지 묶음 조회]"
).bindparams(bindparam("ids", expanding=True))

# 공개본: 실제 SQL은 생략했다.
_INSERT_SOURCE = text("[공개본에서는 SQL 본문을 생략함: 일기 근거 메시지 기록(ON CONFLICT DO UPDATE)]")

# 공개본: 실제 SQL은 생략했다.
_UPSERT_DOCUMENT = text("[공개본에서는 SQL 본문을 생략함: 일기 회상 문서 갱신(upsert)]")

# 공개본: 실제 SQL은 생략했다.
_LOAD_DOCUMENT = text("[공개본에서는 SQL 본문을 생략함: 일기 회상 문서와 현재 기억 세대 조회]")

# 공개본: 실제 SQL은 생략했다.
_WRITE_EMBEDDING = text("[공개본에서는 SQL 본문을 생략함: 원문 해시가 같을 때만 회상 임베딩 저장(조건부 UPDATE)]")


async def record_diary_sources(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    diary_id: uuid.UUID,
    message_ids: Sequence[int],
) -> None:
    ids = list(dict.fromkeys(message_ids))
    if not ids:
        return
    rows = (await session.execute(_MESSAGES, {"user_id": user_id, "ids": ids})).mappings().all()
    found = {int(row["id"]): row for row in rows}
    if set(found) != set(ids) or any(row["sender"] != "user" for row in rows):
        raise ValueError("diary provenance must contain only owned user messages")
    for message_id in ids:
        row = found[message_id]
        content = message_content.read_message_content(user_id=user_id, legacy_text=row["content"],
            ciphertext=row.get("content_ciphertext"), chars=row.get("content_chars"))
        await session.execute(
            _INSERT_SOURCE,
            {
                "user_id": user_id,
                "diary_id": diary_id,
                "message_id": message_id,
                "source_hash": hashlib.sha256(content.encode("utf-8")).hexdigest(),
            },
        )


async def upsert_diary_recall_document(
    session: AsyncSession, *, user_id: uuid.UUID, diary_id: uuid.UUID
) -> None:
    await advisory_xact_lock(session, user_id)
    row = (
        await session.execute(
            _UPSERT_DOCUMENT,
            {
                "user_id": user_id,
                "diary_id": diary_id,
                "embedding_model": settings.embedder_model,
                "index_version": INDEX_VERSION,
            },
        )
    ).first()
    if row is None:
        # upsert가 0행이면 그 일기는 회상 색인에 영원히 안 들어간다. 다시 시도하는 경로도 없다.
        # 조용히 넘어가면 몇 주 뒤 "일기를 못 찾는다"로만 드러나고 원인 추적이 불가능하다.
        # 걸릴 수 있는 조건: 아직 published가 아님·삭제됨·계정 삭제 장벽.
        _log.warning(
            "일기 회상 색인 대상 아님 — 문서를 만들지 못했다(user=%s diary=%s)", user_id, diary_id
        )
        return
    mode = await shared.storage_mode(session)
    # The default private path has no shared routing work. An existing reference
    # still needs the compatible reader/writer even after sharing is disabled.
    if (mode != "private" or row[2] is not None) and await shared.ensure_for_diary(
        session, user_id=user_id, diary_id=diary_id, mode=mode,
    ):
        return
    dedup_key = f"{INDEX_VERSION}:{settings.embedder_model}:{diary_id}:{row[0]}:{int(row[1])}"
    # finalize holds the job row before its user lock. A committed duplicate can
    # be observed without waiting for that UPDATE; inserting against it while
    # holding the user lock would invert those two locks. ON CONFLICT remains
    # the final guard for a concurrent first insert.
    # 공개본: 실제 SQL은 생략했다.
    exists = await session.scalar(text("[공개본에서는 SQL 본문을 생략함: 같은 dedup 키의 작업이 있는지 확인]"), {"job_type": JOB_DIARY_RECALL_EMBED, "dedup_key": dedup_key})
    if exists:
        return
    await jobs.enqueue(
        session,
        queue="content",
        job_type=JOB_DIARY_RECALL_EMBED,
        dedup_key=dedup_key,
        user_id=user_id,
        payload={"schema_version": INDEX_VERSION, "diary_id": str(diary_id)},
    )


async def embed_diary_document(
    session: AsyncSession, *, user_id: uuid.UUID, diary_id: uuid.UUID
) -> tuple[str, int, str, str, str] | shared.SharedDiaryRoute | None:
    """Load an eligible document. The caller embeds after closing this session."""
    row = (
        await session.execute(_LOAD_DOCUMENT, {"user_id": user_id, "diary_id": diary_id})
    ).mappings().first()
    if row is None:
        return None
    if await shared.should_route(session, user_id=user_id, diary_id=diary_id):
        return shared.SharedDiaryRoute(user_id=user_id, diary_id=diary_id)
    return (
        str(row["search_text"]),
        int(row["suppression_generation"]),
        str(row["source_hash"]),
        str(row["embedding_model"]),
        str(row["index_version"]),
    )


async def write_diary_embedding(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    diary_id: uuid.UUID,
    source_hash: str,
    generation: int,
    embedding_model: str,
    index_version: str,
    vector: Sequence[float],
) -> bool:
    await advisory_xact_lock(session, user_id)
    if await shared.ensure_for_diary(session, user_id=user_id, diary_id=diary_id):
        return False
    row = (
        await session.execute(
            _WRITE_EMBEDDING,
            {...},
        )
    ).first()
    if row is not None:
        await shared.ensure_for_diary(session, user_id=user_id, diary_id=diary_id)
    return row is not None


async def embed_text(value: str) -> list[float]:
    return await memory_embeddings.embed_query(value)
