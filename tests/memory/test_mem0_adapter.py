"""벡터 저장소 façade 계약.

검증 대상:
 1. 런타임 DDL을 치지 않는다(engine 주입)
 2. user filter + 결과 재검증으로 타 사용자 결과가 새지 않는다
 3. 모든 연산에 timeout이 걸린다(동기 vecs가 lease를 넘겨 붙잡지 못하게)
"""
from __future__ import annotations

import asyncio

import pytest

from app.services.memory import mem0_adapter as ma

UID = "11111111-1111-1111-1111-111111111111"
OTHER = "22222222-2222-2222-2222-222222222222"
DIM = 4


# ─────────────────────────────────────────────────────────────
# adapter 동작 — 가짜 collection으로 계약만 본다
# ─────────────────────────────────────────────────────────────
class _FakeCollection:
    def __init__(self, *, delay: float = 0.0):
        self.rows: dict[str, tuple[list[float], dict]] = {}
        self.delay = delay
        self.queries: list[dict] = []

    def _sleep(self):
        if self.delay:
            import time

            time.sleep(self.delay)

    def upsert(self, records):
        self._sleep()
        for rid, vec, payload in records:
            self.rows[rid] = (vec, payload)

    def fetch(self, ids):
        self._sleep()
        return [(i, self.rows[i][0], self.rows[i][1]) for i in ids if i in self.rows]

    def query(self, *, data, limit, filters, include_value, include_metadata):
        self._sleep()
        self.queries.append(filters)
        out = []
        for rid, (_vec, payload) in list(self.rows.items())[:limit]:
            out.append((rid, 0.9, payload))
        return out

    def delete(self, ids=None, filters=None):
        self._sleep()
        if filters is not None:
            uid = filters["user_id"]["$eq"]
            gone = [r for r, (_v, p) in self.rows.items() if p.get("user_id") == uid]
        else:
            gone = [r for r in (ids or []) if r in self.rows]
        for r in gone:
            self.rows.pop(r, None)
        return gone


def _adapter(col) -> ma.Mem0VectorIndexAdapter:
    a = ma.Mem0VectorIndexAdapter(client=None, collection_name="moly_memories_v2", dimension=DIM)
    a._collection = col
    return a


def _rec(rid, uid=UID):
    return ma.VectorRecord(id=rid, embedding=[0.1] * DIM, payload={"user_id": uid, "turn_seq": 1})


async def test_insert_then_get_roundtrip():
    col = _FakeCollection()
    a = _adapter(col)
    assert await a.insert_many([_rec("m1"), _rec("m2")], user_id=UID) == ["m1", "m2"]
    got = await a.get_many(["m1", "m2"], user_id=UID)
    assert {r.id for r in got} == {"m1", "m2"}


async def test_insert_rejects_payload_for_another_user():
    """payload가 인증 사용자와 다르면 provider로 보내지 않는다."""
    a = _adapter(_FakeCollection())
    with pytest.raises(ma.Mem0ContractError):
        await a.insert_many([_rec("m1", uid=OTHER)], user_id=UID)


async def test_insert_rejects_wrong_dimension():
    a = _adapter(_FakeCollection())
    bad = ma.VectorRecord(id="m1", embedding=[0.1] * (DIM + 1), payload={"user_id": UID})
    with pytest.raises(ma.Mem0ContractError):
        await a.insert_many([bad], user_id=UID)


async def test_search_applies_user_filter_at_provider():
    col = _FakeCollection()
    a = _adapter(col)
    await a.insert_many([_rec("m1")], user_id=UID)
    await a.search([0.1] * DIM, user_id=UID)
    assert col.queries[0] == {"user_id": {"$eq": UID}}


async def test_search_discards_foreign_rows_even_if_provider_leaks():
    """provider 필터를 최종 방어선으로 믿지 않는다 — 결과를 다시 검증한다."""
    col = _FakeCollection()
    col.rows["leak"] = ([0.1] * DIM, {"user_id": OTHER})
    a = _adapter(col)
    assert await a.search([0.1] * DIM, user_id=UID) == []


async def test_get_many_discards_foreign_rows():
    col = _FakeCollection()
    col.rows["leak"] = ([0.1] * DIM, {"user_id": OTHER})
    a = _adapter(col)
    assert await a.get_many(["leak"], user_id=UID) == []


async def test_every_operation_is_bounded_by_timeout():
    """동기 vecs 호출이 lease보다 오래 붙잡으면 fencing이 깨진다 — 반드시 끊긴다."""
    col = _FakeCollection(delay=0.5)
    a = _adapter(col)
    with pytest.raises(asyncio.TimeoutError):
        await a.insert_many([_rec("m1")], user_id=UID, timeout=0.01)
    with pytest.raises(asyncio.TimeoutError):
        await a.search([0.1] * DIM, user_id=UID, timeout=0.01)


async def test_empty_inputs_do_not_touch_provider():
    col = _FakeCollection()
    a = _adapter(col)
    assert await a.insert_many([], user_id=UID) == []
    assert await a.get_many([], user_id=UID) == []
    assert await a.delete([]) == 0
    assert col.queries == [] and col.rows == {}


# ─────────────────────────────────────────────────────────────
# 실 드라이버·행 형식
# ─────────────────────────────────────────────────────────────
def test_sync_engine_uses_psycopg2_not_asyncpg():
    """앱의 asyncpg 엔진을 넘기면 vecs 동기 호출이 MissingGreenlet으로 터진다."""
    eng = ma.build_sync_engine("postgresql+asyncpg://u:p@h:5432/db")
    assert eng.dialect.driver == "psycopg2"
    assert eng.dialect.name == "postgresql"


def test_sync_engine_normalizes_every_dsn_form():
    for dsn in (
        "postgresql+asyncpg://u:p@h/db", "postgres://u:p@h/db", "postgresql://u:p@h/db",
    ):
        assert ma.build_sync_engine(dsn).dialect.driver == "psycopg2"


def test_sync_engine_has_bounded_pool():
    """vecs 기본 5+10 무제어 풀을 쓰지 않는 것이 이 façade의 존재 이유 중 하나다."""
    eng = ma.build_sync_engine("postgresql://u:p@h/db", pool_size=3, max_overflow=0)
    assert eng.pool.size() == 3
    assert eng.pool._max_overflow == 0


class _RowLike:
    """SQLAlchemy 2.0 Row 흉내 — 튜플처럼 보이지만 tuple 서브클래스가 아니다."""

    def __init__(self, *values):
        self._v = values

    def __len__(self):
        return len(self._v)

    def __getitem__(self, i):
        return self._v[i]


def test_row_objects_are_unpacked_even_though_not_tuples():
    """isinstance(row, tuple)로 거르면 실제 결과가 전부 튕긴다(실측)."""
    rid, vec, payload = ma._unpack(_RowLike("id1", [0.1], {"user_id": "u"}))
    assert rid == "id1" and payload == {"user_id": "u"}


def test_numpy_like_vector_does_not_break_truthiness():
    """`vec or []`는 numpy 배열에서 ValueError로 터진다 — None 비교여야 한다."""
    import numpy as np

    row = _RowLike("id1", np.array([0.1, 0.2, 0.3]), {"user_id": "u"})
    rid, vec, payload = ma._unpack(row)
    assert len(list(vec)) == 3
