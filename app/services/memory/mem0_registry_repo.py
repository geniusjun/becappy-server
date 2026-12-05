"""registry 전이 저장소 — 판정 결과를 원자적으로 반영한다.

**component 전체를 한 transaction에서 publish한다.** 일부만 반영하면 supersede된 기억은 닫혔는데
새 기억은 active가 아닌 상태가 생겨, 그 사이 검색에 아무것도 안 잡힌다.

외부 호출 구간의 advisory lock은 쓰지 않는다. 사용자별 pipeline state의 revision을 CAS로
확인하는 짧은 transaction만 쓴다.
"""
from __future__ import annotations

import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.services.memory.mem0_consolidation import Transition

# 이 turn에서 만들어진, 아직 판정 안 된 기억.
# 공개본: 실제 SQL은 생략했다.
_PENDING = text("[공개본에서는 SQL 본문을 생략함: 판정 대기 중인 기억 조회]")

# 비교 대상 — 같은 사용자의 살아 있는 기억만. 다른 사용자는 SQL에서 배제한다.
#
# 고르는 기준은 **턴 번호가 최근인 것**이지 의미가 비슷한 것이 아니다. 오래전에 한 얘기를
# 다시 하면 여기서는 중복으로 안 잡힌다. 그건 하루 경계 재판정이 맡는다.
# 동점 기준(`id`)이 없으면 같은 turn_seq가 24건씩 있을 때 매번 다른 것이 뽑혀 결과가
# 비결정이 된다.
# 공개본: 실제 SQL은 생략했다.
_COMPARISON_POOL = text("[공개본에서는 SQL 본문을 생략함: 비교 대상 기억 조회]")

# 전이 — 판정 시점의 revision을 확인해 stale 결과를 막는다.
# 공개본: 실제 SQL은 생략했다.
_APPLY = text("[공개본에서는 SQL 본문을 생략함: 기억 판정 결과 반영(조건부 UPDATE)]")

# 같은 사용자의 pipeline revision이 바뀌었으면 판정이 낡았다.
# 공개본: 실제 SQL은 생략했다.
_CHECK_REVISION = text("[공개본에서는 SQL 본문을 생략함: 기억 파이프라인 리비전 확인]")

# Foreground publication locks chat_contexts before supplied memory rows. Take
# that same lock before a destructive transition; waiting on it after the
# registry UPDATE would invert publication's order. No advisory lock is added:
# worker finalization already owns its job row, which foreground may enqueue.
# 공개본: 실제 SQL은 생략했다.
_LOCK_COMPAT_SUMMARY = text("[공개본에서는 SQL 본문을 생략함: 호환 요약이 있는 컨텍스트 행 잠금(FOR UPDATE)]")

# 공개본: 실제 SQL은 생략했다.
_INVALIDATE_COMPAT_SUMMARY = text("[공개본에서는 SQL 본문을 생략함: 호환 요약 무효화 리비전 기록]")

_DESTRUCTIVE_STATUSES = frozenset({"superseded", "excluded"})

# 공개본: 실제 SQL은 생략했다.
_PROPAGATE_REQUIRED = text("[공개본에서는 SQL 본문을 생략함: 중복 기억의 '필수' 표시를 남은 쪽으로 옮기기]")

# 공개본: 실제 SQL은 생략했다.
_COPY_DUPLICATE_SOURCES = text("[공개본에서는 SQL 본문을 생략함: 중복 기억의 근거를 남은 쪽으로 복사(ON CONFLICT DO NOTHING)]")


class StaleConsolidation(RuntimeError):
    """판정 중 사용자 상태가 바뀌었다 — publish하지 않고 다시 판정한다."""


async def load_pending(session: AsyncSession, user_id: uuid.UUID, *, turn_seq: int) -> list[dict]:
    rows = (await session.execute(_PENDING, {"user_id": user_id, "turn_seq": turn_seq})).all()
    return [
        {"id": r[0], "provider_memory_id": r[1], "source_turn_seq": r[2],
         "content_hash": r[3], "occurred_at": r[4]}
        for r in rows
    ]


async def load_comparison_pool(
    session: AsyncSession, user_id: uuid.UUID, *, turn_seq: int, limit: int = 12
) -> list[dict]:
    rows = (
        await session.execute(
            _COMPARISON_POOL, {"user_id": user_id, "turn_seq": turn_seq, "limit": limit}
        )
    ).all()
    return [
        {"id": r[0], "provider_memory_id": r[1], "source_turn_seq": r[2],
         "content_hash": r[3], "occurred_at": r[4]}
        for r in rows
    ]


async def apply_transitions(
    session: AsyncSession,
    user_id: uuid.UUID,
    transitions: list[Transition],
    *,
    expected_revision: int,
    classification_version: str,
) -> int:
    """component 전체를 한 transaction에서 반영한다. 반환 = 실제 변경된 행 수.

    커밋은 호출측 소유 — 커서 전진과 같은 transaction에 묶을 수 있다.
    """
    row = (await session.execute(_CHECK_REVISION, {"user_id": user_id})).first()
    if row is None or int(row[0]) != expected_revision:
        raise StaleConsolidation(
            f"pipeline revision이 바뀌었다: 기대 {expected_revision} / 실제 {row[0] if row else None}"
        )
    compat_locked = False
    if any(t.semantic_status in _DESTRUCTIVE_STATUSES for t in transitions):
        compat_locked = (await session.execute(
            _LOCK_COMPAT_SUMMARY, {"user_id": user_id}
        )).first() is not None
    compat_invalidated = False
    changed = 0
    for t in transitions:
        got = (
            await session.execute(
                _APPLY,
                {...},
            )
        ).first()
        if got is not None:
            changed += 1
            if (compat_locked and not compat_invalidated
                    and t.semantic_status in _DESTRUCTIVE_STATUSES):
                # Record only an actually applied semantic retirement. A
                # terminal/no-op or a duplicate compaction must not quarantine
                # otherwise usable historical context. The context lock is
                # already held, so this cannot add registry -> context waiting.
                invalidated = (await session.execute(
                    _INVALIDATE_COMPAT_SUMMARY, {"user_id": user_id}
                )).first()
                if invalidated is None:
                    raise StaleConsolidation("compatibility binding changed")
                compat_invalidated = True
    linked = [transition.registry_id for transition in transitions
              if transition.duplicate_of is not None or transition.superseded_by is not None]
    if linked:
        await session.execute(_PROPAGATE_REQUIRED, {"user_id": user_id, "ids": linked})
        await session.execute(_COPY_DUPLICATE_SOURCES, {"user_id": user_id, "ids": linked})
    return changed
