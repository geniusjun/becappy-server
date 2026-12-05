"""registry 전이 — component 원자성과 stale 판정 차단.

일부만 반영하면 supersede된 기억은 닫혔는데 새 기억은 active가 아닌 상태가 생겨,
그 사이 검색에 아무것도 안 잡힌다.
"""
from __future__ import annotations

import uuid

import pytest

from app.services.memory import mem0_registry_repo as repo
from app.services.memory.mem0_consolidation import Transition

UID = uuid.uuid4()


class _Res:
    def __init__(self, rows):
        self._rows = rows

    def first(self):
        return self._rows[0] if self._rows else None

    def all(self):
        return self._rows


class _Session:
    def __init__(self, *, revision=1, epoch=0, applied=True):
        self.revision = revision
        self.epoch = epoch
        self.applied = applied
        self.calls: list[tuple[str, dict]] = []

    async def execute(self, stmt, params=None):
        s = str(stmt)
        self.calls.append((s, params or {}))
        if s == str(repo._CHECK_REVISION):
            return _Res([(self.revision, self.epoch)])
        if s == str(repo._APPLY):
            return _Res([(params["id"],)] if self.applied else [])
        if s == str(repo._LOCK_COMPAT_SUMMARY):
            return _Res([])  # Original fixtures represent users without a baseline.
        if s == str(repo._PENDING) or s == str(repo._COMPARISON_POOL):
            return _Res([])
        raise AssertionError(f"모르는 문장: {s[:60]}")


def _t(status="active", **kw):
    return Transition(registry_id=uuid.uuid4(), semantic_status=status, **kw)


async def test_stale_revision_blocks_publish():
    """판정 중 사용자 상태가 바뀌면 낡은 결과다 — 반영하지 않는다."""
    s = _Session(revision=5)
    with pytest.raises(repo.StaleConsolidation):
        await repo.apply_transitions(
            s, UID, [_t()], expected_revision=1, classification_version="v1"
        )
    assert not any(c[0] == str(repo._APPLY) for c in s.calls)  # 한 건도 안 썼다


async def test_missing_pipeline_row_blocks_publish():
    class _NoRow(_Session):
        async def execute(self, stmt, params=None):
            if str(stmt) == str(repo._CHECK_REVISION):
                return _Res([])
            return await super().execute(stmt, params)

    with pytest.raises(repo.StaleConsolidation):
        await repo.apply_transitions(
            _NoRow(), UID, [_t()], expected_revision=1, classification_version="v1"
        )
