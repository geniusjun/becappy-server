"""Answer-complete diary recall used by the agent and Dev diagnostics."""
from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.profile import Profile
from app.services.users.account import _uid
from app.services.common import naming
from app.services.users import privacy

MAX_RETURNED = 5

# 공개본: 실제 SQL은 생략했다.
_RECALL = text("[공개본에서는 SQL 본문을 생략함: 벡터 유사도와 기간·초점 조건으로 일기 회상 검색]")


def _vector_literal(vector: list[float] | None) -> str | None:
    if vector is None:
        return None
    return "[" + ",".join(format(float(value), ".9g") for value in vector) + "]"


async def recall(
    session: AsyncSession,
    user_id: str | uuid.UUID,
    *,
    query: str | None,
    need: str = "summary",
    from_date: date | None = None,
    to_date: date | None = None,
    focus_id: uuid.UUID | None = None,
    limit: int = 3,
    query_embedding: list[float] | None = None,
) -> dict[str, Any]:
    uid = _uid(str(user_id)) if not isinstance(user_id, uuid.UUID) else user_id
    await privacy.ensure_subject_active(session, uid)
    if from_date and to_date and from_date > to_date:
        raise ValueError("from_date must be <= to_date")
    if focus_id is not None:
        query = None
    effective_limit = max(1, min(limit, MAX_RETURNED))
    nickname = await session.scalar(select(Profile.nickname).where(Profile.id == uid))
    rows = (
        await session.execute(
            _RECALL,
            {...},
        )
    ).mappings().all()
    exact_count = int(rows[0]["exact_count"]) if rows else 0
    include_body = need in {"full", "full_card", "quote"}
    # 질의를 줬는데 맞은 게 하나도 없으면, 돌려주는 건 "그 질의의 답"이 아니라 그냥 최근 일기다.
    # 일기가 아예 없어서 빈 목록인 경우와 구분한다 — 그건 "안 맞은" 게 아니라 "없는" 것이다.
    fallback = bool(query) and exact_count == 0 and bool(rows)
    items = []
    for row in rows:
        body = naming.render(str(row["content"] or ""), nickname)
        title = naming.render(str(row["title"]), nickname) if row["title"] else None
        matched = bool(row["content_match"])
        # 본문 유무는 **요청 단위가 아니라 행 단위**로 정한다. 요청 단위로 정하면 한 건만
        # 맞아도 안 맞은 행까지 본문이 실린다 — 자리를 채우려고 딸려온 일기인데
        # 모델은 그걸 물어본 일기로 읽는다. 안 맞은 행은 날짜·제목만 준다.
        # 본문 없이 줄 때도 제목은 남긴다. 날짜와 제목만으로 "이건가?" 하고 되물을 수 있다.
        if fallback or not matched:
            excerpt, full_body = None, None
        elif include_body:
            # excerpt와 body에 같은 본문을 두 번 담으면 도구 결과 예산(600토큰)을 두 배로 먹어
            # 전문 2건만 요청해도 잘린다(실측 101자). 전문을 줄 때는 body 한 곳에만 담는다.
            excerpt, full_body = None, body
        else:
            excerpt, full_body = body[:400], None
        items.append(
            {
                "ref": {"type": "diary", "id": str(row["id"])},
                "id": str(row["id"]),
                "kind": row["kind"],
                "display_date": row["display_date"].isoformat(),
                "title": title,
                "excerpt": excerpt,
                "body": full_body,
                "weather": row["weather"],
                "read": row["first_read_at"] is not None,
                "content_match": matched,
            }
        )
    return {
        # 질의에 맞은 게 없으면 그 사실을 상태로 알린다. 모델이 최근 일기를 답인 양 내놓지 않게.
        "status": "no_content_match" if fallback else "ok",
        "matched_count": exact_count,
        "returned_count": len(items),
        "coverage": "complete" if exact_count <= effective_limit else "partial",
        "has_more": exact_count > effective_limit,
        "items": items,
    }
