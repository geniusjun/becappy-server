"""잡 시도 telemetry — 기록은 남되, 실패해도 잡을 막지 않는다."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from app.services.queue import job_telemetry as jt
from app.services.queue.jobs import ClaimedJob


def _job(attempt: int = 1) -> ClaimedJob:
    return ClaimedJob(
        id=uuid.uuid4(),
        queue="content",
        job_type="memory_extract",
        user_id=uuid.uuid4(),
        dedup_key="d1",
        payload={},
        attempt=attempt,
        max_attempts=3,
        lease_owner="W1",
        lease_token=uuid.uuid4(),
        lease_until=datetime.now(timezone.utc) + timedelta(seconds=60),
        expires_at=None,
    )


class _Session:
    def __init__(self, sink: list, *, raises: Exception | None = None):
        self.sink = sink
        self.raises = raises

    async def execute(self, stmt, params=None):
        if self.raises is not None:
            raise self.raises
        self.sink.append((str(stmt), params))

    async def commit(self):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _factory(sink: list, *, raises: Exception | None = None):
    def _maker():
        return lambda: _Session(sink, raises=raises)

    return _maker


async def test_recording_failure_never_propagates():
    """telemetry는 잡 실행의 정본이 아니다 — DB가 죽어도 잡 처리를 막지 않는다."""
    job = _job()
    await jt.record_start(job, _factory([], raises=RuntimeError("db down")))
    await jt.record_outcome(job, _factory([], raises=RuntimeError("db down")), jt.OUTCOME_SUCCEEDED)
