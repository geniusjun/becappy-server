"""잡 플랫폼 — `async_jobs` 큐의 enqueue/claim/finalize/heartbeat/reaper.

설계 불변식(어기면 조용히 깨진다):
 1. **attempt는 claim 시점에 증가**한다(claim 트랜잭션 안). finalize는 다시 증가시키지 않는다.
    이래야 크래시로 finalize를 못 한 잡도 재클레임마다 카운트돼 반드시 dead에 도달한다
    (poison job 무한루프 방지).
 2. **claim은 `ready`만** 대상으로 한다. 만료 lease 회수(reaper)를 claim 쿼리/트랜잭션에 섞지 않는다.
 3. **finalize·heartbeat은 fencing UPDATE**: 실행 중이고 임대 소유자·토큰이 일치할 때만 바꾼다.
    0행이면 lease를 잃은 것이므로 **도메인 반영도 하지 않는다**(늦게 돌아온 소비자의 오확정 차단).
 4. **reaper는 (1)terminal running → (2)retryable running → (3)terminal ready 를 각각
    별도 트랜잭션·commit**으로 돈다. 한 트랜잭션으로 합치지 않는다.
 5. terminal(succeeded/dead/cancelled)에서 같은 행을 ready로 되살리지 않는다. **dead 자동 삭제 없음.**
    운영 replay는 `dedup_key='replay:{old_job_id}:{operation_id}'`인 **새 행**으로만 만든다.
 6. dead 전이는 commit 이후에 PII 없는 구조화 로그 + Slack best-effort 경보를 낸다.
    **경보 실패가 job 상태를 롤백하지 않는다.**

외부 호출(LLM·푸시 등) 중에는 row lock도 세션도 쥐지 않는다 — 핸들러가 결과를 만들어 오면
finalize가 짧은 트랜잭션에서 fencing UPDATE + 도메인 반영 + 후속 enqueue를 함께 커밋한다.
"""
from __future__ import annotations

import json
import hashlib
import logging
import random
import re
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.services.messaging import slack_notify

_log = logging.getLogger("moly-worker")

# 큐 6종 — 별도 스키마가 아니라 `queue` 컬럼 값이며 소비자 내부 슬롯으로만 분리한다.
QUEUE_CRITICAL = "critical"                    # 결제
QUEUE_INTERACTIVE_ASYNC = "interactive_async"  # 대화 후속
QUEUE_CONTENT = "content"                      # 요약·임베딩 등 콘텐츠 후처리
QUEUE_NOTIFICATION = "notification"            # 저녁 푸시
QUEUE_MAINTENANCE = "maintenance"
# 기억 색인 전용. content(일기·요약)와 섞으면 일기 300건이 도는 동안 기억이 통째로 밀린다 —
# content concurrency가 1이라 둘이 서로를 막는다.
QUEUE_MEMORY = "memory"
QUEUES: tuple[str, ...] = (
    QUEUE_CRITICAL,
    QUEUE_INTERACTIVE_ASYNC,
    QUEUE_CONTENT,
    QUEUE_MEMORY,
    QUEUE_NOTIFICATION,
    QUEUE_MAINTENANCE,
)

# reaper/finalize가 기록하는 표준 오류 코드(경보 dedup 키의 일부라 값이 계약이다).
ERROR_LEASE_EXPIRED = "lease_expired"
ERROR_ATTEMPTS_EXHAUSTED = "attempts_exhausted"
ERROR_EXPIRED = "expired"

_MAX_BACKOFF_EXP = 32  # 2**(attempt-1) 폭주 방지(어차피 cap에 걸리지만 거대 정수 연산을 피한다)


@dataclass(frozen=True, slots=True)
class QueueConfig:
    """큐별 소비자 실행값. 값은 env 전용(`Settings`) — app_config hot override 대상이 아니다."""

    name: str
    concurrency: int
    claim_batch: int
    timeout_s: float
    lease_s: float
    max_attempts: int
    # 0이면 heartbeat 없음(짧은 잡). 불변식: heartbeat <= min(lease/3, 20s).
    heartbeat_s: float = 0.0


def queue_config(queue: str) -> QueueConfig:
    """`Settings`의 `job_<queue>_*` 필드를 QueueConfig로. 미등록 큐는 오타 은폐 대신 ValueError."""
    if queue not in QUEUES:
        raise ValueError(f"알 수 없는 큐: {queue!r}")

    def _v(suffix: str) -> Any:
        return getattr(settings, f"job_{queue}_{suffix}")

    return QueueConfig(
        name=queue,
        concurrency=int(_v("concurrency")),
        claim_batch=int(_v("claim_batch")),
        timeout_s=float(_v("timeout_s")),
        lease_s=float(_v("lease_s")),
        max_attempts=int(_v("max_attempts")),
        heartbeat_s=float(_v("heartbeat_s")),
    )


@dataclass(frozen=True, slots=True)
class ClaimedJob:
    """claim된 잡 1건 + 그 claim의 lease. finalize는 이 lease_token으로만 확정할 수 있다."""

    id: uuid.UUID
    queue: str
    job_type: str
    user_id: uuid.UUID | None
    dedup_key: str
    payload: dict
    attempt: int  # claim 시점에 이미 증가된 값(1-base)
    max_attempts: int
    lease_owner: str
    lease_token: uuid.UUID
    lease_until: datetime
    expires_at: datetime | None


def _as_dict(v: Any) -> dict:
    """jsonb 컬럼 — 드라이버 코덱에 따라 dict 또는 str로 온다. 양쪽 모두 dict로 정규화."""
    if isinstance(v, dict):
        return v
    if isinstance(v, str) and v:
        try:
            parsed = json.loads(v)
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}
    return {}


def _job_from_row(row: Any) -> ClaimedJob:
    return ClaimedJob(
        id=row["id"],
        queue=row["queue"],
        job_type=row["job_type"],
        user_id=row["user_id"],
        dedup_key=row["dedup_key"],
        payload=_as_dict(row["payload"]),
        attempt=row["attempt"],
        max_attempts=row["max_attempts"],
        lease_owner=row["lease_owner"],
        lease_token=row["lease_token"],
        lease_until=row["lease_until"],
        expires_at=row["expires_at"],
    )


# ─────────────────────────────────────────────────────────────
# enqueue — (job_type, dedup_key) UNIQUE로 멱등. 여러 producer가 같은 잡을 걸어도 한 행으로 합류한다.
# ─────────────────────────────────────────────────────────────
# 공개본: 실제 SQL은 생략했다.
_ENQUEUE_SQL = text("[공개본에서는 SQL 본문을 생략함: 작업 등록(dedup 키가 있으면 ON CONFLICT DO NOTHING)]")


_PREPARATION_JOB_TYPES = frozenset(("conversation_checkpoint", "contract_compile"))


def _bound_enqueue(job_type, payload, dedup_key, priority):
    from app.services.memory.retention_preparation_context import current_binding
    binding = current_binding()
    if binding is None:
        return payload, dedup_key, priority
    if binding.building and job_type not in _PREPARATION_JOB_TYPES:
        # Public fact ingestion keeps running independently. A private build must
        # never make its own provider-memory writes or unrelated domain jobs.
        return None
    if job_type not in _PREPARATION_JOB_TYPES:
        return payload, dedup_key, priority
    body = dict(payload or {})
    identity = body.get("retention_preparation_id")
    if identity is not None and identity != str(binding.preparation_id):
        raise ValueError("preparation_job_identity_changed")
    if ("retention_preparation_building" in body
            and body["retention_preparation_building"] is not binding.building):
        raise ValueError("preparation_job_phase_changed")
    body.update(retention_preparation_id=str(binding.preparation_id),
                retention_preparation_building=binding.building)
    from app.services.memory import retention_release
    return body, retention_release.dedup_key(dedup_key), max(priority, 500) if binding.building else priority


async def enqueue(
    session: AsyncSession,
    *,
    queue: str,
    job_type: str,
    dedup_key: str,
    payload: dict | None = None,
    user_id: uuid.UUID | str | None = None,
    priority: int = 100,
    available_at: datetime | None = None,
    expires_at: datetime | None = None,
    max_attempts: int | None = None,
) -> uuid.UUID | None:
    """잡 1건 등록. 이미 같은 `(job_type, dedup_key)`가 있으면 **아무것도 하지 않고 None**(멱등).

    **커밋하지 않는다** — 호출측 트랜잭션 경계에 합류시켜 도메인 변경과 원자적으로 등록되게 한다
    (finalize 안에서 후속 잡을 거는 경로가 이 성질에 의존한다).
    """
    bound = _bound_enqueue(job_type, payload, dedup_key, priority)
    if bound is None:
        return None
    payload, dedup_key, priority = bound
    row = (
        await session.execute(
            _ENQUEUE_SQL,
            {...},
        )
    ).first()
    return row[0] if row is not None else None


# 배치 enqueue — 같은 (queue, job_type)의 잡 여러 건을 unnest 1문으로 등록한다.
# sweep처럼 행당 enqueue가 왕복 N회가 되는 곳 전용. 멱등(ON CONFLICT DO NOTHING)과
# "커밋하지 않는다" 계약은 enqueue와 동일하다.
# 공개본: 실제 SQL은 생략했다.
_ENQUEUE_MANY_SQL = text("[공개본에서는 SQL 본문을 생략함: 작업 여러 건 등록(ON CONFLICT DO NOTHING)]")


async def enqueue_many(
    session: AsyncSession,
    *,
    queue: str,
    job_type: str,
    items: list[tuple[uuid.UUID | str | None, str, dict | None]],
    priority: int = 100,
    max_attempts: int | None = None,
) -> int:
    """(user_id, dedup_key, payload) 목록을 한 문장으로 등록. 반환 = 새로 삽입된 수.

    이미 있는 (job_type, dedup_key)는 조용히 건너뛴다(enqueue의 None 반환과 등가).
    """
    if not items:
        return 0
    user_ids, dedup_keys, payloads, hashes, versions = [], [], [], [], []
    for user_id, dedup_key, payload in items:
        bound = _bound_enqueue(job_type, payload, dedup_key, priority)
        if bound is None:
            return 0
        payload, dedup_key, priority = bound
        wire = json.dumps(payload or {}, sort_keys=True, separators=(",", ":"))
        user_ids.append(user_id)
        dedup_keys.append(dedup_key)
        payloads.append(wire)
        hashes.append(hashlib.sha256(wire.encode("utf-8")).hexdigest())
        versions.append(str((payload or {}).get("schema_version", "job-payload-v1")))
    res = await session.execute(
        _ENQUEUE_MANY_SQL,
        {...},
    )
    return int(res.rowcount or 0)


# 공개본: 실제 SQL은 생략했다.
_REPLAY_DEAD_SQL = text("[공개본에서는 SQL 본문을 생략함: 죽은 작업을 새 작업으로 되살리기(INSERT … SELECT)]")


async def replay_dead(
    session: AsyncSession, *, job_id: uuid.UUID, operation_id: uuid.UUID
) -> uuid.UUID | None:
    """dead 원본을 불변으로 보존하고 같은 payload의 새 잡을 만든다. 커밋은 호출측 소유."""
    row = (
        await session.execute(
            # 같은 bind를 dedup 문자열과 uuid 열에 함께 쓰므로 wire는 text로 고정하고 SQL에서
            # uuid 위치만 명시 cast한다. asyncpg의 한 parameter-one-type 규칙을 따른다.
            _REPLAY_DEAD_SQL, {"job_id": job_id, "operation_id": str(operation_id)}
        )
    ).first()
    return row[0] if row is not None else None


# 배치 replay — sweep이 dead 잡 N건을 한 문장으로 되살린다. 술어·dedup 규칙은
# _REPLAY_DEAD_SQL과 동일해야 한다(둘이 어긋나면 sweep과 수동 replay의 멱등 키가 갈린다).
# 공개본: 실제 SQL은 생략했다.
_REPLAY_DEAD_MANY_SQL = text("[공개본에서는 SQL 본문을 생략함: 죽은 작업 여러 건 되살리기(INSERT … SELECT)]")


async def replay_dead_many(
    session: AsyncSession, *, pairs: list[tuple[uuid.UUID, uuid.UUID]]
) -> set[uuid.UUID]:
    """(job_id, operation_id) 목록 배치 replay. 반환 = 실제로 되살린 원본 job_id 집합."""
    if not pairs:
        return set()
    rows = (
        await session.execute(
            _REPLAY_DEAD_MANY_SQL,
            {
                "job_ids": [j for j, _o in pairs],
                "operation_ids": [str(o) for _j, o in pairs],
            },
        )
    ).all()
    return {r[0] for r in rows}


# ─────────────────────────────────────────────────────────────
# claim — ready만. lease reclaim을 섞지 않는다(불변식 2).
# ─────────────────────────────────────────────────────────────
_CLAIM_SQL = text("""
WITH candidate AS (
  SELECT id FROM async_jobs
  WHERE queue=:queue AND state='ready' AND available_at <= now()
    AND attempt < max_attempts AND (expires_at IS NULL OR expires_at > now())
    AND ((CAST(:preparation_id AS text) IS NULL
          AND COALESCE(payload->>'retention_preparation_building','false') <> 'true')
      OR (CAST(:preparation_id AS text) IS NOT NULL
          AND payload->>'retention_preparation_id'=CAST(:preparation_id AS text)
          AND payload->>'retention_preparation_building'='true'
          AND job_type IN ('conversation_checkpoint','contract_compile')))
  ORDER BY priority ASC, available_at ASC, created_at ASC
  FOR UPDATE SKIP LOCKED LIMIT :batch_size
)
UPDATE async_jobs j
SET state='running', attempt=j.attempt+1, lease_owner=:worker_id,
    lease_token=gen_random_uuid(), lease_until=now()+make_interval(secs => :lease_seconds)
FROM candidate c WHERE j.id=c.id
RETURNING j.id, j.queue, j.job_type, j.user_id, j.dedup_key, j.payload, j.attempt,
          j.max_attempts, j.lease_owner, j.lease_token, j.lease_until, j.expires_at
""")


async def claim(
    session: AsyncSession,
    queue: str,
    *,
    worker_id: str,
    batch_size: int | None = None,
    lease_s: float | None = None,
    preparation_id: uuid.UUID | None = None,
) -> list[ClaimedJob]:
    """`ready` 잡을 batch_size만큼 claim(FOR UPDATE SKIP LOCKED → 소비자 간 중복 0).

    `attempt`가 여기서 증가하고 커밋된다 — 이 프로세스가 곧바로 죽어도 그 시도는 이미 셈에 들어간다.
    """
    cfg = queue_config(queue)
    rows = (
        await session.execute(
            _CLAIM_SQL,
            {
                "queue": queue,
                "batch_size": cfg.claim_batch if batch_size is None else batch_size,
                "worker_id": worker_id,
                "lease_seconds": cfg.lease_s if lease_s is None else lease_s,
                "preparation_id": str(preparation_id) if preparation_id is not None else None,
            },
        )
    ).mappings().all()
    await session.commit()  # claim은 자체 완결 트랜잭션(가시성 확보 후 핸들러 실행)
    return [_job_from_row(r) for r in rows]


# ─────────────────────────────────────────────────────────────
# payload 고정 — 첫 시도가 정한 값을 이후 재시도가 그대로 쓰게 한다.
#
# 재시도마다 다시 계산하면 그 사이 바뀐 DB 상태 때문에 답이 달라지고, 앞 시도가 남긴
# 중간 산출물(계획·registry 행)을 아무도 이어받지 못한다. 핸들러가 "이 잡은 이 범위를
# 처리한다"를 한 번 정하고 여기 적어두면 그 문제가 사라진다.
#
# **덮어쓰지 않고 합친다** — payload의 다른 키(turn_seq 등)를 지우면 안 된다.
# ─────────────────────────────────────────────────────────────
# 공개본: 실제 SQL은 생략했다.
_FREEZE_PAYLOAD = text("[공개본에서는 SQL 본문을 생략함: 작업 payload에 고정 값 병합]")


async def freeze_job_payload(session: AsyncSession, *, job_id: uuid.UUID, patch: dict) -> None:
    """이 잡의 payload에 `patch`를 합친다. **여기서 바로 커밋한다** — 다음 시도가 읽어야 한다."""
    await session.execute(
        _FREEZE_PAYLOAD, {"job_id": job_id, "patch": json.dumps(patch, ensure_ascii=False)}
    )
    await session.commit()


# ─────────────────────────────────────────────────────────────
# finalize — 전부 fencing(불변식 3). 0행이면 도메인 반영 없이 rollback.
# ─────────────────────────────────────────────────────────────
_FENCE = "WHERE id=:id AND state='running' AND lease_owner=:worker_id AND lease_token=:lease_token"

# 공개본: 실제 SQL은 생략했다.
_DEFER_SQL = text("[공개본에서는 SQL 본문을 생략함: 임대 토큰이 일치할 때만 작업을 다시 대기로 미루기]")

_SUCCESS_SQL = text(f"""
UPDATE async_jobs
SET state='succeeded', result_code=:result_code, result_detail=CAST(:result_detail AS jsonb),
    finished_at=now(), payload_expires_at=COALESCE(payload_expires_at,now()+interval '24 hours'),
    lease_owner=NULL, lease_token=NULL, lease_until=NULL
{_FENCE}
  AND (user_id IS NULL OR NOT EXISTS (
    -- 차단 조건은 행 존재가 아니라 state다. active 행은 정상 사용자다.
    SELECT 1 FROM privacy_subject_barriers b
    WHERE b.user_id=async_jobs.user_id AND b.state <> 'active'
  ))
RETURNING id, replay_of
""")

_RETRYABLE_SQL = text(f"""
UPDATE async_jobs
SET state=CASE WHEN attempt >= max_attempts THEN 'dead' ELSE 'ready' END,
    available_at=CASE WHEN attempt >= max_attempts THEN available_at ELSE :retry_at END,
    finished_at=CASE WHEN attempt >= max_attempts THEN now() ELSE NULL END,
    payload_expires_at=CASE WHEN attempt >= max_attempts
      THEN COALESCE(payload_expires_at,now()+interval '7 days') ELSE payload_expires_at END,
    last_error_code=:error_code, last_error_at=now(),
    result_detail=CASE WHEN CAST(:reason AS text) IS NULL THEN result_detail
      ELSE COALESCE(result_detail,'{{}}'::jsonb) || jsonb_build_object('retry_reasons',
        COALESCE(result_detail->'retry_reasons','{{}}'::jsonb)
        || jsonb_build_object(CAST(attempt AS text), CAST(:reason AS text))) END,
    lease_owner=NULL, lease_token=NULL, lease_until=NULL
{_FENCE}
RETURNING state, attempt
""")
# 재시도 이유 코드는 고정 영문 코드만 남긴다(오류 문구·원문이 섞이지 않게).
_RETRY_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")

_TERMINAL_SQL = text(f"""
UPDATE async_jobs
SET state=:state, result_code=:result_code, result_detail=CAST(:result_detail AS jsonb),
    finished_at=now(), payload_expires_at=COALESCE(
      payload_expires_at,
      now()+CASE WHEN :state='dead' THEN interval '7 days' ELSE interval '24 hours' END
    ),
    last_error_code=:error_code, last_error_at=now(),
    lease_owner=NULL, lease_token=NULL, lease_until=NULL
{_FENCE}
RETURNING id
""")

# 공개본: 실제 SQL은 생략했다.
_HEARTBEAT_SQL = text("[공개본에서는 SQL 본문을 생략함: 임대 토큰이 일치할 때만 임대 연장(heartbeat)]")

# 공개본: 실제 SQL은 생략했다.
_SCRUB_RETENTION_SQL = text("[공개본에서는 SQL 본문을 생략함: 보관 기한이 지난 끝난 작업 payload를 SKIP LOCKED로 골라 비식별화]")


async def scrub_expired_payloads(session: AsyncSession) -> tuple[int, int]:
    row = (await session.execute(_SCRUB_RETENTION_SQL)).first()
    await session.commit()
    return (int(row[0]), int(row[1])) if row is not None else (0, 0)


def _fence_params(job: ClaimedJob) -> dict:
    return {"id": job.id, "worker_id": job.lease_owner, "lease_token": job.lease_token}


def _lost_lease(job: ClaimedJob, what: str) -> None:
    """lease를 잃은 늦은 소비자의 확정 시도 — 관측만(정상 동작이고, 도메인은 반영되지 않았다)."""
    _log.warning(
        "잡 %s 무시(lease 상실) — job_id=%s queue=%s job_type=%s attempt=%s",
        what, job.id, job.queue, job.job_type, job.attempt,
    )


async def finalize_success(
    session: AsyncSession,
    job: ClaimedJob,
    *,
    result_code: str = "ok",
    result_detail: dict | None = None,
    apply_domain: Callable[[AsyncSession], Awaitable[None]] | None = None,
) -> bool:
    """성공 확정 + 도메인 반영 + 후속 enqueue를 **한 짧은 트랜잭션**으로.

    fencing UPDATE가 0행이면(lease 상실) `apply_domain`을 **호출하지 않고** rollback한다.
    True=확정됨 / False=lease 상실(다른 소비자가 이미 이어받았다).
    """
    row = (
        await session.execute(
            _SUCCESS_SQL,
            {
                **_fence_params(job),
                "result_code": result_code,
                "result_detail": json.dumps(result_detail) if result_detail is not None else None,
            },
        )
    ).first()
    if row is None:
        await session.rollback()
        _lost_lease(job, "성공 확정")
        return False
    if apply_domain is not None:
        await apply_domain(session)
    await session.commit()
    # 되살린 잡이 성공했으면 알린다. **죽었다는 소식만 가고 풀렸다는 소식이 안 가면**
    # 보는 사람은 실제보다 나쁜 상태로 읽는다.
    # 경보는 **commit 이후**다 — 전송 실패가 잡 상태를 되돌리면 안 된다(불변식 6).
    if row[1] is not None:
        await notify_recovered_fields(
            job_id=job.id, original_job_id=row[1], queue=job.queue,
            job_type=job.job_type, attempt=job.attempt,
        )
    return True


async def finalize_retryable(
    session: AsyncSession,
    job: ClaimedJob,
    *,
    error_code: str,
    retry_after_s: float | None = None,
    now: datetime | None = None,
    reason: str | None = None,
) -> str | None:
    """재시도 가능 실패. attempt(=claim 때 증가분 포함)가 소진됐으면 즉시 dead로 끝낸다.

    `reason`이 있으면 `result_detail.retry_reasons`에 시도 번호별로 남긴다(없으면 건드리지 않음).
    반환 `'ready'`(재시도 예약) | `'dead'` | `None`(lease 상실 — 아무것도 바꾸지 않음).
    """
    retry_at = next_retry_at(job.attempt, now=now, retry_after_s=retry_after_s)
    if reason is not None and not (isinstance(reason, str) and _RETRY_REASON.fullmatch(reason)):
        reason = "other"
    row = (
        await session.execute(
            _RETRYABLE_SQL,
            {**_fence_params(job), "error_code": error_code, "retry_at": retry_at, "reason": reason},
        )
    ).first()
    if row is None:
        await session.rollback()
        _lost_lease(job, "재시도 확정")
        return None
    state = row[0]
    await session.commit()
    if state == "dead":  # 경보는 commit 이후 — 전송 실패가 상태를 되돌리지 않게(불변식 6)
        await notify_dead(job, error_code=error_code)
    return state


_DEFER_DEFAULT_MAX_S = 60.0
_DEFER_MAX_S = {"checkpoint_source_processing_pending": 300.0}


async def finalize_deferred(
    session: AsyncSession, job: ClaimedJob, *, reason: str, delay_s: float = 5.0,
) -> bool:
    """Checkpoint 선행 처리 또는 fenced 확정의 단기 잠금 경합 대기.

    물리 claim 번호·telemetry는 보존하며 max_attempts를 같은 양 늘려 실패
    재시도 잔여 예산을 유지한다. 확정 중의 경합은 성공 fencing과 도메인
    변경을 먼저 rollback한 동일 lease에만 적용한다. 모델/provider 오류나
    일반 도메인 실패를 이 경로로 바꿔 실패 예산을 우회하면 안 된다.
    """
    if job.job_type != "conversation_checkpoint":
        raise ValueError("defer is only supported before checkpoint model execution")
    # 요약 게시의 선행 처리 대기만 5분까지 늘릴 수 있다(오래 막히면 확인 간격을 넓힌다).
    # 그 밖의 대기(개인정보 잠금 경합 등)는 60초가 상한이다.
    cap = _DEFER_MAX_S.get(reason, _DEFER_DEFAULT_MAX_S)
    available_at = datetime.now(timezone.utc) + timedelta(seconds=max(1.0, min(delay_s, cap)))
    row = (await session.execute(_DEFER_SQL, {
        **_fence_params(job), "available_at": available_at, "reason": reason,
    })).first()
    if row is None:
        await session.rollback()
        _lost_lease(job, "선행 처리 대기")
        return False
    await session.commit()
    return True


async def finalize_terminal(
    session: AsyncSession,
    job: ClaimedJob,
    *,
    state: str,
    error_code: str,
    result_detail: dict | None = None,
) -> bool:
    """재시도 없이 즉시 종료. `state='dead'`(스키마 검증 실패·미지원 payload 등) 또는
    `'cancelled'`(expires_at 경과·대상 유저 삭제)."""
    if state not in ("dead", "cancelled"):
        raise ValueError(f"terminal 확정에 쓸 수 없는 상태: {state!r}")
    row = (
        await session.execute(
            _TERMINAL_SQL,
            {
                **_fence_params(job),
                "state": state,
                "result_code": error_code,
                "result_detail": json.dumps(result_detail) if result_detail is not None else None,
                "error_code": error_code,
            },
        )
    ).first()
    if row is None:
        await session.rollback()
        _lost_lease(job, f"{state} 확정")
        return False
    await session.commit()
    if state == "dead":
        await notify_dead(job, error_code=error_code)
    return True


async def heartbeat(
    session: AsyncSession, job: ClaimedJob, *, lease_s: float | None = None
) -> bool:
    """lease 연장 — fencing 조건 동일. False면 이미 lease를 잃었다(핸들러를 중단해야 한다)."""
    cfg = queue_config(job.queue)
    row = (
        await session.execute(
            _HEARTBEAT_SQL,
            {**_fence_params(job), "lease_seconds": cfg.lease_s if lease_s is None else lease_s},
        )
    ).first()
    await session.commit()
    return row is not None


# ─────────────────────────────────────────────────────────────
# backoff — equal-jitter 지수. attempt가 claim 때 이미 증가했다는 전제.
# base 2.0s / cap 60.0s 는 잠정 운영 시작값이다 — 실제 429 Retry-After·복구시간 **측정 후 조정 필요**.
# ─────────────────────────────────────────────────────────────
def next_retry_at(
    attempt: int, *, now: datetime | None = None, retry_after_s: float | None = None
) -> datetime:
    """`raw = min(cap, base * 2**(attempt-1))`, `delay = uniform(raw/2, raw)`.

    provider가 유효한 `Retry-After`를 주면 그보다 이르게 재시도하지 않는다(둘 중 늦은 쪽).
    """
    now = now or datetime.now(timezone.utc)
    exp = min(max(attempt, 1) - 1, _MAX_BACKOFF_EXP)
    raw_s = min(settings.job_backoff_cap_s, settings.job_backoff_base_s * (2**exp))
    at = now + timedelta(seconds=random.uniform(raw_s / 2, raw_s))
    if retry_after_s is not None and retry_after_s > 0:
        at = max(at, now + timedelta(seconds=retry_after_s))
    return at


# ─────────────────────────────────────────────────────────────
# dead 재생성 간격 — 같은 범위가 다시 걸리지 않아 사용자 처리가 영구히 멈추는 작업(약속 정리·요약)을
# 새 행으로 다시 만들 때의 공통 규칙. dead 행 자체는 되살리지 않는다(불변식 5).
# ─────────────────────────────────────────────────────────────
REDO_FIRST_DELAY = timedelta(minutes=30)
REDO_MAX_DELAY = timedelta(hours=24)
# 한 범위(원본에서 이어진 작업 전체)를 다시 만드는 최대 횟수. 간격은 30분·1시간·2시간·4시간이다.
# 작업 하나는 3회 시도한다. 한 쪽짜리 범위면 모델 호출은 원본 3회 + 다시 만든 작업 4×3회로 끝난다
# (여러 쪽으로 나뉘는 요약은 사슬마다 쪽 수 + 실패 3회까지).
# 상한이 없으면 같은 입력에서 늘 실패하는 경우 유료 모델 호출이 끝없이 반복된다.
REDO_MAX_DEPTH = 4
_REDO_DEPTH_UNKNOWN = 64  # 형식이 깨진 깊이는 원본으로 보지 않고 상한에 닿은 것으로 본다.


def redo_delay(depth: int) -> timedelta:
    """재생성 깊이별 대기: 원본 dead 30분, 1회차 1시간, 2시간, 3회차 4시간(상한 4회).

    `REDO_MAX_DELAY`(24시간)는 깊이 상한을 바꿀 때를 위한 안전 한도다.
    """
    return min(REDO_MAX_DELAY, REDO_FIRST_DELAY * (2 ** min(max(depth, 0), 16)))


@dataclass(frozen=True, slots=True)
class DeadRedo:
    """dead 작업 뒤에 무엇을 만들지.

    `depth`는 새 작업의 redo_depth(죽은 작업의 깊이 + 1)다. `exhausted`가 참이면 상한에
    닿았다는 뜻이다. 이때 모델을 부르는 작업은 더 만들지 않는다. 호출자가 멈추거나, 모델
    없이 진행만 하는 마지막 작업 한 건을 만든다.
    """

    depth: int
    exhausted: bool = False


def dead_redo(row: Any, *, now: datetime, repeat_codes: frozenset[str],
              original_once_codes: frozenset[str] = frozenset()) -> DeadRedo | None:
    """마지막 종료 작업(row)이 dead일 때 다시 만들 작업, 아니면 None.

    row = (state, id, finished_at, last_error_code, payload의 redo_depth 텍스트, ...).
    `repeat_codes`는 깊이마다 간격을 늘려 `REDO_MAX_DEPTH`번까지 다시 만든다.
    `original_once_codes`는 원본 작업(redo_depth 없음)일 때만 한 번 다시 만든다.
    상한에 닿은 dead는 간격을 기다리지 않고 바로 `exhausted`로 돌려준다(모델 호출이 없으므로).
    목록에 없는 코드(결정적 실패 등)는 None이다.
    """
    state, finished_at, code, raw_depth = row[0], row[2], row[3], row[4]
    if state != "dead" or finished_at is None:
        return None
    original = raw_depth is None
    try:
        depth = 0 if original else int(raw_depth)
    except (TypeError, ValueError):
        depth = _REDO_DEPTH_UNKNOWN
    if depth < 0:
        depth = _REDO_DEPTH_UNKNOWN
    if code in repeat_codes:
        limit = REDO_MAX_DEPTH
    elif code in original_once_codes:
        limit = 1
    else:
        return None
    if depth >= limit:
        return DeadRedo(depth + 1, exhausted=True)
    if finished_at.tzinfo is None:
        finished_at = finished_at.replace(tzinfo=timezone.utc)
    if now < finished_at + redo_delay(depth):
        return None
    return DeadRedo(depth + 1)


# ─────────────────────────────────────────────────────────────
# reaper — 큐별로 (1)terminal running → (2)retryable running → (3)terminal ready.
# **각 단계는 별도 트랜잭션·commit**(불변식 4). 합치면 한 단계의 실패가 나머지를 되돌린다.
# interval 10s / batch 50 은 잠정값 — queue oldest age와 statement DB p95 보고 **측정 후 조정 필요**.
# ─────────────────────────────────────────────────────────────
# 공개본: 실제 SQL은 생략했다.
_REAP_TERMINAL_RUNNING_SQL = text("[공개본에서는 SQL 본문을 생략함: 임대가 만료되고 더 못 하는 실행 중 작업을 SKIP LOCKED로 골라 종료]")

# 공개본: 실제 SQL은 생략했다.
_REAP_RETRYABLE_RUNNING_SQL = text("[공개본에서는 SQL 본문을 생략함: 임대가 만료된 실행 중 작업을 SKIP LOCKED로 골라 다시 대기로]")

# 공개본: 실제 SQL은 생략했다.
_REAP_TERMINAL_READY_SQL = text("[공개본에서는 SQL 본문을 생략함: 만료·시도 소진된 대기 작업을 SKIP LOCKED로 골라 종료]")


async def _reap_phase(
    session: AsyncSession, sql: Any, queue: str, batch_size: int
) -> list[dict]:
    """한 단계 = 한 트랜잭션. UPDATE 후 즉시 commit하고 그 결과 행을 돌려준다."""
    rows = (
        await session.execute(sql, {"queue": queue, "reap_batch_size": batch_size})
    ).mappings().all()
    out = [dict(r) for r in rows]
    await session.commit()
    return out


async def _alert_dead_rows(rows: list[dict]) -> None:
    """reaper가 dead로 확정한 행 경보 — **commit 이후**. cancelled는 정상 만료라 경보 대상이 아니다."""
    for r in rows:
        if r.get("state") == "dead":
            await notify_dead_fields(
                job_id=r["id"], queue=r["queue"], job_type=r["job_type"],
                attempt=r["attempt"], error_code=r.get("last_error_code") or "unknown",
            )


async def reap_queue(
    session: AsyncSession, queue: str, *, batch_size: int | None = None
) -> dict[str, int]:
    """한 큐 1주기. 반환 = 단계별 처리 행수(관측용)."""
    n = settings.job_reaper_batch_size if batch_size is None else batch_size
    terminal_running = await _reap_phase(session, _REAP_TERMINAL_RUNNING_SQL, queue, n)
    await _alert_dead_rows(terminal_running)
    requeued = await _reap_phase(session, _REAP_RETRYABLE_RUNNING_SQL, queue, n)
    terminal_ready = await _reap_phase(session, _REAP_TERMINAL_READY_SQL, queue, n)
    await _alert_dead_rows(terminal_ready)
    return {
        "terminal_running": len(terminal_running),
        "requeued": len(requeued),
        "terminal_ready": len(terminal_ready),
    }


# ─────────────────────────────────────────────────────────────
# dead 경보 — PII 없는 구조화 로그 + Slack best-effort. 실패해도 절대 예외를 올리지 않는다.
# ─────────────────────────────────────────────────────────────
async def notify_dead_fields(
    *, job_id: Any, queue: str, job_type: str, attempt: int, error_code: str
) -> None:
    """payload·user_id는 싣지 않는다(PII). 놓친 경보는 /health/queues의 dead count가 보완한다."""
    _log.error(
        "잡 dead — job_id=%s queue=%s job_type=%s attempt=%s error_code=%s",
        job_id, queue, job_type, attempt, error_code,
    )
    from app.services.memory.summary_recovery import grouped_failure
    if queue == QUEUE_CONTENT and grouped_failure(job_type, error_code):
        # The existing monitoring tick verifies replacement source coverage,
        # waits 15 minutes, then reports only unresolved summary incidents.
        # Preserve this terminal row and log; never silently replay it.
        return
    try:
        await slack_notify.alert(
            f"☠️ [잡 dead] queue={queue} job_type={job_type} "
            f"attempt={attempt} error={error_code} job_id={job_id}",
            # 같은 (queue, job_type, error_code)는 alert_dedup_window_sec 동안 억제(스톰 방지)
            dedup_key=f"job_dead:{queue}:{job_type}:{error_code}",
        )
    except Exception as e:  # noqa: BLE001  # 경보 실패가 job 상태를 되돌리면 안 된다(불변식 6)
        _log.warning("잡 dead 경보 전송 실패(무시): %r", e)


async def notify_recovered_fields(
    *, job_id: Any, original_job_id: Any, queue: str, job_type: str, attempt: int
) -> None:
    """죽었던 잡이 되살아나 성공했다는 알림. 실패해도 절대 예외를 올리지 않는다.

    죽음 경보와 짝이다. 한쪽만 있으면 슬랙을 보는 사람이 실제보다 나쁘게 읽는다.
    """
    _log.info(
        "잡 복구 — job_id=%s original=%s queue=%s job_type=%s attempt=%s",
        job_id, original_job_id, queue, job_type, attempt,
    )
    try:
        await slack_notify.alert(
            f"✅ [잡 복구] queue={queue} job_type={job_type} "
            f"attempt={attempt} job_id={job_id} (죽었던 {original_job_id} 대신 성공)",
            dedup_key=f"job_recovered:{queue}:{job_type}",
        )
    except Exception as e:  # noqa: BLE001  # 경보 실패가 job 상태를 되돌리면 안 된다(불변식 6)
        _log.warning("잡 복구 경보 전송 실패(무시): %r", e)


async def notify_dead(job: ClaimedJob, *, error_code: str) -> None:
    await notify_dead_fields(
        job_id=job.id, queue=job.queue, job_type=job.job_type,
        attempt=job.attempt, error_code=error_code,
    )


# ─────────────────────────────────────────────────────────────
# 큐 상태 — /health/queues. dead count 증가·미확인 1건 이상이면 이상 신호로 본다.
# ─────────────────────────────────────────────────────────────
# **이미 풀린 죽음은 세지 않는다.**
#
# 되살리기(`replay_dead`)는 원본을 그대로 두고 새 잡을 만든다. 그래서 되살아나 성공해도
# 원본은 영원히 `dead`로 남고, 세면 계속 쌓인다 — 그러면 진짜 안 풀린 죽음이 그 숫자에 묻힌다.
#
# 사슬 **전체**를 거슬러 본다. 되살린 잡이 또 죽고 그다음 것이 성공하는 일이 있어서
# 한 단계만 보면 놓친다. 성공한 잡에서
# 출발해 `replay_of`를 따라 올라가며 그 위 조상을 전부 풀린 것으로 본다.
#
# 되살린 것도 죽었고 그 뒤가 없으면 그대로 센다 — 그게 진짜 안 풀린 죽음이다.
#
# 약속 정리 dead 중 범위가 이미 닫힌 것(`contract_range_closed` 표시)도 뺀다.
# 공개본: 실제 SQL은 생략했다.
_STATS_SQL = text("[공개본에서는 SQL 본문을 생략함: 되살려 풀린 것을 빼고(WITH RECURSIVE) 큐·상태별 작업 집계]")


async def queue_stats(session: AsyncSession) -> dict[str, dict[str, Any]]:
    """큐별 ready/running/dead count + oldest dead age(초). 잡이 없는 큐도 0으로 항상 포함한다."""
    out: dict[str, dict[str, Any]] = {
        q: {"ready": 0, "running": 0, "dead": 0, "oldest_dead_age_s": None} for q in QUEUES
    }
    rows = (await session.execute(_STATS_SQL)).mappings().all()
    try:
        from app.services.memory import summary_recovery
        recovered = await summary_recovery.resolved_receipt_ids(session)
        if recovered:
            # Keep the original recursive replay-ancestor rule verbatim; apply
            # only the additional exact, verified summary IDs to all age/counts.
            # 공개본: 실제 SQL은 생략했다.
            statement = text("[공개본에서는 SQL 본문을 생략함: 요약 복구로 풀린 죽은 작업까지 빼고 큐·상태별 작업 집계]")
            rows = (await session.execute(statement,
                {"summary_resolved": [uuid.UUID(value) for value in recovered]})).mappings().all()
    except Exception as exc:
        # An unknown recovery never clears a dead incident or another queue.
        _log.warning("summary_recovery_stats_unavailable error_type=%s", type(exc).__name__)
    for r in rows:
        bucket = out.setdefault(  # 미등록 queue 값(구버전 잔재)도 은폐하지 않고 노출
            r["queue"], {"ready": 0, "running": 0, "dead": 0, "oldest_dead_age_s": None}
        )
        bucket[r["state"]] = int(r["n"])
        if r["state"] == "dead" and r["oldest_age_s"] is not None:
            bucket["oldest_dead_age_s"] = int(r["oldest_age_s"])
    return out
