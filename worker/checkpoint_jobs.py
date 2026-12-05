"""대화 요약 checkpoint 잡 핸들러 — `conversation_checkpoint`. content 큐.

잡 플랫폼 계약 위에서 지키는 것(어기면 조용히 깨진다):

1. **도메인 쓰기는 fenced finalize와 같은 트랜잭션**(`JobResult.apply_domain`). lease를 잃었으면
   `jobs.finalize_success`가 apply_domain을 아예 부르지 않으므로 늦게 돌아온 소비자가 옛 요약을
   덮어쓰지 않는다.
2. **LLM 호출 중에는 DB 세션을 쥐지 않는다.** 읽기용 짧은 세션을 먼저 닫고 호출한다.
3. **입력이 그대로인지 확인한 뒤에만 요약한다.** 범위 메시지를 다시 읽어 `source_hash`를 재계산하고
   payload와 다르면 버린다(succeeded + 사유 코드) — 그 사이 앞선 checkpoint가 생겼거나 근거가
   달라진 것이고, 재시도해도 같은 결과다.
4. **Summary는 Fact가 아니다.** 이 파일은 기억 추출·reconcile 잡을 **만들지 않는다**.
   요약을 사실로 되먹이면 근거가 요약으로 오염되고 기억의 evidence 계약이 깨진다.
5. **킬스위치가 off면 아무 일도 하지 않는다** — 이미 큐에 있던 잡도 쓰기 없이 succeeded로 끝낸다.
"""
from __future__ import annotations

from app.services.memory import retention_release

import logging
import hashlib
import json
import re
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.db import get_sessionmaker
from app.services.memory import checkpoint, checkpoint_repo, context_retention
from app.services.quota import usage_ledger
from app.services.common import config_store
from app.services.queue import jobs
from app.services.providers import llm
from app.models.message import SUMMARY_EXCLUDED_MESSAGE_KINDS
from app.services.queue.jobs import ClaimedJob
from worker import consumer
from worker.consumer import JobCancelled, JobDeferred, JobFatal, JobResult, JobRetry

_log = logging.getLogger("moly-worker")

# finalize 사유 코드(계약) — 대시보드/쿼리가 이 값을 본다.
RESULT_OK = "ok"
RESULT_DISABLED = "checkpoint_disabled"
RESULT_ALREADY_CHECKPOINTED = "already_checkpointed"
RESULT_SOURCE_CHANGED = "source_changed"
# 잡을 만든 뒤 "잊어줘"가 실행됐다 — 그 대화를 다시 요약해 넣으면 안 된다(재시도해도 영원히 stale).
RESULT_STALE_GENERATION = "stale_generation"
_PUBLISH_HINT_TYPES = ("mem0_ingest", "mem0_consolidate", "contract_compile", "conversation_checkpoint")

# Only pure dependency deferrals are accelerated. A later real error leaves
# result_code unchanged, so last_error_code must also be empty.
# 공개본: 실제 SQL은 생략했다.
_READY_PUBLISHERS = text("[공개본에서는 SQL 본문을 생략함: 깨울 수 있는 대기 요약 게시 작업 조회]")
# 공개본: 실제 SQL은 생략했다.
_WAKE_READY_PUBLISHER = text("[공개본에서는 SQL 본문을 생략함: 대기 요약 게시 작업을 SKIP LOCKED로 잠가 바로 실행되게 당기기]")


async def wake_ready_publisher(session, *, job_id, user_id, payload: dict,
                              event_epoch: int, event_generation: int | None = None) -> bool:
    """Wake one verified pure dependency wait; caller commits. No artifact is published."""
    if payload.get("retention_preparation_id") != (str(retention_release.preparation_id())
            if retention_release.preparation_id() is not None else None):
        return False
    if (type(event_epoch) is not int or event_epoch<0
            or (event_generation is not None and (type(event_generation) is not int or event_generation<0))
            or not isinstance(payload, dict)):
        return False
    try:
        req = _parse(SimpleNamespace(user_id=user_id, payload=payload))
    except JobFatal:
        return False
    if (payload.get("mode") != "publish_retention"
            or req.version != checkpoint.RETENTION_SUMMARIZER_VERSION
            or payload.get("privacy_epoch") != event_epoch
            or (event_generation is not None and req.memory_generation != event_generation)):
        return False
    # Incomplete reads never acquire a job row lock. Concurrent completing
    # dependencies can run their own hint without being held behind this check.
    if not await context_retention.processing_complete(session, user_id=user_id,
            generation=req.memory_generation, through_id=req.through_message_id):
        return False
    # Acquire metadata locks before the final SKIP LOCKED job update. Privacy
    # contention is a skipped hint, not a new retry or a compatibility missing row.
    if (not await context_retention.enabled_now(session, lock=True)
            or not await context_retention.adopted_user(session, user_id=user_id, lock=True)
            or not await context_retention.privacy_epoch_matches(session, user_id=user_id,
                privacy_epoch=event_epoch, lock=True)):
        return False
    row = (await retention_release.execute(session, _WAKE_READY_PUBLISHER, {
        "job_id": job_id, "user_id": user_id,
        "payload": json.dumps(payload, sort_keys=True, separators=(",", ":")),
        "event_epoch": event_epoch, "event_generation": event_generation,
    })).first()
    return row is not None


async def _checkpoint_post_attempt(event: ClaimedJob) -> None:
    """A stale actor is only a hint: current publisher proof/generation remains authoritative."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    epoch, generation = payload.get("privacy_epoch"), payload.get("memory_generation")
    if (event.job_type not in _PUBLISH_HINT_TYPES or event.user_id is None
            or type(epoch) is not int or epoch<0
            or ("memory_generation" in payload and (type(generation) is not int or generation<0))):
        return
    params = {"user_id": event.user_id, "event_epoch": epoch, "event_generation": generation}
    async with get_sessionmaker()() as session:
        candidates = (await retention_release.execute(session, _READY_PUBLISHERS, params)).all()
    for job_id, candidate_payload in candidates:
        async with get_sessionmaker()() as session:
            if await wake_ready_publisher(session, job_id=job_id, user_id=event.user_id,
                    payload=candidate_payload, event_epoch=epoch, event_generation=generation):
                await session.commit()


def _packing_version(payload: dict) -> str | None:
    version = payload.get("packing_version")
    if version is not None and version not in checkpoint.PACKING_VERSIONS:
        raise JobFatal("checkpoint_packing_version")
    if version is not None:
        cap = payload.get("packing_chunk_cap")
        remaining = payload.get("model_attempts_remaining")
        if cap is not None and (type(cap) is not int or cap < 1):
            raise JobFatal("checkpoint_packing_cap")
        if "model_attempts_remaining" in payload and (type(remaining) is not int or remaining < 0):
            raise JobFatal("checkpoint_packing_attempts")
    return version


async def _persist_packing_control(job, before: dict, after: dict) -> None:
    """Persist only call reservation/control metadata under the original running lease."""
    keys = {"packing_chunk_cap", "model_attempts_remaining"}
    if ({key: value for key, value in before.items() if key not in keys}
            != {key: value for key, value in after.items() if key not in keys}
            or _packing_version(after) is None):
        raise JobFatal("checkpoint_packing_control_invalid")
    async with get_sessionmaker()() as session:
        req = _parse(job)
        if not await _writable_privacy_epoch(session, req, before):
            raise JobCancelled("checkpoint_privacy_changed")
        if not await checkpoint_repo.compat_binding_matches(session, user_id=req.user_id,
                generation=req.memory_generation, binding=req.baseline_binding):
            raise JobCancelled("checkpoint_baseline_changed")
        # 공개본: 실제 SQL은 생략했다.
        row = (await session.execute(text("[공개본에서는 SQL 본문을 생략함: 임대 토큰이 일치하는 실행 중 요약 작업의 payload 갱신]"), {...})).first()
        if row is None:
            raise JobCancelled("checkpoint_packing_snapshot_changed")
        await session.commit()


_EMPTY_DELTA_REASON = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _empty_delta_pages(payload: dict) -> list[dict]:
    """넘긴 쪽 기록(시작 위치·이유 코드만). 형식이 틀리면 재시도해도 같으므로 즉시 dead."""
    pages = payload.get("empty_delta_pages")
    if pages is None:
        return []
    if (not isinstance(pages, list) or not pages or len(pages) > 4096
            or any(not isinstance(page, dict) or set(page) != {"start_chunk", "reason"}
                   or type(page["start_chunk"]) is not int or page["start_chunk"] < 0
                   or not isinstance(page["reason"], str)
                   or not _EMPTY_DELTA_REASON.fullmatch(page["reason"]) for page in pages)):
        raise JobFatal("invalid_payload")
    starts = [page["start_chunk"] for page in pages]
    if any(later <= earlier for earlier, later in zip(starts, starts[1:])):  # 한 쪽은 한 번만, 앞에서 뒤로
        raise JobFatal("invalid_payload")
    return [dict(page) for page in pages]


def _packing_dedup(payload: dict) -> str:
    version = _packing_version(payload)
    if version is None:
        return ""
    return f":{version}:{payload.get('progress_next_chunk', 0)}:{payload.get('packing_chunk_cap', 'auto')}"


def _redo_dedup(payload: dict) -> str:
    """dead 뒤 다시 만든 요약(payload `redo_of`)의 후속 작업 키를 죽은 작업의 키와 구분한다.

    같은 계획(source_hash)이라 붙이지 않으면 죽은 작업이 이미 만든 다음 쪽·게시 키와 겹쳐
    조용히 끊긴다.
    """
    redo_of = payload.get("redo_of")
    return f":redo:{redo_of}" if isinstance(redo_of, str) and redo_of else ""


@dataclass(frozen=True, slots=True)
class _Request:
    """잡 payload에서 꺼낸 요약 요청. 여기까지 왔으면 형식은 이미 검증됐다."""

    user_id: uuid.UUID
    through_message_id: int
    source_message_ids: tuple[int, ...]
    source_hash: str
    version: str
    previous_id: str | None
    previous_through_message_id: int | None
    memory_generation: int
    baseline_binding: dict | None = None


def _int_field(payload: dict, key: str) -> int:
    value = payload.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise JobFatal("invalid_payload")
    return value


def _generation_field(payload: dict) -> int:
    """payload의 memory_generation. **0이 정상값**이라 _int_field(양수 강제)를 쓸 수 없다."""
    value = payload.get("memory_generation")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise JobFatal("invalid_payload")
    return value


def _parse(job: ClaimedJob) -> _Request:
    """payload 검증 — 어기면 재시도해도 같으므로 즉시 dead."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    if payload.get("reason") not in {None, "input_pressure"}:
        raise JobFatal("invalid_payload")
    if payload.get("schema_version") != checkpoint.SCHEMA_VERSION:
        raise JobFatal("unsupported_payload_schema")
    if job.user_id is None:
        raise JobFatal("invalid_payload")
    raw_ids = payload.get("source_message_ids")
    if not isinstance(raw_ids, list) or not raw_ids:
        raise JobFatal("invalid_payload")
    ids: set[int] = set()
    for raw in raw_ids:
        if isinstance(raw, bool) or not isinstance(raw, int) or raw <= 0 or raw in ids:
            raise JobFatal("invalid_payload")
        ids.add(raw)
    source_hash = payload.get("source_hash")
    version = payload.get("summarizer_version")
    if not isinstance(source_hash, str) or not source_hash:
        raise JobFatal("invalid_payload")
    if not isinstance(version, str) or not version:
        raise JobFatal("invalid_payload")
    prev_id = payload.get("previous_checkpoint_id")
    if prev_id is not None and not isinstance(prev_id, str):
        raise JobFatal("invalid_payload")
    prev_through = payload.get("previous_through_message_id")
    if prev_through is not None and (
        isinstance(prev_through, bool) or not isinstance(prev_through, int)
    ):
        raise JobFatal("invalid_payload")
    baseline = payload.get("baseline_binding")
    if baseline is not None and (not isinstance(baseline, dict)
            or version != checkpoint.RETENTION_SUMMARIZER_VERSION
            or type(baseline.get("source_after")) is not int or baseline["source_after"] < 0
            or type(baseline.get("generation")) is not int
            or baseline["generation"] != _generation_field(payload)
            or baseline.get("privacy_epoch") != payload.get("privacy_epoch")
            or any(identity <= baseline["source_after"] for identity in ids)):
        raise JobFatal("invalid_baseline_binding")
    return _Request(
        user_id=job.user_id,
        through_message_id=_int_field(payload, "through_message_id"),
        source_message_ids=tuple(sorted(ids)),
        source_hash=source_hash,
        version=version,
        previous_id=prev_id,
        previous_through_message_id=prev_through,
        memory_generation=_generation_field(payload),
        baseline_binding=baseline,
    )


def _chain_matches(previous: checkpoint.Checkpoint | None, req: _Request) -> bool:
    """지금 DB의 최신 checkpoint가 이 잡이 전제한 이전 마디와 같은가.

    다르면(그 사이 다른 checkpoint가 들어왔다) 이 잡의 `source_hash`는 더 이상 성립하지 않는다.
    """
    return (str(previous.id) if previous is not None else None) == req.previous_id


async def _generation_matches(session: AsyncSession, req: _Request) -> bool:
    """잡을 만든 시점과 지금의 기억 세대가 같은가. 다르면 그 사이에 forget이 있었다.

    **이른 종료용이다** — LLM을 괜히 부르지 않으려는 것이고, 최종 방어는 `checkpoint_repo.insert`가
    같은 문장 안에서 하는 세대 검사다(읽고 나서 쓰는 사이의 경합을 잠금 없이 없앤다).
    """
    current = await checkpoint_repo.read_memory_generation(session, req.user_id)
    if current == req.memory_generation:
        return True
    _log.info(
        "요약 잡 stale — user=%s payload_gen=%d current_gen=%d(그 사이 forget)",
        req.user_id, req.memory_generation, current,
    )
    return False


async def _still_applicable(
    session: AsyncSession, req: _Request
) -> tuple[bool, checkpoint.Checkpoint | None]:
    """fenced finalize 트랜잭션 안에서 하는 마지막 확인(최신 checkpoint를 fresh read).

    어긋나면 조용히 건너뛴다 — 여기서 예외를 던지면 finalize가 통째로 롤백돼 lease 만료까지 잡이
    running으로 남는다.
    """
    # 세대부터 본다. LLM 구간(DB 커넥션 0)에서 forget이 끼면 checkpoint가 전량 지워져
    # previous=None이 되는데, 그 상태가 "첫 요약"과 구분이 안 돼 체인 검사만으로는 통과한다.
    if not await _generation_matches(session, req):
        return False, None
    if req.version == checkpoint.RETENTION_SUMMARIZER_VERSION and not await checkpoint_repo.compat_binding_matches(
            session, user_id=req.user_id, generation=req.memory_generation, binding=req.baseline_binding):
        return False, None
    previous = (await checkpoint_repo.load_latest(session, req.user_id, retention_enabled=True)
                if req.version == checkpoint.RETENTION_SUMMARIZER_VERSION
                else await checkpoint_repo.load_latest(session, req.user_id))
    if previous is not None and previous.through_message_id >= req.through_message_id:
        return False, previous
    if not _chain_matches(previous, req):
        return False, previous
    return True, previous


async def _load_sources(
    session: AsyncSession, req: _Request, previous: checkpoint.Checkpoint | None
) -> list[checkpoint.SourceMessage]:
    """요약 대상 구간을 DB에서 다시 읽는다 — payload의 목록을 그대로 믿지 않는다.

    **하한은 이전 checkpoint가 아니라 payload가 지목한 첫 메시지**다. producer가 넘기는 세그먼트는
    `messages` 전체가 아니라 **앵커 이후**라서, 앵커 리셋을 겪은 유저에겐 앵커 이전 이력이 DB에 그대로
    남아 있다. 하한을 `(이전 checkpoint or 0)`으로 잡으면 그 옛 메시지까지 읽혀 목록이 어긋나고,
    checkpoint가 0건인 유저는 **영원히** `source_changed`로만 끝난다(체인이 시작되지 않는다).

    하한을 payload에서 받아도 신뢰 문제는 없다 — 읽어온 목록으로 `source_hash`를 다시 계산해
    payload와 대조하고, 그 해시에는 이전 checkpoint의 `(id, source_hash)`가 물려 있다. 즉 하한을
    조작해도 유효한 요약으로 성립시킬 수 없다.

    payload id 목록과 다르면(메시지가 지워졌거나 사이에 새 행이 끼었다) 빈 목록을 돌려 호출측이
    `source_changed`로 끝내게 한다.
    """
    from_id = req.source_message_ids[0]
    if req.baseline_binding is not None:
        after = previous.through_message_id if previous is not None else req.baseline_binding["source_after"]
        if from_id <= after:
            return []
    else:
        after = from_id - 1
    if previous is not None and from_id <= previous.through_message_id:
        # 이전 checkpoint가 이미 덮은 구간과 겹친다 = 같은 대화를 두 번 요약하게 된다.
        return []
    range_options = ({"include_excluded": True}
                     if req.version == checkpoint.RETENTION_SUMMARIZER_VERSION else {})
    messages = await checkpoint_repo.load_range(
        session,
        req.user_id,
        after_id=after,
        through_id=req.through_message_id,
        max_rows=len(req.source_message_ids) + 1,  # +1 = 초과분(사이에 낀 새 행) 탐지용
        **range_options,
    )
    if tuple(sorted(m.id for m in messages)) != req.source_message_ids:
        return []
    return messages


async def _wake_ingest_dependency(req: _Request) -> None:
    """No checkpoint finalize/job lock or original read transaction is held."""
    try:
        async with get_sessionmaker()() as session:
            await checkpoint_repo.wake_checkpoint_ingest(
                session, user_id=req.user_id, generation=req.memory_generation,
                through_id=req.through_message_id,
            )
            await session.commit()
    except Exception as exc:
        # Keep the durable target and dependency deferral. A transient wake
        # failure must not spend the checkpoint's actual model retry budget.
        _log.warning("checkpoint_dependency_wake_failed error=%s", type(exc).__name__)


def _completed_binding(req: _Request, payload: dict) -> str:
    fixed = {"user_id": str(req.user_id), "generation": req.memory_generation,
             "through": req.through_message_id, "ids": list(req.source_message_ids),
             "source_hash": req.source_hash, "parent": req.previous_id,
             "parent_through": req.previous_through_message_id,
             "version": req.version, "schema_version": payload.get("schema_version"),
             "reason": payload.get("reason"),
             "privacy_epoch": payload.get("privacy_epoch"),
             "proof": payload.get("completed_proof")}
    if req.baseline_binding is not None:
        fixed["baseline_binding"] = req.baseline_binding
    if _packing_version(payload) is not None:
        fixed["packing_version"] = payload["packing_version"]
        fixed["packing_chunk_cap"] = payload.get("packing_chunk_cap")
    return hashlib.sha256(json.dumps(fixed, sort_keys=True, ensure_ascii=False,
                                    separators=(",", ":")).encode()).hexdigest()


def _validate_completed(req, payload, sources, previous, language):
    if payload.get("completed_binding") != _completed_binding(req, payload):
        raise checkpoint.CheckpointError("progress_completed_binding")
    if req.baseline_binding != payload.get("baseline_binding"):
        raise checkpoint.CheckpointError("compat_baseline_changed")
    checkpoint_repo.validate_compat_state(payload.get("completed_state"), req.baseline_binding)
    allowed = [message for message in sources if message.kind not in SUMMARY_EXCLUDED_MESSAGE_KINDS]
    return checkpoint.validate_completed_progress(messages=allowed, previous=previous,
        language=language, state=payload.get("completed_state"), proof=payload.get("completed_proof"),
        **({"packing_version": payload["packing_version"],
            "packing_chunk_cap": payload.get("packing_chunk_cap"),
            "page_proof": payload.get("completed_page_proof"),
            "previous_state": payload.get("completed_previous_state"),
            "start_chunk": payload.get("completed_start_chunk", 0)} if _packing_version(payload) else {}))


def publish_wait_delay_s(attempt: int) -> float:
    """요약 게시가 사실·선호 처리 완료를 기다릴 때 다음 확인까지의 간격(초).

    포기하지 않는다(대기는 실패 시도 횟수를 쓰지 않는다). 처음 120번은 5초(약 10분),
    170번까지는 60초(약 50분), 그 뒤로는 5분마다 확인한다. 선행 작업이 끝나면 깨우기 신호가
    먼저 당겨 주므로, 막힌 원인이 풀리면 늦어도 5분 안에 게시된다.
    """
    if attempt <= 120:
        return 5.0
    if attempt <= 170:
        return 60.0
    return 300.0


class _PrivacyLockBusy(JobDeferred):
    """Roll finalize back: the same durable job survives a temporary barrier lock."""

    def __init__(self, reason="checkpoint_privacy_busy"):
        super().__init__(reason, delay_s=5)


# 공개본: 실제 SQL은 생략했다.
_STORE_COMPLETED_PARENT = text("[공개본에서는 SQL 본문을 생략함: 끝난 부모 요약 작업에 결과 payload 저장(조건부 UPDATE)]")


async def _store_completed_parent(session, job, payload) -> bool:
    """Called only inside fenced apply; preserve existing expiry/redaction policy.

    Even if disabled after its model call, an already computed, revalidated final
    draft may replace this same parent's payload. It creates no job or publication.
    """
    row = (await session.execute(_STORE_COMPLETED_PARENT, {...})).first()
    return row is not None


async def _writable_privacy_epoch(session, req, payload) -> bool:
    if await context_retention.privacy_epoch_matches(session, user_id=req.user_id,
            privacy_epoch=payload.get("privacy_epoch"), lock=True):
        return True
    if await context_retention.privacy_epoch_matches(session, user_id=req.user_id,
            privacy_epoch=payload.get("privacy_epoch")):
        # Never enqueue a new artifact without the barrier lock. finalize rolls
        # back and lease recovery retries the original job with its same draft.
        raise _PrivacyLockBusy("checkpoint_privacy_busy")
    return False  # actual deletion/epoch change: discard, never rebind.


async def _handle_retention_publish(job: ClaimedJob) -> JobResult:
    """A durable completed draft waits here without repeating a single model call."""
    req, payload = _parse(job), job.payload
    if req.version != checkpoint.RETENTION_SUMMARIZER_VERSION:
        raise JobFatal("invalid_payload")
    async with get_sessionmaker()() as session:
        if (not await context_retention.enabled_now(session)
                or not await context_retention.adopted_user(session, user_id=req.user_id)):
            return JobResult(result_code=RESULT_DISABLED)
        if not await context_retention.privacy_epoch_matches(session, user_id=req.user_id,
                privacy_epoch=payload.get("privacy_epoch")):
            raise JobCancelled("checkpoint_privacy_changed")
        applicable, previous = await _still_applicable(session, req)
        if not applicable:
            return JobResult(result_code=RESULT_SOURCE_CHANGED)
        user = await checkpoint_repo.load_user_state(session, req.user_id)
        if user is None:
            raise JobCancelled("user_deleted")
        _, language = user
        sources = await _load_sources(session, req, previous)
        if not sources or checkpoint.source_hash(previous=previous, messages=sources,
                version=req.version, preparation_id=retention_release.preparation_id(),
                baseline_binding=req.baseline_binding) != req.source_hash:
            return JobResult(result_code=RESULT_SOURCE_CHANGED)
        skipped_pages = _empty_delta_pages(payload)
        try:
            summary = _validate_completed(req, payload, sources, previous, language)
            await context_retention.validate_progress_sources(session, user_id=req.user_id,
                state=payload["completed_state"])
        except (checkpoint.CheckpointError, context_retention.RetentionError) as exc:
            raise JobFatal("checkpoint_completed_proof_invalid") from exc
        total = (payload.get("completed_proof") or {}).get("total_chunks")
        if skipped_pages and (type(total) is not int or skipped_pages[-1]["start_chunk"] >= total):
            raise JobFatal("invalid_payload")  # 넘긴 쪽은 검증된 완성 계획 안에 있어야 한다
        if not await context_retention.processing_complete(session, user_id=req.user_id,
                generation=req.memory_generation, through_id=req.through_message_id):
            await context_retention.enqueue_contract_processing(session, user_id=req.user_id,
                generation=req.memory_generation, through_id=req.through_message_id)
            await session.commit()
            await _wake_ingest_dependency(req)
            raise JobDeferred("checkpoint_source_processing_pending",
                              delay_s=publish_wait_delay_s(job.attempt))
        index = await checkpoint_repo.count(session, req.user_id, retention_enabled=True) + 1

    async def _apply(session):
        if (not await context_retention.enabled_now(session, lock=True)
                or not await context_retention.adopted_user(session, user_id=req.user_id, lock=True)):
            return
        if not await _writable_privacy_epoch(session, req, payload):
            return
        applicable, fresh_parent = await _still_applicable(session, req)
        if not applicable:
            return
        current = await _load_sources(session, req, fresh_parent)
        if not current or checkpoint.source_hash(previous=fresh_parent, messages=current,
                version=req.version, preparation_id=retention_release.preparation_id(),
                baseline_binding=req.baseline_binding) != req.source_hash:
            return
        _validate_completed(req, payload, current, fresh_parent, language)
        await context_retention.validate_progress_sources(session, user_id=req.user_id,
            state=payload["completed_state"])
        if not await context_retention.processing_complete(session, user_id=req.user_id,
                generation=req.memory_generation, through_id=req.through_message_id):
            # The handler's earlier true result can regress. Persist the SAME
            # draft under the finalize lease fence instead of silently losing it.
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=req.user_id,
                dedup_key=f"checkpoint-publish-wait:{job.id}", payload=payload,
                available_at=datetime.now(timezone.utc) + timedelta(seconds=5),
                max_attempts=max(1, job.max_attempts - job.attempt + 1))
            return
        inserted = await checkpoint_repo.insert(session, user_id=req.user_id,
            through_message_id=req.through_message_id, summary=summary, source_hash=req.source_hash,
            expected_generation=req.memory_generation, version=req.version,
            state_json=payload["completed_state"], validation_json={
                "source_message_ids": list(req.source_message_ids), "processing_complete": True,
                "policy_excluded_ids": [m.id for m in current if m.kind in SUMMARY_EXCLUDED_MESSAGE_KINDS],
                "completed_proof": payload["completed_proof"],
                "completed_binding": payload["completed_binding"],
                "privacy_epoch": payload["privacy_epoch"],
                # 출력을 버리고 "바뀐 것 없음"으로 넘긴 쪽. 정상 요약과 구분하는 기록이다.
                **({"empty_delta_pages": skipped_pages} if skipped_pages else {}),
                **({"baseline_binding": req.baseline_binding} if req.baseline_binding is not None else {}),
            }, previous_id=fresh_parent.id if fresh_parent else None,
            coverage_from=req.source_message_ids[0])
        if inserted is None:
            return
        await checkpoint_repo.clear_completed_pressure(session, user_id=req.user_id,
            generation=req.memory_generation, through_id=req.through_message_id)
        if index % max(int(settings.context_checkpoint_reverify_every), 1) == 0:
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=req.user_id,
                dedup_key=f"checkpoint-reverify:{req.user_id}:{req.memory_generation}:{inserted}:0",
                payload={"mode": "reverify", "schema_version": checkpoint.SCHEMA_VERSION,
                    "summarizer_version": checkpoint.RETENTION_SUMMARIZER_VERSION,
                    "memory_generation": req.memory_generation, "checkpoint_id": str(inserted),
                    "through_message_id": req.through_message_id,
                    "after_message_id": req.baseline_binding["source_after"] if req.baseline_binding else 0,
                    **({"baseline_binding": req.baseline_binding} if req.baseline_binding is not None else {}),
                    "privacy_epoch": payload["privacy_epoch"], "manifests": []}, max_attempts=2)
        else:
            await checkpoint_repo.reserve_remaining_pressure(session, user_id=req.user_id,
                generation=req.memory_generation, published_through_id=req.through_message_id,
                privacy_epoch=payload["privacy_epoch"])

    return JobResult(result_code=RESULT_OK, apply_domain=_apply)


async def handle_checkpoint(job: ClaimedJob) -> JobResult:
    if (retention_release.binding() is not None
            and (job.payload or {}).get("summarizer_version") != checkpoint.RETENTION_SUMMARIZER_VERSION):
        raise JobFatal("preparation_requires_retention_checkpoint")
    packing = _packing_version(job.payload or {})
    if (job.payload or {}).get("mode") == "reverify":
        if packing is not None:
            raise JobFatal("checkpoint_packing_mode")
        return await _handle_retention_reverify(job)
    if (job.payload or {}).get("mode") == "publish_retention":
        return await _handle_retention_publish(job)
    payload_version = (job.payload or {}).get("summarizer_version")
    if not settings.context_checkpoint_enabled and payload_version != checkpoint.RETENTION_SUMMARIZER_VERSION:
        return JobResult(result_code=RESULT_DISABLED)
    req = _parse(job)
    if packing is not None and req.version != checkpoint.RETENTION_SUMMARIZER_VERSION:
        raise JobFatal("checkpoint_packing_mode")

    async with get_sessionmaker()() as session:
        retention = req.version == checkpoint.RETENTION_SUMMARIZER_VERSION
        if retention:
            raw = await config_store.get_config_values(session, ["context_retention_v2_enabled"])
            if (not await context_retention.enabled_now(session) if retention_release.binding() is not None
                    else raw.get("context_retention_v2_enabled", settings.context_retention_v2_enabled) is not True):
                return JobResult(result_code=RESULT_DISABLED)
            if not await context_retention.adopted_user(session, user_id=req.user_id):
                return JobResult(result_code=RESULT_DISABLED)
            if not await context_retention.privacy_epoch_matches(session, user_id=req.user_id,
                    privacy_epoch=(job.payload or {}).get("privacy_epoch")):
                raise JobCancelled("checkpoint_privacy_changed")
        state = await checkpoint_repo.load_user_state(session, req.user_id)
        if state is None:  # 탈퇴 — 처리 의미가 사라졌다(경보 대상 아님)
            raise JobCancelled("user_deleted")
        nickname, language = state

        # 세대부터 본다. 잡을 만든 뒤 forget이 실행됐으면 그 대화는 다시 요약하면 안 된다.
        # forget이 checkpoint를 전량 지운 직후라 previous=None이 되어, 체인 검사만으로는
        # "첫 요약"으로 보이고 그냥 통과한다 — 잊어달라고 한 대화가 요약으로 되살아난다.
        if not await _generation_matches(session, req):
            return JobResult(result_code=RESULT_STALE_GENERATION)

        applicable, previous = await _still_applicable(session, req)
        if not applicable:
            return JobResult(
                result_code=(
                    RESULT_ALREADY_CHECKPOINTED
                    if previous is not None
                    and previous.through_message_id >= req.through_message_id
                    else RESULT_SOURCE_CHANGED
                )
            )

        messages = await _load_sources(session, req, previous)
        if not messages:
            return JobResult(result_code=RESULT_SOURCE_CHANGED)
        if checkpoint.source_hash(
            previous=previous, messages=messages, version=req.version,
         preparation_id=retention_release.preparation_id(),
                baseline_binding=req.baseline_binding) != req.source_hash:
            # 같은 id 목록이라도 본문이 바뀌었다 = 이 요약의 전제가 깨졌다.
            return JobResult(result_code=RESULT_SOURCE_CHANGED)

        if retention and not await context_retention.processing_complete(
            session, user_id=req.user_id, generation=req.memory_generation,
            through_id=req.through_message_id,
        ):
            await context_retention.enqueue_contract_processing(session, user_id=req.user_id,
                generation=req.memory_generation, through_id=req.through_message_id)
            await session.commit()
            await _wake_ingest_dependency(req)
            # Facts/contracts and unpublished summary pages are independent. Only
            # publication waits for all three to have validated this exact range.

        # 잊어줘가 닫은 메시지 검사는 없다 — 대화형 망각 기능이 없어 닫히는 구간이 없다.

        # 몇 번째 checkpoint인가 — 매 N번째는 이전 요약 대신 원본으로 다시 요약해 누적 왜곡을 잰다.
        #
        # 재검증이 읽는 범위는 **그 유저의 경계까지 전체 이력**(`(0, through]`)이다. 체인이 실제로
        # 덮은 구간은 첫 checkpoint의 하한부터인데 그 하한을 따로 보관하지 않으므로, 모자란 쪽이
        # 아니라 **넘치는 쪽**(superset)을 택했다 — 앵커 이전 이력이 더 들어올 뿐 체인이 갖고 있던
        # 내용을 잃지 않는다. 반대로 "이번 구간 원본만"으로 좁히면 매 N번째마다 그 앞 이야기가
        # 통째로 사라진다(캐피가 10번에 한 번씩 기억을 잃는다).
        index = ((await checkpoint_repo.count(session, req.user_id, retention_enabled=True))
                 if retention else (await checkpoint_repo.count(session, req.user_id))) + 1
        every = max(int(settings.context_checkpoint_reverify_every), 1)
        # 재검증은 **검증할 체인이 있을 때만** 의미가 있다. previous가 없는 첫 요약에서 켜면
        # 원본이 비어 빈 입력으로 요약을 시도하고 잡이 재시도 끝에 dead가 된다
        # (기본값 10에선 index%10==0과 previous=None이 양립 불가라 안 드러나지만,
        #  reverify_every=1로 두는 순간 첫 요약부터 막힌다).
        reverify = index % every == 0 and previous is not None and not retention
        originals: list[checkpoint.SourceMessage] = []
        if reverify:
            cap = int(settings.context_checkpoint_reverify_max_messages)
            originals = await checkpoint_repo.load_range(
                session, req.user_id, after_id=None, through_id=req.through_message_id,
                max_rows=cap + 1,
            )
            if len(originals) > cap:
                # 상한을 넘으면 **앞부분이** 잘린다(ORDER BY id ASC LIMIT) — 부분 이력을 전체인 양
                # 요약하지 않고 체인으로 간다.
                _log.info(
                    "요약 재검증 생략(원본 %d건 > 상한 %d) — 체인 요약으로 진행", len(originals), cap
                )
                reverify, originals = False, []

    # ── 여기서부터 DB 커넥션 0 (LLM 구간) ──
    inputs = originals if reverify else messages
    if retention:
        inputs = [message for message in inputs if message.kind not in SUMMARY_EXCLUDED_MESSAGE_KINDS]
    previous_summary = None if reverify or previous is None else previous.summary
    state_json = None
    call = None
    continuation = None
    packed_result = None
    output_fallback = False
    fallback_billable = 0
    control_payload = dict(job.payload or {})
    available_before_call = None
    starting_state = None
    if packing:
        try:
            starting_state = context_retention.validate_state(
                control_payload.get("progress_state", previous.state_json if previous else None))
        except context_retention.RetentionError as exc:
            raise JobFatal("checkpoint_packing_state") from exc

    async def before_call():
        nonlocal control_payload, available_before_call
        if available_before_call is not None:
            raise JobFatal("checkpoint_packing_multiple_calls")
        physical_remaining = max(0, job.max_attempts - job.attempt + 1)
        available_before_call = min(
            control_payload.get("model_attempts_remaining", physical_remaining), physical_remaining)
        if available_before_call <= 0:
            raise JobFatal("checkpoint_packing_attempts_exhausted")
        updated = {**control_payload, "model_attempts_remaining": available_before_call - 1}
        await _persist_packing_control(job, control_payload, updated)
        control_payload = updated

    empty_delta_reasons: list[str] = []
    skipped_pages = _empty_delta_pages(control_payload) if packing else []

    def allow_empty_delta(reason: str) -> bool:
        # 이 쪽의 마지막 재시도(before_call이 계산한 이 쪽의 남은 모델 호출 1)에서만 출력을 버리고 넘긴다.
        # 다음 쪽 작업은 실패 예산을 새로 받지 않고, 이번 쪽이 성공한 호출 직전의 남은 횟수
        # (available_before_call)를 물려받는다(아래 다음 쪽 예약). 그래서 앞쪽이 재시도를 쓰면 뒤쪽은
        # 줄어든 횟수로 시작하고, 남은 횟수가 1인 쪽은 첫 출력 실패에서 넘어간다. 남은 횟수가 1보다 크면
        # 재시도해 다른 표본을 받는다(일반 입력의 호출 실패는 약 7%).
        if available_before_call != 1:
            return False
        empty_delta_reasons.append(reason)
        return True

    try:
        if retention and not inputs:
            state_json = context_retention.validate_state(previous.state_json if previous else None)
            summary = context_retention.render_state(state_json)
        elif retention:
            progress_result = await checkpoint.summarize_progress(
                messages=inputs, previous=previous, language=language, nickname=nickname,
                continuation_state=(job.payload or {}).get("progress_state"),
                start_chunk=(job.payload or {}).get("progress_next_chunk", 0),
                continuation_manifest=(job.payload or {}).get("progress_manifest"),
                max_batches=1,
                **({"packing_version": packing,
                    "packing_chunk_cap": control_payload.get("packing_chunk_cap"),
                    "continuation_proof": control_payload.get("progress_page_proof"),
                    "before_call": before_call,
                    "empty_delta_fallback": allow_empty_delta} if packing else {}),
                ledger=usage_ledger.LedgerContext(lane=usage_ledger.LANE_BACKGROUND,
                    purpose="context_summary", user_id=job.user_id, job_id=job.id, attempt=job.attempt),
            )
            summary, state_json, call = progress_result
            if packing:
                packed_result = progress_result
                if (packed_result.before_state != starting_state
                        or packed_result.page_start != control_payload.get("progress_next_chunk", 0)):
                    raise checkpoint.CheckpointError("progress_completed_start_state")
        else:
            summary, call = await checkpoint.summarize(
            messages=inputs,
            previous_summary=previous_summary,
            language=language,
            nickname=nickname,
            version=req.version,
            ledger=usage_ledger.LedgerContext(
                lane=usage_ledger.LANE_BACKGROUND, purpose="context_summary",
                user_id=job.user_id, job_id=job.id, attempt=job.attempt,
            ),
            )
    except checkpoint.ProgressContinuation as pending:
        continuation = pending
        state_json, summary = pending.state, ""
    except checkpoint.ExpandedProgressLength as pending:
        if not packing or available_before_call is None:
            raise JobRetry("summary_length") from None
        if (pending.start_chunk != control_payload.get("progress_next_chunk", 0)
                or pending.before_state != starting_state or pending.consumed_atoms <= 1):
            raise JobRetry("summary_packing_length_snapshot") from None
        updated = {**control_payload, "packing_chunk_cap": 1}
        await _persist_packing_control(job, control_payload, updated)
        control_payload = updated
        if control_payload["model_attempts_remaining"] <= 0:
            raise JobFatal("checkpoint_packing_attempts_exhausted") from None
        output_fallback = True
        fallback_billable = pending.billable
        state_json, summary = starting_state, ""
    except (JobCancelled, JobDeferred, JobFatal):
        raise
    except checkpoint.NameLeakError as e:
        # 마스킹 후에도 실명이 남았다 — 저장하지 않고 재시도(다음 샘플은 통과할 수 있다).
        _log.warning("요약 실명 회귀 검사 실패(재시도) — job_id=%s: %s", job.id, e)
        raise JobRetry("summary_name_leak") from e
    except checkpoint.CheckpointError as e:  # 빈 요약 등 — 다음 샘플에 기대고 재시도
        # 오류 문구에는 message id 목록이 섞일 수 있으므로 고정 이유 코드만 남긴다.
        reason = checkpoint.error_reason_code(e)
        _log.warning("요약 형식 검사 실패(재시도) — job_id=%s attempt=%s reason=%s",
                     job.id, job.attempt, reason)
        raise JobRetry("summary_invalid", reason=reason) from e
    except Exception as e:  # noqa: BLE001  # provider 타임아웃·429·일시 장애 — backoff 재시도
        raise JobRetry("summary_llm_failed", reason=(
            context_retention.INCOMPLETE_OUTPUT if isinstance(e, llm.IncompleteResponseError)
            else "provider_error")) from e

    if empty_delta_reasons:
        # 넘긴 쪽(시작 위치·이유 코드)을 다음 쪽과 완성 초안을 거쳐 게시 기록까지 남긴다.
        # 정상 요약과 "그 쪽 변경을 버리고 진행한 것"을 게시된 요약에서 구분할 수 있게 한다.
        skipped_pages = [*skipped_pages, {"start_chunk": control_payload.get("progress_next_chunk", 0),
                                          "reason": empty_delta_reasons[0]}]

    completed_proof = (checkpoint.completed_progress_proof(
        messages=inputs, previous=previous, language=language, state=state_json,
        **({"packing_version": packing,
            "packing_chunk_cap": control_payload.get("packing_chunk_cap"),
            "page_proof": packed_result.page_proof if packed_result else None,
            "previous_state": packed_result.before_state if packed_result else starting_state,
            "start_chunk": packed_result.page_start if packed_result else 0} if packing else {}),
    ) if retention and continuation is None and not output_fallback else None)

    async def _apply(session: AsyncSession) -> None:
        # 여기서 하는 도메인 쓰기는 checkpoint 1행뿐이다. 요약에서 기억 추출 잡을 만들지 않는다.
        # 여기 검사들은 **이른 종료용**이다. 잊어줘와의 경합에 대한 최종 방어는
        # `checkpoint_repo.insert`가 같은 문장 안에서 하는 세대 검사다 — 읽고 나서 쓰는
        # 사이를 잠금으로 막으려 하면 챗과 락 순서가 반대라 교착이 나고, 그걸 NOWAIT로
        # 피하면 재시도 횟수를 갉아먹어 요약이 영구 유실된다.
        writes_enabled = True
        if retention:
            writes_enabled = (await context_retention.enabled_now(session, lock=True)
                and await context_retention.adopted_user(session, user_id=req.user_id, lock=True))
        if retention and not await _writable_privacy_epoch(session, req, control_payload):
            return
        ok, _ = await _still_applicable(session, req)
        if not ok:
            _log.warning(
                "요약 확정 직전 상태 변화로 저장 생략 — user=%s through=%s", req.user_id,
                req.through_message_id,
            )
            return
        if retention:
            checkpoint_repo.validate_compat_state(state_json, req.baseline_binding)
            fresh_sources = await _load_sources(session, req, previous)
            if not fresh_sources or checkpoint.source_hash(
                previous=previous, messages=fresh_sources, version=req.version,
             preparation_id=retention_release.preparation_id(),
                baseline_binding=req.baseline_binding) != req.source_hash:
                return
            await context_retention.validate_progress_sources(session, user_id=req.user_id,
                state=state_json)
        if output_fallback:
            if not writes_enabled:
                return
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=req.user_id,
                dedup_key=f"checkpoint-output-fallback:{job.id}{_packing_dedup(control_payload)}",
                payload=control_payload,
                max_attempts=control_payload["model_attempts_remaining"])
            return
        if continuation is not None:
            if not writes_enabled:
                return
            if packing and (continuation.before_state != starting_state
                    or continuation.page_start != control_payload.get("progress_next_chunk", 0)):
                raise checkpoint.CheckpointError("progress_page_start_state")
            checkpoint.validate_progress_page(messages=inputs, previous=previous, language=language,
                state=state_json, next_chunk=continuation.next_chunk, manifest=continuation.manifest,
                start_chunk=(job.payload or {}).get("progress_next_chunk", 0),
                **({"packing_version": packing, "page_proof": continuation.page_proof,
                    "previous_state": starting_state,
                    "packing_chunk_cap": control_payload.get("packing_chunk_cap")} if packing else {}))
            await context_retention.validate_progress_sources(session, user_id=req.user_id,
                state=state_json)
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=req.user_id,
                dedup_key=f"checkpoint-progress:{req.user_id}:{req.memory_generation}:{req.source_hash}:{continuation.next_chunk}{_packing_dedup(control_payload)}{_redo_dedup(control_payload)}",
                payload={**control_payload, "progress_state": state_json,
                         "progress_next_chunk": continuation.next_chunk,
                         "progress_manifest": continuation.manifest,
                         # 묶음 요약의 다음 쪽은 이번 호출 직전의 남은 횟수를 그대로 물려받는다
                         # (model_attempts_remaining과 max_attempts 모두 available_before_call).
                         **({"progress_page_proof": continuation.page_proof,
                             "model_attempts_remaining": available_before_call} if packing else {}),
                         **({"empty_delta_pages": skipped_pages} if skipped_pages else {})},
                **({"max_attempts": available_before_call} if packing else {}))
            return
        if retention:
            payload = {key: value for key, value in control_payload.items()
                       if key not in {"progress_state", "progress_next_chunk", "progress_manifest", "progress_page_proof"}}
            payload.update(mode="publish_retention", completed_state=state_json,
                           completed_proof=completed_proof)
            payload.pop("empty_delta_pages", None)
            if skipped_pages:
                payload["empty_delta_pages"] = skipped_pages
            if packing:
                payload.update(completed_page_proof=packed_result.page_proof if packed_result else None,
                    completed_previous_state=packed_result.before_state if packed_result else starting_state,
                    completed_start_chunk=packed_result.page_start if packed_result else 0)
            payload["completed_binding"] = _completed_binding(req, payload)
            _validate_completed(req, payload, fresh_sources, previous, language)
            if not await _store_completed_parent(session, job, payload):
                return
            if not writes_enabled:
                return
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=req.user_id,
                dedup_key=f"checkpoint-publish:{req.user_id}:{req.memory_generation}:{req.source_hash}{_packing_dedup(control_payload)}{_redo_dedup(control_payload)}",
                payload=payload, max_attempts=3)
            return
        inserted_id = await checkpoint_repo.insert(
            session,
            user_id=req.user_id,
            through_message_id=req.through_message_id,
            summary=summary,
            source_hash=req.source_hash,
            expected_generation=req.memory_generation,
            version=req.version,
            **({"state_json": state_json, "validation_json": {
                "source_message_ids": list(req.source_message_ids), "processing_complete": True,
                "policy_excluded_ids": [m.id for m in messages if m.kind in SUMMARY_EXCLUDED_MESSAGE_KINDS],
                **({"baseline_binding": req.baseline_binding} if req.baseline_binding is not None else {}),
            }, "previous_id": previous.id if previous else None,
                "coverage_from": req.source_message_ids[0]} if retention else {}),
        )
        if retention and inserted_id is not None:
            await checkpoint_repo.clear_completed_pressure(session, user_id=req.user_id,
                generation=req.memory_generation, through_id=req.through_message_id)
        if retention and inserted_id is not None and index % every == 0:
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=req.user_id,
                dedup_key=f"checkpoint-reverify:{req.user_id}:{req.memory_generation}:{inserted_id}:0",
                payload={"mode": "reverify", "schema_version": checkpoint.SCHEMA_VERSION,
                    "summarizer_version": checkpoint.RETENTION_SUMMARIZER_VERSION,
                    "memory_generation": req.memory_generation, "checkpoint_id": str(inserted_id),
                    "through_message_id": req.through_message_id,
                    "after_message_id": req.baseline_binding["source_after"] if req.baseline_binding else 0,
                    **({"baseline_binding": req.baseline_binding} if req.baseline_binding is not None else {}),
                    "manifests": []}, max_attempts=2)

    if empty_delta_reasons:
        # 식별자·이유 코드만 남긴다(원문·모델 출력 없음).
        _log.warning("요약 출력 실패 — 이 쪽의 마지막 재시도라 바뀐 것 없음으로 넘김 job_id=%s reason=%s",
                     job.id, empty_delta_reasons[0])
    return JobResult(
        result_code=("checkpoint_progress_page" if continuation is not None or output_fallback else
                     "checkpoint_draft_ready" if retention else RESULT_OK),
        result_detail={
            "messages": len(inputs),
            "chars": len(summary),
            "reverified": reverify,
            "billable": (fallback_billable if output_fallback else
                         continuation.billable if continuation is not None
                         else call.billable if call is not None else 0),
            **({"empty_delta_fallback": empty_delta_reasons[0]} if empty_delta_reasons else {}),
        },
        apply_domain=_apply,
    )


REVERIFY_CLOSED_CARRY_BYTES = context_retention.MAX_STATE_BYTES // 2


async def _handle_retention_reverify(job: ClaimedJob) -> JobResult:
    """원문을 페이지별로 다시 확인한다. 완료 전 중간 복구 상태는 발행하지 않는다."""
    payload = job.payload or {}
    if job.user_id is None:
        raise JobFatal("missing_user")
    generation = payload.get("memory_generation")
    after = payload.get("after_message_id", 0)
    through = payload.get("through_message_id")
    baseline = payload.get("baseline_binding")
    if baseline is not None and (not isinstance(baseline, dict)
            or type(baseline.get("source_after")) is not int or baseline["source_after"] < 0
            or baseline.get("generation") != generation
            or type(after) is not int or after < baseline["source_after"]):
        raise JobFatal("invalid_baseline_binding")
    if any(type(value) is not int for value in (generation, after, through)) or generation < 0 or after < 0 or through <= after:
        raise JobFatal("invalid_reverify_payload")
    async with get_sessionmaker()() as session:
        raw = await config_store.get_config_values(session, ["context_retention_v2_enabled"])
        if (not await context_retention.enabled_now(session) if retention_release.binding() is not None
                else raw.get("context_retention_v2_enabled", settings.context_retention_v2_enabled) is not True):
            return JobResult(result_code=RESULT_DISABLED)
        if not await context_retention.adopted_user(session, user_id=job.user_id):
            return JobResult(result_code=RESULT_DISABLED)
        if await checkpoint_repo.read_memory_generation(session, job.user_id) != generation:
            return JobResult(result_code=RESULT_STALE_GENERATION)
        if not await checkpoint_repo.compat_binding_matches(session, user_id=job.user_id,
                generation=generation, binding=baseline):
            return JobResult(result_code=RESULT_SOURCE_CHANGED)
        if baseline is not None and not await context_retention.privacy_epoch_matches(
                session, user_id=job.user_id, privacy_epoch=payload.get("privacy_epoch")):
            raise JobCancelled("checkpoint_privacy_changed")
        current = await checkpoint_repo.load_latest(session, job.user_id, retention_enabled=True)
        if current is None or str(current.id) != payload.get("checkpoint_id") or current.through_message_id != through:
            return JobResult(result_code=RESULT_SOURCE_CHANGED)
        profile = await checkpoint_repo.load_user_state(session, job.user_id)
        if profile is None:
            raise JobCancelled("user_deleted")
        page = await checkpoint_repo.load_range(session, job.user_id, after_id=after,
            through_id=through, max_rows=120, include_excluded=True)
    if not page:
        return JobResult(result_code=RESULT_SOURCE_CHANGED)
    boundary = page[-1].id
    completed = boundary == through or len(page) < 120
    initial = context_retention.validate_state(current.state_json)
    working = context_retention.validate_state(payload.get("draft_state", current.state_json))
    protected = {item["id"]: item for item in initial["items"]}
    # 앞 페이지에서 되찾았다가 닫힌 항목. 다음 호출의 첫 조각이 닫힌 항목을 작업 목록에서 빼므로 따로 들고 간다.
    closed_recovered = [item for item in working["items"]
                        if item["id"] not in protected and item["status"] != "active"]
    allowed = [message for message in page if message.kind not in SUMMARY_EXCLUDED_MESSAGE_KINDS]
    page_hash = checkpoint.source_hash(previous=None, messages=page,
        version=checkpoint.RETENTION_SUMMARIZER_VERSION, preparation_id=retention_release.preparation_id(),
        baseline_binding=baseline)
    continuation = None
    if allowed:
        reviewed = checkpoint.Checkpoint(current.id, current.through_message_id, current.summary,
            current.version, current.source_hash, working, current.validation_json)
        try:
            _, working, _ = await checkpoint.summarize_progress(messages=allowed,
                previous=reviewed, language=profile[1], nickname=profile[0],
                continuation_state=payload.get("progress_state"),
                start_chunk=payload.get("progress_next_chunk", 0),
                continuation_manifest=payload.get("progress_manifest"), max_batches=1,
                ledger=usage_ledger.LedgerContext(lane=usage_ledger.LANE_BACKGROUND,
                    purpose="context_summary", user_id=job.user_id, job_id=job.id, attempt=job.attempt))
        except checkpoint.ProgressContinuation as pending:
            continuation, working = pending, pending.state
        except Exception as exc:
            raise JobRetry("reverify_invalid", reason=(
                checkpoint.error_reason_code(exc) if isinstance(exc, checkpoint.CheckpointError)
                else "runtime_error")) from exc
        # 검증된 현재 항목은 오래된 원문을 다시 읽었다는 이유로 변경하지 않는다.
        recovered = [item for item in working["items"] if item["id"] not in protected]
        # 과거 페이지를 읽었다고 종료/보관한 주제를 되살리지 않는다. 마지막
        # 게시 이력의 상태와 근거를 확인하고, 현재 작업 목록만 복원한다.
        async with get_sessionmaker()() as session:
            current_recovered = []
            for item in recovered:
                historical = await context_retention.load_historical_item(session,
                    user_id=job.user_id, generation=generation, item_id=item["id"])
                if historical is None or historical["item"]["status"] == "active":
                    current_recovered.append(item)
        working["items"] = sorted([*protected.values(), *current_recovered], key=lambda item: item["id"])
        # 현재 항목이 자리를 지킨다. 옛 원문에서 되찾은 항목은 남는 자리에만 들어가고 나머지는 보관으로 둔다.
        context_retention.archive_overflow(working["items"], keep=frozenset(protected))
        # 앞 페이지에서 닫힌 항목은 최근 언급된 것부터, 초안이 상태 상한의 절반을 넘지 않는 만큼만 들고 간다.
        # 다 들고 가면 페이지를 넘길수록 초안이 커져 상태 상한에서 작업이 끝난다. 못 실은 것은 게시되지 않는다.
        present = {item["id"] for item in working["items"]}
        size = len(json.dumps(working, ensure_ascii=False).encode())
        for item in sorted((item for item in closed_recovered if item["id"] not in present),
                           key=lambda item: (max(ev["message_id"] for ev in item["evidence"]), item["id"]),
                           reverse=True):
            size += len(json.dumps(item, ensure_ascii=False).encode()) + 2
            if size > REVERIFY_CLOSED_CARRY_BYTES:
                break
            working["items"].append(item)
        working["items"].sort(key=lambda item: item["id"])
        try:
            context_retention.validate_state(working)
            if completed and continuation is None:
                # 게시할 초안이 활성 상한을 넘으면 게시 단계까지 가지 않고 여기서 실패로 끝낸다.
                context_retention.render_state(working)
        except context_retention.RetentionError as exc:
            raise JobRetry("reverify_invalid", reason=str(exc)) from exc
    manifests = [*(payload.get("manifests") or []), {"after": after, "through": boundary, "hash": page_hash}]

    async def _apply(session) -> None:
        if not await context_retention.enabled_now(session, lock=True):
            return
        if not await context_retention.adopted_user(session, user_id=job.user_id, lock=True):
            return
        latest = await checkpoint_repo.load_latest(session, job.user_id, retention_enabled=True)
        if latest is None or latest.id != current.id:
            return
        if await checkpoint_repo.read_memory_generation(session, job.user_id) != generation:
            return
        if not await checkpoint_repo.compat_binding_matches(session, user_id=job.user_id,
                generation=generation, binding=baseline):
            return
        if baseline is not None and not await context_retention.privacy_epoch_matches(
                session, user_id=job.user_id, privacy_epoch=payload.get("privacy_epoch"), lock=True):
            if await context_retention.privacy_epoch_matches(session, user_id=job.user_id,
                    privacy_epoch=payload.get("privacy_epoch")):
                raise _PrivacyLockBusy()
            return
        checkpoint_repo.validate_compat_state(working, baseline)
        # 직전 페이지와 완료 시 모든 실제 입력 페이지의 현재 지문을 다시 대조한다.
        checks = manifests if completed else manifests[-1:]
        for manifest in checks:
            sources = await checkpoint_repo.load_range(session, job.user_id,
                after_id=manifest["after"], through_id=manifest["through"], max_rows=121,
                include_excluded=True)
            digest = checkpoint.source_hash(previous=None, messages=sources,
                version=checkpoint.RETENTION_SUMMARIZER_VERSION, preparation_id=retention_release.preparation_id(),
                baseline_binding=baseline)
            if digest != manifest["hash"]:
                return
        if continuation is not None:
            await context_retention.validate_progress_sources(session, user_id=job.user_id,
                state=working)
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=job.user_id,
                dedup_key=f"checkpoint-reverify-progress:{job.user_id}:{generation}:{current.id}:{after}:{continuation.next_chunk}",
                payload={**payload, "progress_state": working,
                         "progress_next_chunk": continuation.next_chunk,
                         "progress_manifest": continuation.manifest}, max_attempts=2)
            return
        if not completed:
            next_payload = {key: value for key, value in payload.items()
                            if key not in {"progress_state", "progress_next_chunk", "progress_manifest"}}
            await jobs.enqueue(session, queue=jobs.QUEUE_CONTENT,
                job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT, user_id=job.user_id,
                dedup_key=f"checkpoint-reverify:{job.user_id}:{generation}:{current.id}:{boundary}",
                payload={**next_payload, "after_message_id": boundary, "draft_state": working,
                         "manifests": manifests}, max_attempts=2)
            return
        if not await context_retention.processing_complete(session, user_id=job.user_id,
            generation=generation, through_id=through):
            return
        await context_retention.validate_progress_sources(session, user_id=job.user_id, state=working)
        digest = hashlib.sha256(json.dumps({"parent": current.source_hash,
            "manifests": manifests, "state": working}, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        inserted = await checkpoint_repo.insert(session, user_id=job.user_id, through_message_id=through,
            summary=context_retention.render_state(working), source_hash=digest,
            expected_generation=generation, version=checkpoint.RETENTION_SUMMARIZER_VERSION,
            state_json=working, validation_json={"processing_complete": True, "reverified": True,
                "page_manifests": manifests,
                **({"baseline_binding": baseline} if baseline is not None else {})},
            previous_id=current.id, coverage_from=baseline["source_after"]+1 if baseline else 1)
        if inserted is not None:
            await checkpoint_repo.reserve_remaining_pressure(session, user_id=job.user_id,
                generation=generation, published_through_id=through,
                privacy_epoch=payload.get("privacy_epoch"))
    return JobResult(result_code=("reverify_progress_page" if continuation is not None
                                 else "reverify_complete" if completed else "reverify_page"),
        result_detail={"through": boundary, "pages": len(manifests)}, apply_domain=_apply)


# import 시 1회 등록(모듈 캐시 = 중복 등록 없음). consumer가 이 모듈을 지역 import 하는 이유는
# 순환 import 회피 — 여기서 consumer의 JobResult/JobRetry 계약을 쓰기 때문이다.
consumer.register(checkpoint.JOB_CONVERSATION_CHECKPOINT, handle_checkpoint)
consumer.register_post_attempt(_PUBLISH_HINT_TYPES, _checkpoint_post_attempt)
