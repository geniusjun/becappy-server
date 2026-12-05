"""잡 소비자 — `async_jobs`를 상주 소비하는 프로세스. `python -m worker.consumer`.

15분 배치와 별개로 기억·요약·약속·관계·탈퇴·일기 임베딩·retention 잡을 처리한다.
등록 목록은 `_register_handlers()`와 각 모듈의 `register()`가 원본이다.

구조: 큐마다 독립 루프 + 고정 슬롯. content가 밀려도 critical/notification 슬롯을 빌려 쓰지 않는다
(큐 A 적체가 큐 B를 막지 않는다). claim batch는 항상 그 큐의 **빈 슬롯 수 이하로 clamp**한다.
외부 호출(핸들러) 중에는 DB 세션도 row lock도 쥐지 않는다 — 세션은 claim/finalize 순간에만 연다.
"""
from __future__ import annotations

import asyncio
import contextlib
import uuid
import logging
import os
import signal
import socket
import sys
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from typing import Any

from app.config import settings
from app.core.db import get_sessionmaker
from app.services.wallet import ads
from app.services.horoscope import fortune_ads
from app.services.queue import job_telemetry, jobs
from app.services.users import privacy
from app.services.quota import usage_ledger
from app.services.queue.jobs import ClaimedJob, QueueConfig

_log = logging.getLogger("moly-worker")


@dataclass(frozen=True, slots=True)
class JobResult:
    """핸들러 성공 결과.

    `apply_domain`은 **fencing UPDATE가 1행일 때만** 같은 트랜잭션에서 실행된다 — 도메인 반영과
    후속 잡 enqueue를 여기에 담으면 lease를 잃은 늦은 소비자가 잘못 확정하는 일이 없다.
    """

    result_code: str = "ok"
    result_detail: dict | None = None
    apply_domain: Callable[[Any], Awaitable[None]] | None = None


class JobRetry(Exception):
    """재시도 가능 실패(timeout·429·일시 네트워크/DB). backoff 후 재시도, attempt 소진 시 dead."""

    def __init__(self, error_code: str, *, retry_after_s: float | None = None,
                 reason: str | None = None) -> None:
        super().__init__(error_code)
        self.error_code = error_code
        self.retry_after_s = retry_after_s  # provider Retry-After(있으면 그보다 이르게 재시도 안 함)
        # 운영 로그 없이도 원인을 보도록 시도별 고정 이유 코드를 result_detail에 남긴다(원문 없음).
        self.reason = reason


class JobDeferred(Exception):
    """모델·도메인 실행 전 선행 작업 대기. 실패 시도 횟수를 소모하지 않는다."""

    def __init__(self, reason: str, *, delay_s: float = 5.0) -> None:
        super().__init__(reason)
        self.reason, self.delay_s = reason, delay_s


class JobFatal(Exception):
    """재시도 불가(스키마 검증 실패·미지원 payload) — 즉시 dead."""

    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


class JobCancelled(Exception):
    """처리 의미가 사라짐(대상 유저 탈퇴·expires_at 경과) — cancelled. 경보 대상이 아니다."""

    def __init__(self, error_code: str = "cancelled") -> None:
        super().__init__(error_code)
        self.error_code = error_code


class JobLeaseLost(Exception):
    """heartbeat fencing 실패 — 이 소비자는 더 이상 이 잡의 주인이 아니다.

    이미 reaper가 회수했거나 다른 소비자가 잡았다는 뜻이므로 **확정하지 않는다.** 확정하면
    남의 실행 결과를 덮어쓴다. 진행 중이던 handler는 취소하고, 이미 성공했을 수 있는 외부 호출
    결과는 publish하지 않고 orphan repair에 맡긴다.
    """

    def __init__(self, error_code: str = "lease_lost") -> None:
        super().__init__(error_code)
        self.error_code = error_code


Handler = Callable[[ClaimedJob], Awaitable[JobResult | None]]

_REGISTRY: dict[str, Handler] = {}
PostAttemptHook = Callable[[ClaimedJob], Awaitable[None]]
_POST_ATTEMPT_HOOKS: dict[str, list[PostAttemptHook]] = {}
_POST_ATTEMPT_TIMEOUT_S = 1.0


def register_post_attempt(types: tuple[str, ...], callback: PostAttemptHook) -> None:
    """Register bounded hints, never transaction-success notifications."""
    for job_type in types:
        hooks = _POST_ATTEMPT_HOOKS.setdefault(job_type, [])
        if callback not in hooks:
            hooks.append(callback)


async def _post_attempt(job: ClaimedJob) -> None:
    for callback in tuple(_POST_ATTEMPT_HOOKS.get(job.job_type, ())):
        try:
            await asyncio.wait_for(callback(job), timeout=_POST_ATTEMPT_TIMEOUT_S)
        except Exception as exc:  # cancellation must propagate, ordinary hint failures must not
            _log.warning("post_attempt_hint_failed job_type=%s error_type=%s",
                         job.job_type, type(exc).__name__)


def register(job_type: str, handler: Handler) -> None:
    """job_type → 핸들러. 같은 job_type 중복 등록은 조용한 덮어쓰기 대신 실패시킨다."""
    if job_type in _REGISTRY:
        raise ValueError(f"이미 등록된 job_type: {job_type!r}")
    _REGISTRY[job_type] = handler


def registered_types() -> tuple[str, ...]:
    return tuple(sorted(_REGISTRY))


async def _finalize(what: str, job: ClaimedJob, fn: Callable[[Any], Awaitable[Any]]) -> None:
    """finalize 공통 래퍼 — 세션 1개, 실패는 삼킨다.

    finalize 자체가 실패하면(DB 장애) 확정하지 않고 둔다: lease가 만료돼 reaper가 회수하고
    attempt는 claim 때 이미 증가했으므로 무한 재시도가 되지 않는다.
    """
    try:
        # finalize 전용 예산 — handler timeout 뒤 pool 기본 대기(30s)를 기다리다 lease를 잃는
        # 경로를 막는다. 이 시간은 lease 안에 예약돼 있다.
        async def _run() -> None:
            async with get_sessionmaker()() as session:
                try:
                    await fn(session)
                except JobDeferred:
                    # Domain apply ran after the success fencing UPDATE. Undo
                    # both before deferring this SAME running lease in a new TX.
                    await session.rollback()
                    raise

        await asyncio.wait_for(_run(), timeout=settings.job_finalize_timeout_s)
    except JobDeferred:
        raise
    except (asyncio.TimeoutError, TimeoutError):
        _log.warning(
            "잡 %s 확정 시간초과(%.1fs, lease 만료 후 reaper 회수) — job_id=%s",
            what, settings.job_finalize_timeout_s, job.id,
        )
    except Exception as e:  # noqa: BLE001
        _log.warning(
            "잡 %s 확정 실패(lease 만료 후 reaper 회수) — job_id=%s: %r", what, job.id, e
        )


async def _finalize_retry(
    job: ClaimedJob, error_code: str, retry_after_s: float | None = None,
    reason: str | None = None,
) -> None:
    await _finalize(
        "재시도", job,
        lambda s: jobs.finalize_retryable(
            s, job, error_code=error_code, retry_after_s=retry_after_s, reason=reason
        ),
    )


async def _finalize_terminal(job: ClaimedJob, state: str, error_code: str) -> None:
    await _finalize(
        state, job, lambda s: jobs.finalize_terminal(s, job, state=state, error_code=error_code)
    )


def _payload_uuid(payload: dict, key: str) -> uuid.UUID | None:
    """payload의 uuid 문자열 → UUID. 없거나 형식이 틀리면 None(추측하지 않는다)."""
    raw = payload.get(key)
    if not raw:
        return None
    try:
        return uuid.UUID(str(raw))
    except ValueError:
        return None


async def _heartbeat_loop(job: ClaimedJob, interval: float, lost: asyncio.Event) -> None:
    """lease를 주기적으로 연장한다. fencing이 깨지면 `lost`를 세워 handler를 끊는다.

    heartbeat 자체의 DB 오류는 lease 상실로 단정하지 않는다 — 일시 장애로 보고 다음 주기에 다시
    시도한다. 진짜 상실(다른 소유자/회수)은 `heartbeat()`가 False를 돌려준다.
    """
    while not lost.is_set():
        await asyncio.sleep(interval)
        if lost.is_set():
            return
        try:
            async with get_sessionmaker()() as session:
                alive = await jobs.heartbeat(session, job)
        except Exception as e:  # noqa: BLE001  일시 DB 장애 — 다음 주기 재시도
            _log.warning("heartbeat 실패(계속) — job_id=%s: %r", job.id, e)
            continue
        if not alive:
            lost.set()
            return


async def _run_with_heartbeat(job: ClaimedJob, cfg: QueueConfig, handler: Handler):
    """handler와 heartbeat를 함께 관리한다.

    heartbeat가 없는 짧은 큐(critical·notification)는 기존 단순 경로 그대로다.
    """
    if cfg.heartbeat_s <= 0:
        return await asyncio.wait_for(handler(job), timeout=cfg.timeout_s)

    lost = asyncio.Event()
    hb = asyncio.ensure_future(_heartbeat_loop(job, cfg.heartbeat_s, lost))
    work = asyncio.ensure_future(asyncio.wait_for(handler(job), timeout=cfg.timeout_s))
    lost_wait = asyncio.ensure_future(lost.wait())
    try:
        done, _ = await asyncio.wait({work, lost_wait}, return_when=asyncio.FIRST_COMPLETED)
        if work in done:
            return work.result()
        # lease를 잃었다 — 진행 중 handler를 끊는다(새 provider 호출을 시작하지 않게).
        work.cancel()
        with contextlib.suppress(asyncio.CancelledError, Exception):
            await work
        raise JobLeaseLost()
    finally:
        lost.set()
        for t in (hb, lost_wait):
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


_CONTEXT_JOB_TYPES = frozenset(("conversation_checkpoint", "contract_compile", "mem0_ingest",
    "mem0_consolidate", "mem0_reconsolidate"))


async def _preparation_binding(job):
    from app.services.memory import retention_release
    from app.services.memory.retention_preparation_context import from_payload
    value = from_payload(job.payload)
    if value is not None:
        if job.job_type not in {"conversation_checkpoint", "contract_compile"}:
            raise ValueError("preparation_job_type")
        async with get_sessionmaker()() as session:
            await retention_release.require_binding(session, value)
        return value
    return None


async def run_job(job: ClaimedJob, cfg: QueueConfig) -> None:
    from app.services.memory.retention_preparation_context import use_binding
    try:
        value = await _preparation_binding(job)
    except ValueError:
        await _finalize_terminal(job, "cancelled", "preparation_unavailable")
        return
    with use_binding(value):
        await _run_job_impl(job, cfg)


async def _run_job_impl(job: ClaimedJob, cfg: QueueConfig) -> None:
    """claim된 잡 1건 실행 + 확정. 어떤 경로로도 예외를 밖으로 올리지 않는다.

    재시도 분류: timeout·429·일시 네트워크/DB = backoff 재시도 / 스키마 검증 실패·미지원
    payload = 즉시 dead / 대상 유저 삭제·expires_at 경과 = cancelled.
    (예외 객체는 except 블록을 벗어나면 사라지므로 오류 코드를 지역 변수로 먼저 꺼내 넘긴다.)
    """
    if job.user_id is not None:
        # privacy 상태표 — 존재 여부가 아니라 status/epoch/operation을 본다. 넓은 "행 존재=차단"으로는
        # 삭제 continuation 자신이 막혀 삭제가 끝나지 않는다.
        async with get_sessionmaker()() as session:
            barrier = await privacy.load_barrier(session, job.user_id)
        auth = privacy.authorize_job(
            barrier,
            job_type=job.job_type,
            payload_epoch=job.payload.get("privacy_epoch"),
            operation_id=_payload_uuid(job.payload, "privacy_operation_id"),
            mode=settings.privacy_barrier_mode,
        )
        if not auth.allowed:
            await _finalize_terminal(job, "cancelled", auth.reason)
            await job_telemetry.record_outcome(
                job, get_sessionmaker, job_telemetry.OUTCOME_CANCELLED, auth.reason
            )
            return
    handler = _REGISTRY.get(job.job_type)
    if handler is None:
        # 미지원 job_type = 배포 스큐 또는 오타 producer. 재시도해도 같으므로 즉시 dead(경보 남김).
        await _finalize_terminal(job, "dead", "unknown_job_type")
        return
    await job_telemetry.record_start(job, get_sessionmaker)
    try:
        result = await _run_with_heartbeat(job, cfg, handler)
    except JobLeaseLost as exc:
        # 확정하지 않는다 — lease 주인이 아니다. reaper/새 소유자가 처리한다.
        _log.warning("잡 lease 상실(확정 안 함) — job_id=%s job_type=%s", job.id, job.job_type)
        await job_telemetry.record_outcome(
            job, get_sessionmaker, job_telemetry.OUTCOME_LEASE_LOST, exc.error_code
        )
    except (asyncio.TimeoutError, TimeoutError):
        _log.warning(
            "잡 타임아웃(%.0fs) — job_id=%s job_type=%s attempt=%s",
            cfg.timeout_s, job.id, job.job_type, job.attempt,
        )
        await _finalize_retry(job, "timeout")
        await job_telemetry.record_outcome(job, get_sessionmaker, job_telemetry.OUTCOME_TIMEOUT, "timeout")
    except JobDeferred as exc:
        deferred_reason, deferred_delay = exc.reason, exc.delay_s
        await _finalize("선행 처리 대기", job, lambda s: jobs.finalize_deferred(
            s, job, reason=deferred_reason, delay_s=deferred_delay,
        ))
        await job_telemetry.record_outcome(
            job, get_sessionmaker, job_telemetry.OUTCOME_RETRYABLE, exc.reason,
        )
    except JobRetry as exc:
        await _finalize_retry(job, exc.error_code, exc.retry_after_s, exc.reason)
        await job_telemetry.record_outcome(
            job, get_sessionmaker, job_telemetry.OUTCOME_RETRYABLE, exc.error_code
        )
    except JobFatal as exc:
        await _finalize_terminal(job, "dead", exc.error_code)
        await job_telemetry.record_outcome(job, get_sessionmaker, job_telemetry.OUTCOME_DEAD, exc.error_code)
    except JobCancelled as exc:
        await _finalize_terminal(job, "cancelled", exc.error_code)
        await job_telemetry.record_outcome(
            job, get_sessionmaker, job_telemetry.OUTCOME_CANCELLED, exc.error_code
        )
    except Exception as exc:  # noqa: BLE001  # 미분류 예외는 일시 장애로 보고 재시도(소진되면 dead)
        _log.exception("잡 처리 예외 — job_id=%s job_type=%s: %r", job.id, job.job_type, exc)
        await _finalize_retry(job, "unexpected_error")
        await job_telemetry.record_outcome(
            job, get_sessionmaker, job_telemetry.OUTCOME_RETRYABLE, "unexpected_error"
        )
    else:
        res = result or JobResult()
        try:
            await _finalize(
                "성공", job,
                lambda s: jobs.finalize_success(
                    s, job, result_code=res.result_code, result_detail=res.result_detail,
                    apply_domain=res.apply_domain,
                ),
            )
        except JobDeferred as exc:
            reason, delay = exc.reason, exc.delay_s
            await _finalize("선행 처리 대기", job, lambda s: jobs.finalize_deferred(
                s, job, reason=reason, delay_s=delay,
            ))
            await job_telemetry.record_outcome(
                job, get_sessionmaker, job_telemetry.OUTCOME_RETRYABLE, reason,
            )
        else:
            await job_telemetry.record_outcome(job, get_sessionmaker, job_telemetry.OUTCOME_SUCCEEDED, res.result_code)


async def _sleep_or_stop(stop: asyncio.Event, seconds: float) -> None:
    """stop이 오면 즉시 깨는 sleep(종료 지연 방지)."""
    with contextlib.suppress(asyncio.TimeoutError, TimeoutError):
        await asyncio.wait_for(stop.wait(), timeout=seconds)


# 큐별 웨이크업 이벤트 — 잡 finalize(커밋 완료) 시점에 전 큐를 깨운다. finalize의 apply_domain이
# 넣은 후속 잡(ingest→consolidate 사슬)이 백오프 상한(job_idle_sleep_max_s)만큼 잠든 루프를
# 기다리는 일을 없앤다. 커밋 이후에만 set되므로 깨어난 claim이 후속 잡을 놓치지 않는다.
_WAKE: dict[str, asyncio.Event] = {}


def _wake_queues() -> None:
    for ev in _WAKE.values():
        ev.set()


async def _sleep_stop_or_wake(stop: asyncio.Event, wake: asyncio.Event, seconds: float) -> bool:
    """stop 또는 wake가 오면 즉시 깨는 sleep. wake로 깼으면 True(백오프 리셋 신호)."""
    stop_t = asyncio.ensure_future(stop.wait())
    wake_t = asyncio.ensure_future(wake.wait())
    try:
        await asyncio.wait({stop_t, wake_t}, timeout=seconds, return_when=asyncio.FIRST_COMPLETED)
        return wake_t.done()
    finally:
        for t in (stop_t, wake_t):
            t.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await t


@dataclass
class _Slots:
    """큐 1개의 인플라이트 태스크 집합(= 점유 슬롯)."""

    tasks: set[asyncio.Task] = field(default_factory=set)

    def spawn(self, coro: Awaitable[None]) -> None:
        t = asyncio.ensure_future(coro)
        self.tasks.add(t)
        t.add_done_callback(self.tasks.discard)

    def free(self, concurrency: int) -> int:
        return concurrency - len(self.tasks)


async def _run_job_then_wake(job: ClaimedJob, cfg: QueueConfig) -> None:
    """run_job 후 전 큐 웨이크업 — finalize 커밋이 끝난 뒤라 후속 잡이 claim에 보인다."""
    try:
        await run_job(job, cfg)
        # run_job can return after a failed finalize. Hooks must re-read current
        # state; they cannot infer commit success from this callback.
        from app.services.memory.retention_preparation_context import use_binding
        try:
            value = await _preparation_binding(job)
            if value is None and job.job_type in _CONTEXT_JOB_TYPES:
                from app.services.memory import retention_release
                from app.services.memory.retention_preparation_context import without_binding
                with without_binding():
                    async with get_sessionmaker()() as session:
                        value = await retention_release.resolve(session)
        except Exception as exc:
            # Hints never decide publication. Existing deferred work keeps polling.
            _log.warning("post_attempt_binding_failed error_type=%s", type(exc).__name__)
            return
        with use_binding(value):
            await _post_attempt(job)
    finally:
        _wake_queues()


async def queue_loop(queue: str, worker_id: str, stop: asyncio.Event, *,
                     preparation_id: uuid.UUID | None = None, concurrency_cap: int | None = None) -> None:
    """한 큐의 claim 루프. 빈 슬롯만큼만 claim하고, 없으면 지수 백오프로 쉬며 폴링한다.

    빈 claim이 이어지면 job_idle_sleep_s → job_idle_sleep_max_s 지수 증가(유휴 폴링 부하 축소),
    잡을 잡거나 웨이크업(잡 완료)으로 깨면 즉시 기준값 복귀 — 바쁠 때 반응성은 그대로다.
    """
    cfg = jobs.queue_config(queue)
    if concurrency_cap is not None:
        cfg = replace(cfg, concurrency=min(cfg.concurrency, concurrency_cap))
    slots = _Slots()
    idle = settings.job_idle_sleep_s
    idle_max = max(settings.job_idle_sleep_max_s, idle)
    delay = idle
    # 무조건 재생성 — asyncio.Event는 첫 wait의 이벤트 루프에 묶이므로, 이전 루프의 이벤트를
    # 재사용하면 wait가 즉시 RuntimeError로 끝나 sleep 0초 핫스핀이 된다(테스트·asyncio.run 반복).
    wake = _WAKE[queue] = asyncio.Event()
    while not stop.is_set():
        # claim 이전에 clear — claim과 sleep 사이에 finalize가 끼어도 wake가 남아 즉시 깬다.
        wake.clear()
        free = slots.free(cfg.concurrency)
        if free <= 0:
            # 슬롯 만석은 유휴가 아니다 — 잡 완료(wake)가 슬롯을 비우는 즉시 깬다.
            await _sleep_stop_or_wake(stop, wake, idle)
            continue
        try:
            async with get_sessionmaker()() as session:
                claimed = await jobs.claim(
                    session, queue, worker_id=worker_id, batch_size=min(cfg.claim_batch, free),
                    **({"preparation_id": preparation_id} if preparation_id is not None else {}),
                )
        except Exception as e:  # noqa: BLE001  # DB 일시 장애로 소비자가 죽으면 안 된다
            _log.warning("claim 실패(queue=%s): %r", queue, e)
            await _sleep_or_stop(stop, idle)
            continue
        if not claimed:
            # API producers cannot signal this process's Event. Only empty
            # context queues poll within 1s; full slots and actual job retry
            # schedules keep their existing policy and connection limits.
            empty_delay = min(delay, 1.0) if queue in (jobs.QUEUE_MEMORY, jobs.QUEUE_CONTENT) else delay
            woken = await _sleep_stop_or_wake(stop, wake, empty_delay)
            delay = idle if woken else min(delay * 2, idle_max)
            continue
        delay = idle
        for job in claimed:
            slots.spawn(_run_job_then_wake(job, cfg))
    if slots.tasks:  # graceful drain — 진행 중 잡은 마치고 종료(lease 만료 회수 최소화)
        await asyncio.gather(*list(slots.tasks), return_exceptions=True)


async def reaper_loop(stop: asyncio.Event, queues: tuple[str, ...] = jobs.QUEUES, *,
                      global_cleanup: bool = True) -> None:
    """모든 큐에 대해 주기적으로 reaper 3단계. 한 큐의 실패가 다른 큐를 막지 않는다."""
    while not stop.is_set():
        for queue in queues:
            try:
                async with get_sessionmaker()() as session:
                    await jobs.reap_queue(session, queue)
            except Exception as e:  # noqa: BLE001
                _log.warning("reaper 실패(queue=%s): %r", queue, e)
        if global_cleanup:
            try:
                async with get_sessionmaker()() as session:
                    await jobs.scrub_expired_payloads(session)
            except Exception as e:  # noqa: BLE001
                _log.warning("retention scrub 실패: %r", e)
            try:
                async with get_sessionmaker()() as session:
                    await fortune_ads.cleanup_expired_sessions(session)
            except Exception as e:  # noqa: BLE001
                _log.warning("fortune ad session cleanup 실패: %r", e)
            try:
                async with get_sessionmaker()() as session:
                    await ads.cleanup_expired_sessions(session)
            except Exception as e:  # noqa: BLE001
                _log.warning("hay ad session cleanup 실패: %r", e)
        await _sleep_or_stop(stop, settings.job_reaper_interval_s)


def default_worker_id() -> str:
    """lease 소유자 식별자 — 호스트+PID(여러 호스트·재기동을 구분)."""
    return f"{socket.gethostname()}:{os.getpid()}"


async def run_consumer(
    *,
    worker_id: str | None = None,
    queues: tuple[str, ...] = jobs.QUEUES,
    stop: asyncio.Event | None = None,
    global_cleanup: bool = True,
    preparation_id: uuid.UUID | None = None,
    concurrency_cap: int | None = None,
    reap: bool = True,
) -> None:
    """큐 루프 + reaper 루프를 함께 돈다. stop이 set되면 드레인 후 반환."""
    from app.services.conversation.chat_content_encryption import prepare_reader
    async with get_sessionmaker()() as crypto_session:
        await prepare_reader(crypto_session)
    _register_handlers()

    stop = stop or asyncio.Event()
    wid = worker_id or default_worker_id()
    _log.info("잡 소비자 시작 — worker_id=%s queues=%s handlers=%s", wid, queues, registered_types())
    # flusher는 gather 밖의 별도 태스크다. gather 안에 두면 stop 직후 최종 flush를
    # 해버리는데, queue_loop들은 그 뒤에도 in-flight 잡을 드레인하며 close_call을 버퍼에
    # 넣는다 — 드레인 완료 **후에** flusher를 세워야 그 close들이 마지막 flush에 담긴다.
    flusher_stop = asyncio.Event()
    flusher = asyncio.ensure_future(
        usage_ledger.run_close_flusher(flusher_stop, reconcile=True)
    )
    try:
        loops = [queue_loop(q, wid, stop, **(
            {"preparation_id": preparation_id, "concurrency_cap": concurrency_cap}
            if preparation_id is not None or concurrency_cap is not None else {})) for q in queues]
        if reap:
            loops.append(reaper_loop(stop, queues, global_cleanup=global_cleanup))
        await asyncio.gather(*loops)
    finally:
        flusher_stop.set()
        with contextlib.suppress(Exception):
            await flusher  # 드레인된 잡들의 close까지 포함한 graceful shutdown flush
    _log.info("잡 소비자 종료 — worker_id=%s", wid)


async def _main_async() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):  # systemd stop·Ctrl-C → 드레인 종료
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    await run_consumer(stop=stop)


def main() -> None:
    from app.core.logging_setup import configure_logging

    configure_logging()  # API·worker와 같은 JSON 포맷. httpx INFO(요청 URL 노출)는 끈다
    if os.getenv("MOLY_CONSUMER_STARTUP_CHECK_ONLY") == "1":
        _register_handlers()
        if not _REGISTRY:
            raise RuntimeError("consumer handler registry가 비어 있다")
        print(",".join(registered_types()))
        return
    asyncio.run(_main_async())


def _register_handlers() -> None:
    """순환 import를 피해 시작 시 한 번 핸들러를 등록한다."""
    from worker import checkpoint_jobs, mem0_jobs  # noqa: F401

    if not _REGISTRY:
        raise RuntimeError("consumer handler registry가 비어 있다")


if __name__ == "__main__":
    # `python -m worker.consumer`는 현재 파일을 `__main__`으로 실행한다. 이 alias가 없으면
    # 핸들러 모듈의 `from worker import consumer`가 파일을 두 번째 모듈로 다시 로드해, 핸들러는
    # 두 번째 registry에 등록되고 실제 루프는 빈 registry로 모든 잡을 unknown 처리한다.
    sys.modules["worker.consumer"] = sys.modules[__name__]
    main()
