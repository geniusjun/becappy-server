"""Shared embeddings for approved public copy; owned diary projections stay private."""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.advisory_lock import advisory_xact_lock
from app.services.common import config_store
from app.services.queue import jobs

MODE_KEY = "diary_embedding_storage_mode"
JOB_DIARY_TEMPLATE_EMBED = "diary_template_embed"
INDEX_VERSION = "diary-recall-v1"
DIMENSIONS = 1536


@dataclass(frozen=True)
class SharedDiaryRoute:
    user_id: uuid.UUID
    diary_id: uuid.UUID


def approved_welcome_pairs() -> list[tuple[str, str]]:
    # Lazy import: diary publication itself imports diary_recall_repo.
    from app.services.journal import diary

    result = []
    for value in (diary._WELCOME_CONTENT, diary._WELCOME_CONTENT_EN, diary._WELCOME_CONTENT_JA):
        title, separator, body = value.partition("\n\n")
        if not separator:
            raise ValueError("invalid approved welcome copy")
        result.append((title, body))
    return result


async def storage_mode(session: AsyncSession) -> str:
    values = await config_store.get_config_values(session, [MODE_KEY])
    mode = values.get(MODE_KEY, "private")
    if mode not in ("private", "dual", "shared"):
        raise ValueError("invalid diary embedding storage mode")
    return mode


# 공개본: 실제 SQL은 생략했다.
_OWNED = "[공개본에서는 SQL 본문을 생략함: 공유 임베딩을 쓸 수 있는 일기인지 판정 조회]"

# 공개본: 실제 SQL은 생략했다.
_INSERT = text("[공개본에서는 SQL 본문을 생략함: 공유 템플릿 임베딩 생성(INSERT … SELECT)]")

# 공개본: 실제 SQL은 생략했다.
_SEED = text("[공개본에서는 SQL 본문을 생략함: 공유 템플릿 임베딩을 사용자 임베딩으로 채우기]")

# 공개본: 실제 SQL은 생략했다.
_ATTACH = text("[공개본에서는 SQL 본문을 생략함: 일기 회상 문서에 공유 임베딩 연결(조건부 UPDATE)]")


async def _owned(session: AsyncSession, user_id: uuid.UUID, diary_id: uuid.UUID, *, lock=False):
    pairs = approved_welcome_pairs()
    # 공개본: 실제 SQL은 생략했다.
    query = _OWNED + ("[공개본에서는 SQL 본문을 생략함: 행 잠금(FOR UPDATE)]" if lock else "")
    return (await session.execute(text(query), {
        "user_id": user_id, "diary_id": diary_id,
        "titles": [p[0] for p in pairs], "bodies": [p[1] for p in pairs],
    })).mappings().first()


async def should_route(session: AsyncSession, *, user_id: uuid.UUID, diary_id: uuid.UUID) -> bool:
    mode = await storage_mode(session)
    row = await _owned(session, user_id, diary_id)
    if row is None:
        return False
    if row["valid_shared_id"]:
        return bool(row["shared_ready"]) or mode != "dual"
    return mode == "shared" and bool(row["approved"])


async def enqueue_shared(session: AsyncSession, shared_id: uuid.UUID) -> None:
    await jobs.enqueue(
        session, queue=jobs.QUEUE_CONTENT, job_type=JOB_DIARY_TEMPLATE_EMBED,
        dedup_key=f"diary-template:{shared_id}", user_id=None,
        payload={"schema_version": INDEX_VERSION, "shared_id": str(shared_id)},
    )


async def ensure_for_diary(
    session: AsyncSession, *, user_id: uuid.UUID, diary_id: uuid.UUID, mode: str | None = None,
) -> bool:
    """Route approved input or an existing valid reference. False keeps private embedding work.

    A ready canonical is immutable. A historical private variant never gets replaced by it.
    The user lock and row lock serialize this with publication/deletion and cutover tooling.
    """
    await advisory_xact_lock(session, user_id)
    if mode is None:
        mode = await storage_mode(session)
    elif mode not in ("private", "dual", "shared"):
        raise ValueError("invalid diary embedding storage mode")
    row = await _owned(session, user_id, diary_id, lock=True)
    if row is None:
        return False
    params = {"user_id": user_id, "diary_id": diary_id}
    if row["shared_embedding_id"] and not row["valid_shared_id"]:
        # 공개본: 실제 SQL은 생략했다.
        await session.execute(text("[공개본에서는 SQL 본문을 생략함: 공유 임베딩 연결 해제]"), params)
    if not row["valid_shared_id"] and (mode == "private" or not row["approved"]):
        return False
    if not row["valid_shared_id"]:
        await session.execute(_INSERT, params)
    # No external call: prefer a valid existing private vector when canonical is still pending.
    await session.execute(_SEED, params)
    attached = (await session.execute(_ATTACH, {**params, "materialize": mode != "shared"})).first()
    if attached is None:
        # Existing variant differs: keep its original private vector and detach any stale pointer.
        # 공개본: 실제 SQL은 생략했다.
        await session.execute(text("[공개본에서는 SQL 본문을 생략함: 사용자 임베딩이 있으면 공유 임베딩 연결 해제]"), params)
        if not row["private_ready"]:
            raise ValueError("shared embedding input mismatch")
        return True
    shared_id, ready = attached
    if not ready:
        await enqueue_shared(session, shared_id)
    return bool(ready) or mode != "dual"


async def load_shared(session: AsyncSession, shared_id: uuid.UUID):
    # 공개본: 실제 SQL은 생략했다.
    return (await session.execute(text("[공개본에서는 SQL 본문을 생략함: 임베딩이 비어 있는 공유 템플릿 조회]"), {"id": shared_id})).mappings().first()


async def write_shared(session: AsyncSession, *, source: dict, vector: list[float]) -> bool:
    if len(vector) != DIMENSIONS:
        raise ValueError("invalid shared embedding dimensions")
    literal = "[" + ",".join(format(float(v), ".9g") for v in vector) + "]"
    # 공개본: 실제 SQL은 생략했다.
    row = (await session.execute(text("[공개본에서는 SQL 본문을 생략함: 비어 있는 공유 임베딩만 채우기(조건부 UPDATE)]"), {**source, "vector": literal})).first()
    return row is not None
