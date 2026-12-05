"""헬스·모니터링 엔드포인트.

- GET /health          liveness(공개) — 프로세스 생존만. 환경·버전은 싣지 않는다.
- GET /health/ready    readiness(헤더인증) — DB 도달성·환경·배포 버전. 외부 상시감시의 대상. 503 on down.
- GET /health/deep     진단(헤더인증·수동/배포직후 전용) — 기록된 상태 종합(LLM 호출 없음). 외부 상시폴링 금지.
- GET /health/synthetic 합성(헤더인증·스케줄) — 의존성(DB·LLM) 능동 점검. 유저/통계 미오염.
- GET /health/queues  잡 큐(헤더인증) — 큐별 ready/running/dead + oldest dead age.

ready·deep·synthetic·queues 인증 = 헤더 X-Health-Token 상수시간 비교. 토큰 설정 시 항상 요구,
미설정 시 비-local은 403(fail-closed)·local은 통과(개발 편의).
"""
from __future__ import annotations

import asyncio
import hmac
import time
from datetime import datetime, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, Header, Request, Response
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core import errors
from app.core.db import get_session
from app.core.time_utils import is_valid_iana_timezone
from app.models.profile import Profile
from app.models.user_daily_stats import UserDailyStats
from app.schemas.common import StatusResponse
from app.services.common import config_store
from app.services.queue import jobs
from app.services.providers import llm

router = APIRouter(tags=["system"])

_KST = ZoneInfo("Asia/Seoul")
_WORKER_STALE_SEC = 2 * 3600  # 워커 마지막 성공이 이보다 오래면 stale(15분 틱 기준 8회 연속 누락)


def require_health_token(
    x_health_token: str | None = Header(default=None, alias="X-Health-Token"),
) -> None:
    """ready·deep·synthetic·queues 인증. 토큰 설정 시 상수시간 일치 요구, 미설정 시 비-local 403(fail-closed)."""
    expected = settings.health_token
    if expected:
        if not x_health_token or not hmac.compare_digest(
            x_health_token.encode(), expected.encode()
        ):
            raise errors.unauthorized("헬스 토큰이 올바르지 않아요.")
    elif settings.environment != "local":
        raise errors.forbidden("헬스 토큰이 설정되지 않았어요.")


@router.get("/health", response_model=StatusResponse)
def health_check() -> dict[str, str]:
    """liveness — 인증 불필요(로드밸런서 프로브). 프로세스 생존만 알린다."""
    return {"status": "ok"}


@router.get("/health/ready", dependencies=[Depends(require_health_token)], include_in_schema=False)
async def health_ready(
    response: Response, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """readiness — DB 도달성·환경·배포 버전. 실패 시 503(외부 모니터가 상태코드로 판정)."""
    identity = {"env": settings.environment, "version": settings.git_sha}
    try:
        # 공개본: 실제 SQL은 생략했다.
        await session.execute(text("[공개본에서는 SQL 본문을 생략함: DB 연결 확인(SELECT 1)]"))
    except Exception:  # noqa: BLE001  # 어떤 DB 오류든 down으로 신호
        response.status_code = 503
        return {"status": "down", "db": "down", **identity}
    return {"status": "ok", "db": "ok", **identity}


@router.get("/health/deep", dependencies=[Depends(require_health_token)], include_in_schema=False)
async def health_deep(
    response: Response, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """진단 — 기록된 상태 종합(LLM 호출 없음). 외부 상시폴링 금지, 수동/배포직후 전용."""
    response.headers["Cache-Control"] = "no-store"
    now = datetime.now(timezone.utc)
    out: dict[str, Any] = {"version": settings.git_sha}
    degraded = False  # 주입 Response.status_code 기본값이 200이 아니므로 로컬 플래그로 판정

    # DB
    try:
        # 공개본: 실제 SQL은 생략했다.
        await session.execute(text("[공개본에서는 SQL 본문을 생략함: DB 연결 확인(SELECT 1)]"))
        out["db"] = "ok"
    except Exception:  # noqa: BLE001
        out["db"] = "down"
        degraded = True

    # 워커 마지막 성공(app_config 기록) → stale 판정
    worker: dict[str, Any] = {"last_success": None, "stale": True, "age_sec": None}
    try:
        vals = await config_store.get_config_values(session, [config_store.WORKER_LAST_SUCCESS_KEY])
        raw = vals.get(config_store.WORKER_LAST_SUCCESS_KEY)
        if isinstance(raw, str):
            last = datetime.fromisoformat(raw)
            age = (now - last).total_seconds()
            worker = {"last_success": raw, "stale": age > _WORKER_STALE_SEC, "age_sec": int(age)}
    except Exception:  # noqa: BLE001  (기록 파싱 실패는 stale로 둔다)
        pass
    out["worker"] = worker
    if worker["stale"]:
        degraded = True

    # 오늘(KST) 누적 billable·활성 유저 — user_daily_stats(작은 테이블) 합산
    try:
        today = datetime.now(_KST).date()
        row = (
            await session.execute(
                select(
                    func.coalesce(func.sum(UserDailyStats.tokens_used), 0),
                    func.count(UserDailyStats.user_id),
                ).where(UserDailyStats.activity_date == today)
            )
        ).one()
        out["today"] = {"billable": int(row[0]), "active_users": int(row[1])}
    except Exception:  # noqa: BLE001
        out["today"] = {"billable": None, "active_users": None}

    # 증식 관측 — 주요 테이블 크기·vecs 팽창비, retention 잡 최근 성공.
    # retention stale 임계는 **25h**다(잡 주기 24h — 24h 임계면 정상 상태가 상시 오탐).
    try:
        # 공개본: 실제 SQL은 생략했다.
        srow = (
            await session.execute(text("[공개본에서는 SQL 본문을 생략함: 주요 테이블 크기·행 수 추정 조회]"))
        ).one()
        out["tables"] = {
            "async_jobs_bytes": int(srow[0]), "idempotency_keys_bytes": int(srow[1]),
            "ai_usage_ledger_bytes": int(srow[2]), "vecs_memories_bytes": int(srow[3]),
            # 팽창비: 행당 바이트(대략) — repack/autovacuum 평형 감시용 조잡 신호.
            # ANALYZE 전 reltuples=-1 — >0 가드 없이는 음수가 노출된다.
            "vecs_bytes_per_row": int(srow[3] / srow[4]) if srow[4] > 0 else None,
        }
    except Exception:  # noqa: BLE001
        out["tables"] = None

    # retention 성공 시각은 **app_config 기록**으로 판정한다(핸들러가 성공 시 기록 — 단일 소스).
    # async_jobs 이력 기반은 불가: 완료 잡 GC가 succeeded 잡을 14일에 지우므로 월간 rc 잡의 증거가
    # 매달 중순에 소멸해 후반 내내 상시 503이 된다.
    try:
        # 일간 4종 임계 25h(24h면 상시 오탐), 월간 rc 이벤트 GC는 32일.
        thresholds = (('retention_idempotency_gc', 25), ('usage_ledger_rollup', 25),
                      ('retention_jobs_gc', 25), ('mem0_candidate_gc', 25),
                      ('retention_rc_events', 32 * 24))
        prefix = config_store.RETENTION_LAST_SUCCESS_PREFIX
        vals = await config_store.get_config_values(session, [prefix + jt for jt, _ in thresholds])
        retention = {}
        stale_retention = False
        for jt, stale_h in thresholds:
            raw = vals.get(prefix + jt)
            last = None
            if isinstance(raw, str):
                try:
                    last = datetime.fromisoformat(raw)
                except ValueError:
                    pass
            age = (now - last).total_seconds() if last else None
            retention[jt] = {"last_success": raw if last else None,
                             "age_sec": int(age) if age is not None else None}
            # 첫 실행 전(None)은 stale 아님 — 월간 잡은 배포 후 다음달 1일까지 기록이 없는 게
            # 정상이다. 한 번도 안 도는 고장은 기존 dead→Slack·/health/queues가 잡는다.
            if age is not None and age > stale_h * 3600:
                stale_retention = True
        out["retention"] = {"jobs": retention, "stale": stale_retention}
        if stale_retention:
            degraded = True
    except Exception:  # noqa: BLE001
        out["retention"] = None

    # 타임존 해석 — DB에 있는 프로필 타임존 전부를 이 컨테이너의 zoneinfo로 풀어본다(≤수십 개).
    # 레거시 별칭 해석 실패로 워커 스킵·422·KST 폴백이 발생하는지 함께 관측한다.
    try:
        names = [n for n in (await session.execute(select(Profile.timezone).distinct())).scalars() if n]
        bad_api = sorted(n for n in names if not is_valid_iana_timezone(n))
        vals = await config_store.get_config_values(session, [config_store.WORKER_TZ_UNRESOLVABLE_KEY])
        bad_worker = vals.get(config_store.WORKER_TZ_UNRESOLVABLE_KEY)
        out["timezones"] = {
            "distinct": len(names), "unresolvable_api": bad_api,
            "unresolvable_worker": bad_worker if isinstance(bad_worker, list) else None,
        }
        if bad_api or (isinstance(bad_worker, list) and bad_worker):
            degraded = True
    except Exception:  # noqa: BLE001
        out["timezones"] = None

    if degraded:
        response.status_code = 503
    out["status"] = "degraded" if degraded else "ok"
    return out


# 기억 사슬 정지 신호 네 가지.
#  · behind        커서가 뒤처진 사용자 수(정상 처리 중인 사람도 잠깐 여기 들어온다)
#  · stalled       그중 **대기·실행 중인 잡이 하나도 없는** 사람 — 이게 진짜 정지 신호다
#  · unjudged      판정 못 받은 채 오래 남은 기억 수 — 회상에 안 나오고 전환 관문도 막는다
#  · collecting    진입 절차가 중간에 끊겨 갇힌 사용자 수
# 공개본: 실제 SQL은 생략했다.
_MEMORY_STALL = text("[공개본에서는 SQL 본문을 생략함: 기억 파이프라인이 밀리거나 멈춘 사용자 수 집계]")


@router.get("/health/queues", dependencies=[Depends(require_health_token)], include_in_schema=False)
async def health_queues(
    response: Response, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """잡 큐(async_jobs) 상태 — 큐별 ready/running/dead count + oldest dead age(초).

    dead는 자동 삭제하지 않으므로 dead_total 증가나 미확인 dead가 있으면 이상 신호로 본다.
    DB 도달 실패만 503 — dead가 있다는 사실 자체는 이 엔드포인트의 실패가 아니다(데이터로 노출).
    """
    response.headers["Cache-Control"] = "no-store"
    try:
        queues = await jobs.queue_stats(session)
    except Exception:  # noqa: BLE001
        response.status_code = 503
        return {"status": "down", "version": settings.git_sha}
    # 기억 사슬이 멈춘 신호. **이 숫자가 없으면 정지가 침묵으로만 나타난다.**
    try:
        memory = dict((await session.execute(_MEMORY_STALL)).mappings().first() or {})
    except Exception:  # noqa: BLE001
        memory = {}
    return {
        "status": "ok",
        "version": settings.git_sha,
        "queues": queues,
        "dead_total": sum(q["dead"] for q in queues.values()),
        "memory": memory,
    }


@router.get("/health/synthetic", dependencies=[Depends(require_health_token)], include_in_schema=False)
async def health_synthetic(
    response: Response, session: AsyncSession = Depends(get_session)
) -> dict[str, Any]:
    """합성 — 의존성(DB·LLM) 능동 점검. 실제 유저·통계·일기 미오염(유저 자체가 없음).

    LLM은 대화 경로처럼 추론을 끄고(reasoning "none") SDK 재시도 없이 `synthetic_llm_timeout_s` 안에서
    부른다. 성공(예외 없음)=up — 빈 텍스트도 도달은 정상으로 보고 `empty`로만 알린다. 지연은 성공·실패
    모두 `latency_ms`로 남긴다. 하나라도 down이면 503.
    """
    response.headers["Cache-Control"] = "no-store"
    out: dict[str, Any] = {"version": settings.git_sha}
    ok = True

    t0 = time.monotonic()
    try:
        # 공개본: 실제 SQL은 생략했다.
        await session.execute(text("[공개본에서는 SQL 본문을 생략함: DB 연결 확인(SELECT 1)]"))
        out["db"] = {"status": "ok", "latency_ms": int((time.monotonic() - t0) * 1000)}
    except Exception:  # noqa: BLE001
        out["db"] = {"status": "down"}
        ok = False

    if settings.synthetic_check_llm:
        t1 = time.monotonic()
        limit = settings.synthetic_llm_timeout_s
        try:
            # 정상 경로는 SDK가 limit에서 끊는다. 바깥 wait_for는 그 밖의 지연까지 끊는 백스톱이다.
            res = await asyncio.wait_for(
                llm.generate(
                    ["헬스 점검용. 짧게 답해."],
                    [{"role": "user", "content": "ping"}],
                    max_tokens=32,
                    reasoning_effort="none",
                    timeout=limit,
                    sdk_retries=False,
                ),
                timeout=limit + 1.0,
            )
            out["llm"] = {
                "status": "ok",
                "latency_ms": int((time.monotonic() - t1) * 1000),
                "empty": not (res.text or "").strip(),
            }
        except Exception as e:  # noqa: BLE001  # 도달 실패·상한 초과 → down
            out["llm"] = {
                "status": "down", "error": type(e).__name__,
                "latency_ms": int((time.monotonic() - t1) * 1000),
            }
            ok = False
    else:
        out["llm"] = {"status": "skipped"}

    if not ok:
        response.status_code = 503
    out["status"] = "ok" if ok else "down"
    return out


@router.get("/health/banners", dependencies=[Depends(require_health_token)], include_in_schema=False)
async def health_banners(request: Request, response: Response) -> dict[str, Any]:
    response.headers["Cache-Control"] = "no-store"
    catalog = getattr(request.app.state, "banner_catalog", None)
    topics = getattr(request.app.state, "topic_catalog", None)
    if catalog is None or topics is None:
        response.status_code = 503
        return {"status": "unavailable", "version": settings.git_sha}
    return {"status": "ok", "revision": catalog.revision,
            "topic_revision": topics.revision,
            "enabled": catalog.manifest.enabled, "version": settings.git_sha}
