"""배치 틱 — 15분 크론이 호출(멱등). 로컬 04:00 일기 생성(못 만든 일기는 현지 5시 네 틱에 이어 만들기)
/ 09:00 루틴·10:00 일기·20:00 저녁 푸시 + RC 웹훅 inbox 드레인."""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import func, select, text

from app.config import settings
from app.core.db import get_sessionmaker
from app.core.time_utils import activity_date_for
from app.models.profile import Profile
from app.models.revenuecat_event import RevenuecatEvent
from app.services.common import config_store
from app.services.journal import diary_generation
from app.services.messaging import notify, slack_notify
from app.services.billing import subscription
from app.services.quota.limits import effective_token_config

_RC_INBOX_BATCH = 200            # 틱당 처리할 pending 상한
_RC_DEP_RESERVED = _RC_INBOX_BATCH // 4  # dependency 예약 슬롯(=50) — 신규·재시도 다발에도 굶지 않게

_log = logging.getLogger("moly-worker")
DIARY_HOUR = 4  # 로컬 04:00 일기 생성
# 04시에 못 만든 일기(소프트 데드라인·타임아웃·실패·워커 중단)는 현지 5시 네 틱(05:00·05:15·05:30·05:45)에서
# 이어 만든다. 05:15에 큰 :45 묶음이 먼저 돌아 시간을 다 써 넘겨진 시간대도 뒤 틱이 받는다. 05:45는 그 시각의
# 마지막 틱이라 먼저 처리되는 묶음에 들어간다. 대상 날짜(어제)·클레임·이미 있는 일기 확인은 04시와 같다.
# 일기만 이어 만들고 푸시 등 다른 작업은 없다.
DIARY_CATCHUP_HOUR = DIARY_HOUR + 1
# 그 시각의 마지막 틱(현지 :45)에 걸린 시간대 묶음에 더 주는 시간(초). 기본 660+60 = 시작부터 720초.
_LAST_TICK_EXTRA_S = 60.0
ROUTINE_MORNING_HOUR = notify.ROUTINE_MORNING_HOUR  # 09:00 루틴 아침 푸시
MORNING_HOUR = notify.DIARY_MORNING_HOUR  # 10:00 아침 일기 푸시
EVENING_HOUR = notify.EVENING_HOUR  # 20:00 저녁 푸시(공지·스트릭 위기·대화 중 하나)


_KST = ZoneInfo("Asia/Seoul")

# 슬랙 요약용 저녁 카테고리 한국어 라벨(notify.EVENING_STAT_KEYS와 같은 키).
_EVENING_CATEGORY_KO = {
    "more_chat": "대화후",
    "first_touch": "첫인사",
    "default_recent": "일상",
    "default_missing": "그리움",
    "default_long": "오랜만",
    "fallback": "폴백",
    "override": "공지",
    "routine_risk": "스트릭 위기",
}
# 자주 보는 타임존의 한국어 나라 라벨(가독성용). 없으면 IANA 이름 그대로.
_TZ_KO = {
    "Asia/Seoul": "한국",
    "Europe/Prague": "체코",
    "Asia/Tokyo": "일본",
    "America/New_York": "미국(동부)",
    "America/Los_Angeles": "미국(서부)",
    "Europe/London": "영국",
}


def _is_diary_catchup(local: datetime) -> bool:
    """현지 5시 틱인지(05:00·05:15·05:30·05:45) — 04시에 못 만든 어제 일기를 이어 만드는 시각."""
    return local.hour == DIARY_CATCHUP_HOUR


def _zone_line(tz: str, now: datetime) -> str:
    """'한국(Asia/Seoul) 현지 04:00 · UTC+9' 형태. tz 이상 시 이름만."""
    try:
        local = now.astimezone(ZoneInfo(tz))
        off = local.utcoffset()
        offh = round(off.total_seconds() / 3600) if off else 0
        label = _TZ_KO.get(tz, tz)
        return f"{label}({tz}) 현지 {local:%H:%M} · UTC{offh:+d}"
    except Exception:  # noqa: BLE001  (잘못된 tz라도 요약은 나가야 함)
        return tz


def _build_summary(
    now: datetime, counts: dict, elapsed: float, active_tzs: set[str] | None = None
) -> str:
    """워커 틱 슬랙 요약 메시지 조립. 시각은 한국시간(KST) 우선 + UTC 병기.

    active_tzs = 이 틱에서 일기·아침·저녁을 실제로 처리한 유저들의 타임존(어느 나라 기준인지).
    """
    has_warn = counts["diary_failed"] > 0
    prefix = "⚠️ " if has_warn else ""
    ts_kst = now.astimezone(_KST).strftime("%Y-%m-%d %H:%M KST")
    ts_utc = now.strftime("%H:%M UTC")
    diary_fail = f", 실패 ⚠️ {counts['diary_failed']}건" if counts["diary_failed"] else ""
    lines = [f"{prefix}[워커 요약] {ts_kst} ({ts_utc})"]
    if active_tzs:
        zones = " / ".join(_zone_line(tz, now) for tz in sorted(active_tzs))
        lines.append(f"대상 타임존: {zones}")
    lines += [
        f"일기: {counts['diaries']}건 (개인 {counts['diary_llm']} / 프리셋 {counts['diary_preset']}"
        f" / 미발행 {counts['diary_none']}){diary_fail}",
        "기억: 상주 consumer 정규화 파이프라인",
        f"푸시: 루틴 아침 {counts.get('routine_morning', 0)}건 / 아침 일기 {counts['morning']}건"
        f" / 저녁 {counts['evening']}건",
        f"전체 유저 {counts['users']}명 | 소요 {elapsed:.1f}s",
    ]
    # 발송 실패 분류 — '저녁 N건'은 수락 유저 수라 전달률이 안 보인다. 무효 토큰(FCM 확정)과
    # 우리 쪽 원인(페이로드·설정)을 갈라 보여야 "푸시가 조용히 죽는" 상태를 채널에서 알 수 있다.
    # 실패가 하나도 없으면 줄을 추가하지 않는다(기존 요약 형식 그대로).
    # '무효 토큰 N'은 FCM이 무효로 확정한 전부(기본 설정에서 표시하지 않는 403 SENDER_ID_MISMATCH 포함),
    # '비활성 M'은 그중 실제로 표시한 행 수라 M ≤ N이다.
    invalid = counts.get("push_invalid_token", 0)
    other = counts.get("push_payload_error", 0) + counts.get("push_transient", 0)
    setup = counts.get("push_setup_error", 0)
    if invalid or other or setup:
        line = (
            f"푸시 실패: 무효 토큰 {invalid}건(비활성 {counts.get('push_invalidated', 0)}) / 기타 {other}건"
        )
        if setup:
            line += f" / ⚠️ 설정·인증 오류 {setup}건"
        lines.insert(len(lines) - 1, line)
    # 저녁 카테고리 분포 — 다양화가 실제로 작동하는지의 유일한 관측 출구.
    # 특정 카테고리 독식(예: 폴백 급증 = 신호 조회 장애)을 여기서 발견한다.
    if counts.get("evening"):
        dist = [
            f"{label} {counts.get(f'evening_{key}', 0)}"
            for key, label in _EVENING_CATEGORY_KO.items()
            if counts.get(f"evening_{key}", 0)
        ]
        if dist:
            lines.insert(len(lines) - 1, "저녁 분포: " + " / ".join(dist))
    if counts.get("routine_check_failed"):
        lines.append(f"⚠️ 루틴 판단 실패 {counts['routine_check_failed']}건 — 루틴 푸시 생략(워커 로그 확인)")
    if counts.get("timed_out"):
        lines.append(f"⚠️ 타임아웃 스킵: {counts['timed_out']}건")  # 멈춘 LLM/DB 신호(관측)
    if counts.get("deadline_skipped"):
        # 처리량이 틱 예산을 넘었다는 용량 신호 — 남은 유저는 다음 틱이 이어받는다(사용자 영향 없음).
        lines.append(f"⏱ 소프트 데드라인 도달 — 미처리 {counts['deadline_skipped']}명(다음 틱 인계)")
    if counts.get("tz_unresolvable"):
        lines.append(f"⚠️ 해석 불가 timezone {counts['tz_unresolvable']}종 — 그 tz 유저 전원 스킵")
    return "\n".join(lines)


async def _process_user(
    now: datetime, pid, cfg: dict, *,
    diary_policy: diary_generation.DiaryPolicy | None = None,
) -> dict:
    """유저 1명 처리 — 자기 세션(격리). 반환 = 이 유저 partial counts(+active_tz).

    유저별 독립 세션이라 한 유저의 롤백/실패가 다른 유저를 오염시키지 않는다.
    """
    out = {
        "diaries": 0, "diary_llm": 0, "diary_preset": 0, "diary_none": 0, "diary_failed": 0,
        "diary_skipped": 0, "memory_ok": 0, "memory_failed": 0, "morning": 0, "evening": 0,
        "routine_morning": 0, "routine_check_failed": 0, "diary_attempted": 0, "active_tz": None,
        "diary_catchup_existing": 0,
        **{k: 0 for k in notify.PUSH_STAT_KEYS},  # 발송 결과 분류(notify._account_push가 채움)
    }
    async with get_sessionmaker()() as session:
        p = await session.get(Profile, pid)
        if p is None:
            return out  # 틱 도중 탈퇴 — 스킵
        # tz 해석 방어 — 잘못된 timezone 하나가 배치를 무너뜨리지 않게.
        try:
            local = now.astimezone(ZoneInfo(p.timezone))
        except Exception as e:  # noqa: BLE001  # 잘못된/알 수 없는 IANA tz
            _log.warning("틱: 잘못된 timezone %r (user=%s) — 스킵: %r", p.timezone, pid, e)
            return out
        hour = local.hour
        catchup = _is_diary_catchup(local)
        try:
            if hour == DIARY_HOUR or catchup:
                # 05시도 활동일 경계(04:00) 뒤라 04시와 같은 "어제"가 나온다.
                target = activity_date_for(now, p.timezone) - timedelta(days=1)
                # 이어 만들기 대상은 대부분 04시에 이미 끝난 사용자다. 클레임 행을 쓰기 전에 읽기만으로
                # 거른다(일기 또는 미발행·원고 확정 결과가 있으면 끝). 아래 클레임·생성 함수의 재확인은 그대로.
                # 이 사용자는 일기 시도·스킵·처리 시간대로 세지 않는다(5시 네 틱마다 대부분이 여기로 오므로
                # 세면 관측 수치가 부풀려진다). 따로 diary_catchup_existing으로만 센다.
                if catchup and await diary_generation._diary_exists(session, pid, target):
                    out["diary_catchup_existing"] = 1
                    return out
                out["diary_attempted"] = 1
                out["active_tz"] = p.timezone
                if diary_policy is None:
                    raise RuntimeError("diary policy unavailable; generation stopped")
                # 워커 틱 중첩(15분 케이던스·재시도) 시 같은 (유저,날짜) 일기를 두 프로세스가 동시에
                # LLM 생성하지 않도록 커밋된 클레임 행으로 상호배제. 세션 advisory lock은
                # SQLAlchemy 커넥션 풀 반환·pgbouncer 트랜잭션 풀링과 안 맞아(내부 커밋 시 락이 다른
                # 커넥션으로 새거나 미지원) 클레임 방식을 쓴다. claimed_at 30분 만료로 크래시된 클레임은 회수.
                # 불변식: 만료(30분) ≫ worker_user_timeout_s(120s) — 살아있는 프로세스는 타임아웃돼
                # finally에서 자기 클레임을 먼저 지우므로, 만료 회수는 하드킬(죽은 프로세스)만 대상이다.
                # 공개본: 실제 SQL은 생략했다.
                claimed = (
                    await session.execute(
                        text(
                            "[공개본에서는 SQL 본문을 생략함: 일기 생성 클레임 획득(오래된 클레임만 ON CONFLICT DO UPDATE로 가져오기)]"
                        ),
                        {"u": pid, "d": target},
                    )
                ).scalar()
                await session.commit()  # 클레임 커밋 — 겹친 틱이 볼 수 있게(가시성)
                if claimed is None:
                    out["diary_skipped"] = 1  # 다른 프로세스가 신선한 클레임 보유 — 중복 LLM 방지
                else:
                    try:
                        result = await diary_generation.generate_for_user(
                            session, p, target, cfg, policy=diary_policy,
                        )
                        if result.get("created") and result.get("source") != "none":
                            out["diaries"] = 1
                            out["diary_llm" if result.get("source") == "llm" else "diary_preset"] = 1
                        elif result.get("source") == "none":  # 미발행 결과는 created=False
                            out["diary_none"] = 1
                            _log.info("일기 미발행 user=%s reason=%s", pid, result.get("reason"))
                        elif result.get("skipped"):
                            out["diary_skipped"] = 1  # 멱등 재실행 스킵(실패와 구분)
                        out["memory_ok"] = result.get("memory_ok", 0)
                        out["memory_failed"] = result.get("memory_failed", 0)
                    finally:
                        # 클레임 해제 — 성공 시 diary 행이 멱등 마커라 삭제 안전, 실패 시 다음 틱 재시도.
                        # generate는 내부 커밋 완료(별도 tx)라 rollback으로 aborted 상태 정리 후 삭제.
                        await session.rollback()
                        # 공개본: 실제 SQL은 생략했다.
                        await session.execute(
                            text("[공개본에서는 SQL 본문을 생략함: 일기 생성 클레임 해제]"),
                            {"u": pid, "d": target},
                        )
                        await session.commit()
            elif hour == ROUTINE_MORNING_HOUR:
                out["active_tz"] = p.timezone
                if await notify.notify_routine_morning(session, p, now=now, stats=out):
                    out["routine_morning"] = 1
            elif hour == MORNING_HOUR:
                out["active_tz"] = p.timezone
                if await notify.notify_morning(session, p, now=now, stats=out):
                    out["morning"] = 1
            elif hour == EVENING_HOUR:
                out["active_tz"] = p.timezone
                # now 주입(테스트 결정성) + stats=out(카테고리별 발송 카운트 — 관측).
                if await notify.notify_evening(session, p, now=now, stats=out):
                    out["evening"] = 1
        except Exception as e:  # noqa: BLE001  # 한 유저 실패가 배치를 멈추지 않게
            _log.exception("틱 처리 실패(user=%s hour=%s): %r", pid, hour, e)
            await session.rollback()
            if hour == DIARY_HOUR or catchup:
                out["diary_failed"] = 1
                # 사전 확인에서 실패해도 시도로 센다(실패 ≤ 시도).
                out["diary_attempted"] = 1
                out["active_tz"] = p.timezone
    return out


def _priority_drain_stmt():
    """우선순위 후보 select — 공정 정렬(신규→예외재시도→dependency_missing→received_at).

    분류 기준(스키마 추가 없이): 신규=last_error NULL. 예외 재시도=attempts>0(_record_retry가 증가).
    dependency_missing=attempts=0이면서 last_error 기록(_record_terminal은 attempts 불변). 이 순서로
    LIMIT을 채워 신규·예외재시도가 dependency 다발에 굶지 않게 보장한다.
    """
    return (
        select(RevenuecatEvent.event_id)
        .where(
            RevenuecatEvent.status == "pending",
            RevenuecatEvent.next_attempt_at <= func.now(),  # backoff 미도래 행 제외(rotation)
        )
        .order_by(
            RevenuecatEvent.last_error.is_(None).desc(),  # 1) 신규(오류 미기록)
            (RevenuecatEvent.attempts > 0).desc(),         # 2) 예외 재시도(attempts>0)
            RevenuecatEvent.next_attempt_at,               # 3) 재시도 예약 이른 순(rotation)
            RevenuecatEvent.received_at,                    # 4) 동률이면 오래된 순
        )
        .limit(_RC_INBOX_BATCH)
    )


def _dependency_quota_stmt():
    """dependency_missing 예약분 — 가장 오래된 순(aging). 신규·재시도가 매 틱 배치를 가득 채워도
    이 예약 슬롯(_RC_DEP_RESERVED)만큼은 항상 오래된 dependency가 선택돼 무기한 굶지 않는다.

    dependency_missing = attempts=0(재시도 아님) AND last_error 기록(신규 아님).
    """
    return (
        select(RevenuecatEvent.event_id)
        .where(
            RevenuecatEvent.status == "pending",
            RevenuecatEvent.attempts == 0,
            RevenuecatEvent.last_error.isnot(None),
            RevenuecatEvent.next_attempt_at <= func.now(),  # backoff 미도래 행 제외(rotation)
        )
        # 재시도 예약 이른 순 → 재-pending으로 밀린 행은 후순위, 미선택 dependency가 먼저(aging·rotation)
        .order_by(RevenuecatEvent.next_attempt_at, RevenuecatEvent.received_at)
        .limit(_RC_DEP_RESERVED)
    )


async def _select_pending_ids(session) -> list[str]:
    """이번 틱 처리 대상 event_id — 공정 선택.

    dependency 예약 슬롯을 먼저 확보(가장 오래된 dependency)한 뒤 나머지를 우선순위(신규→재시도→
    dependency)로 채운다. 신규·재시도가 배치를 초과해도 dependency는 예약분만큼 처리되고, dependency
    다발이 와도 나머지 슬롯이 신규·재시도로 채워져 어느 쪽도 굶지 않는다. 전체는 _RC_INBOX_BATCH 이하.
    """
    dep_ids = list((await session.execute(_dependency_quota_stmt())).scalars().all())
    prio_ids = list((await session.execute(_priority_drain_stmt())).scalars().all())
    dep_set = set(dep_ids)
    remaining = _RC_INBOX_BATCH - len(dep_ids)
    merged = dep_ids + [e for e in prio_ids if e not in dep_set][:remaining]
    return merged


async def _drain_rc_inbox(now: datetime) -> dict:
    """RC 웹훅 inbox 드레인 — pending 각각 독립 트랜잭션으로 process_event(이벤트별 격리)."""
    out = {"rc_processed": 0, "rc_failed": 0, "rc_pending": 0, "rc_exception": 0}
    # 1) pending 후보 처리 — 한 행씩 claim(FOR UPDATE SKIP LOCKED는 process_event 내부).
    # 공정 선택으로 양방향 starvation 방지: dependency 예약 슬롯(_RC_DEP_RESERVED)을 먼저 확보한 뒤
    # 나머지를 우선순위(신규→예외재시도→dependency)로 채운다. 신규·재시도가 배치를 초과해도 오래된
    # dependency가 예약분만큼 처리되고, dependency 다발이 와도 신규·재시도가 굶지 않는다.
    async with get_sessionmaker()() as s:
        ids = await _select_pending_ids(s)
    for eid in ids:
        async with get_sessionmaker()() as s:  # 이벤트별 독립 트랜잭션
            try:
                res = await subscription.process_event(s, eid)
                if res in ("handled", "no_op"):
                    out["rc_processed"] += 1
                elif res in ("permanent_failure", "transfer"):
                    out["rc_failed"] += 1
                elif res == "exception":
                    out["rc_exception"] += 1
                else:  # dependency_missing / skipped
                    out["rc_pending"] += 1
            except Exception as e:  # noqa: BLE001  # 한 이벤트 실패가 드레인을 멈추지 않게
                out["rc_exception"] += 1
                _log.warning("RC inbox 드레인 실패: %s", type(e).__name__)
                await s.rollback()

    return out



async def _relevant_timezones(now: datetime, unresolvable: set[str] | None = None) -> set[str]:
    """이 틱에서 일기/루틴 아침/아침 일기/저녁 시각(로컬 04·09·10·20시)과 일기 이어 만들기
    시각(로컬 5시 전체)에 걸리는 timezone 문자열 집합.

    판정은 전부 파이썬(ZoneInfo)이다 — SQL `AT TIME ZONE`은 금지: 이상 tz 문자열 1행이
    쿼리 전체를 에러로 죽여 **그날 일기·푸시가 전멸**한다. 여기서는 해석 실패 tz를 경고만
    남기고 제외한다. 해석 못 하는 tz의 사용자는 사용자별 처리에서도 건너뛰므로 결과는 같고,
    경고만 유저당이 아니라 tz당 1회로 남는다.
    """
    async with get_sessionmaker()() as s:
        tzs = list((await s.execute(select(Profile.timezone).distinct())).scalars().all())
    relevant: set[str] = set()
    for tz in tzs:
        if not tz:
            continue  # NOT NULL DEFAULT 'Asia/Seoul'이지만 방어
        try:
            local = now.astimezone(ZoneInfo(tz))
        except Exception as e:  # noqa: BLE001  # 잘못된/알 수 없는 IANA tz
            _log.warning("틱: 해석 불가 timezone %r — 이 tz 유저 전원 스킵: %r", tz, e)
            if unresolvable is not None:
                unresolvable.add(tz)  # 관측 출구(요약·헬스·일 1회 경보)
            continue
        if (
            local.hour in (DIARY_HOUR, ROUTINE_MORNING_HOUR, MORNING_HOUR, EVENING_HOUR)
            or _is_diary_catchup(local)
        ):
            relevant.add(tz)
    return relevant


async def _profile_id_batches(batch_size: int, tzs: set[str]):
    """프로필 id를 키셋 페이지네이션으로 배치 단위 yield — 전량 메모리 적재를 피한다.

    처리 시각에 걸린 timezone 유저만 뽑는다 — **문자열 동등만**(IN), tz 해석은
    _relevant_timezones가 파이썬에서 이미 끝냈다. 대부분의 틱은 tzs가 비어 이 함수에
    오지도 않는다(유휴 틱의 전 유저 순회 제거).
    """
    last = None
    while True:
        async with get_sessionmaker()() as s:
            q = (
                select(Profile.id)
                .where(Profile.timezone.in_(sorted(tzs)))
                .order_by(Profile.id)
                .limit(batch_size)
            )
            if last is not None:
                q = q.where(Profile.id > last)
            pids = list((await s.execute(q)).scalars().all())
        if not pids:
            return
        yield pids
        if len(pids) < batch_size:
            return
        last = pids[-1]


async def run_tick(now: datetime | None = None) -> dict[str, int]:
    """이번 틱 처리 건수(일기·아침·저녁).

    유저별 독립 세션 + 배치 페이지네이션 + 유저별 타임아웃 + 상한 동시성.
    한 유저의 지연·실패가 배치 전체를 막지 않는다. 동시성 상한은 config(기본 1=실질 순차).
    """
    now = now or datetime.now(timezone.utc)
    counts = {
        "diaries": 0, "diary_llm": 0, "diary_preset": 0, "diary_none": 0, "diary_failed": 0,
        "diary_skipped": 0,  # 이미 생성돼 스킵(멱등 재실행) — 실패와 구분(오탐 방지)
        # memory_*는 _process_user가 반환하지만 병합이 `k in counts`만 받아서, 여기 없으면
        # _emit_worker_health의 counts["memory_failed"]가 매 틱 KeyError → 데드맨 핑이 죽는다.
        "memory_ok": 0, "memory_failed": 0,
        "morning": 0, "evening": 0, "routine_morning": 0,
        "routine_check_failed": 0,  # 루틴 상태 판단 실패(루틴 푸시 생략·스트릭 위기는 대화로) — 관측
        # 저녁 카테고리별 카운트 — 병합이 `k in counts`라 여기 없으면 조용히 버려진다(위와 동일).
        **{f"evening_{c}": 0 for c in notify.EVENING_STAT_KEYS},
        # 발송 결과 분류(수락·무효 토큰·정리·페이로드·설정·일시) — 같은 이유로 여기 있어야 한다.
        **{k: 0 for k in notify.PUSH_STAT_KEYS},
        "diary_attempted": 0,  # DIARY_HOUR에 진입한 유저 수(생성·스킵·실패 합산)
        # 5시 이어 만들기에서 이미 어제 일기가 있어 바로 넘긴 유저 수. 시도·스킵·처리 시간대에는 넣지 않는다.
        "diary_catchup_existing": 0,
        "timed_out": 0,        # 유저별 타임아웃으로 스킵된 수(관측)
        "deadline_skipped": 0,  # 소프트 데드라인 뒤 건너뛴 유저 수(다음 틱 인계)
        "users": 0,
        "rc_processed": 0, "rc_failed": 0, "rc_pending": 0, "rc_exception": 0,  # RC inbox 드레인
    }
    active_tzs: set[str] = set()  # 이 틱에서 일기·아침·저녁을 처리한 유저 타임존(요약 표기용)
    start = time.monotonic()
    sem = asyncio.Semaphore(max(1, settings.worker_max_concurrency))
    timeout = settings.worker_user_timeout_s

    # 지금 처리 시각에 걸린 timezone이 하나도 없으면 유저 루프를 통째로 건너뛴다.
    # (counts["users"]는 "전체 유저"가 아니라 "후보 tz 유저" 수다.)
    tz_unresolvable: set[str] = set()
    tzs = await _relevant_timezones(now, tz_unresolvable)
    counts["tz_unresolvable"] = len(tz_unresolvable)
    # 해석 불가 tz 목록을 app_config에 기록 — /health/deep가 노출(워커는 틱마다 새 프로세스라 여기선 저장만).
    try:
        async with get_sessionmaker()() as s_tz:
            await config_store.set_config_value(
                s_tz, config_store.WORKER_TZ_UNRESOLVABLE_KEY, sorted(tz_unresolvable)
            )
    except Exception as e:  # noqa: BLE001  # 기록 실패가 배치를 멈추면 안 됨
        _log.warning("해석 불가 tz 기록 실패(무시): %r", e)
    if tzs:
        async with get_sessionmaker()() as s0:
            cfg = await effective_token_config(s0)
            try:
                diary_policy = await diary_generation.load_policy(s0)
            except Exception:  # noqa: BLE001
                await s0.rollback()
                diary_policy = None
                _log.error("일기 전환 설정 조회/검증 실패 — 이번 틱 일기 생성 중단")

        # 소프트 데드라인 — systemd 하드킬(TimeoutStartSec 14분) 전에 스스로 유저 루프를 멈춘다. 하드킬은
        # compose 클라이언트만 죽이고 컨테이너는 계속 돌아(로그 유실·요약/핑 누락) 다음 틱과 겹친다.
        # 남은 유저는 같은 시각의 다음 틱이, 04시 일기는 05시 이어 만들기가 받는다.
        # 시간대를 두 묶음으로 나눠 차례로 처리한다(상한은 둘 다 틱 시작부터 잰다).
        #  1) 그 시각의 마지막 틱(현지 :45)인 시간대 — 같은 시각에 이어받을 틱이 없어 먼저, soft+60초(720초)까지.
        #     현지 05:45(이어 만들기의 마지막 틱)인 시간대도 여기 들어간다.
        #     상한을 아예 없애면 안 된다: 04:15 KST에 다윈(04:45) 하나 때문에 같은 틱의 서울·도쿄
        #     전체가 무제한으로 돌다 14분에 하드킬된다. 서울·도쿄가 직접 :45일 때는 이 묶음이 가장 크다.
        #  2) 나머지 — soft(660초)까지.
        # 마지막 묶음에서 660초 뒤에 시작한 유저는 유저별 한도를 남은 시간으로 줄여 soft+user_timeout(780초)을
        # 넘겨 돌지 않게 한다. 그래서 뒤 단계(RC 처리·heartbeat·핑 5초)와 컨테이너 기동이
        # 14분(840초) 안에 그대로 들어간다.
        soft = settings.worker_tick_soft_deadline_s
        if soft > 0:
            last_cap, other_cap, hard_end = soft + _LAST_TICK_EXTRA_S, soft, soft + timeout
        else:
            last_cap = other_cap = hard_end = 0  # 0 = 비활성(상한 없음)
        last_tzs = {tz for tz in tzs if now.astimezone(ZoneInfo(tz)).minute >= 45}

        async def _guarded(pid, cap: float) -> dict:
            async with sem:  # 동시 실행 유저 수 상한
                limit = timeout
                if cap > 0:
                    elapsed = time.monotonic() - start
                    limit = min(timeout, hard_end - elapsed)
                    if elapsed > cap or limit <= 0:
                        return {"deadline_skipped": 1}
                try:
                    return await asyncio.wait_for(_process_user(now, pid, cfg, diary_policy=diary_policy), timeout=limit)
                except (asyncio.TimeoutError, TimeoutError):
                    if limit < timeout:
                        # 틱 실행 시간이 끝나 멈춘 것이지 멈춘 LLM/DB가 아니다 — 타임아웃 경보로 세지 않는다.
                        # 클레임은 _process_user의 finally가 지웠으므로 다음 틱(05시 이어 만들기 포함)이 받는다.
                        _log.warning("틱: 실행 시간 끝 — 유저 처리 중단(user=%s, %.0fs) — 다음 틱 인계", pid, limit)
                        return {"deadline_skipped": 1}
                    _log.warning("틱: 유저 처리 타임아웃(user=%s, %.0fs) — 스킵", pid, timeout)
                    return {"timed_out": 1}

        for group, cap in ((last_tzs, last_cap), (tzs - last_tzs, other_cap)):
            if not group:
                continue  # 빈 묶음은 조회하지 않는다
            async for pids in _profile_id_batches(settings.worker_batch_size, group):
                counts["users"] += len(pids)
                for r in await asyncio.gather(*(_guarded(pid, cap) for pid in pids)):
                    for k, v in r.items():
                        if k == "active_tz":
                            if v:
                                active_tzs.add(v)
                        elif k in counts:
                            counts[k] += v
        if counts["deadline_skipped"]:
            _log.warning(
                "틱: 소프트 데드라인(%.0fs) 도달 — 미처리 %d명(다음 틱 인계)",
                soft, counts["deadline_skipped"],
            )
        # 수락이 하나도 없는데 무효 토큰이 여럿이면 토큰보다 공통 원인(FCM·APNs 설정 등)일 수 있다.
        # 비활성 표시가 켜져 있으면 잘못된 표시일 수 있어 확인이 필요하다. 로그만 남긴다
        # (경보 정책 불변). 하한은 작은 타임존 틱에서 죽은 토큰 몇 개만 걸린 경우를 거르기 위한 것.
        if counts["push_invalid_token"] >= 10 and not counts["push_sent"]:
            _log.warning(
                "틱: FCM 수락 0건인데 무효 토큰 %d건(비활성 표시 %d건) — 공통 원인 의심, 표시 중이면 되돌리기 검토",
                counts["push_invalid_token"], counts["push_invalidated"],
            )

    # RC 웹훅 inbox 드레인 — 매 틱(15분). 유저 처리와 독립(전용 세션·이벤트별 트랜잭션).
    try:
        for k, v in (await _drain_rc_inbox(now)).items():
            counts[k] = counts.get(k, 0) + v
    except Exception as e:  # noqa: BLE001  # 드레인 실패가 배치 전체를 막으면 안 됨
        counts["rc_processor_error"] = 1
        _log.warning("RC inbox 드레인 틱 실패: %s", type(e).__name__)

    # 워커가 끝까지 돌았음을 매 틱 기록 — /health/deep의 stale(2h) 판정 근거.
    # DIARY_HOUR 블록 안에 있으면 하루 1회만 갱신돼 나머지 22시간이 오탐 stale이 된다.
    # (데드맨 핑은 결과 정상 여부로 별도, _emit_worker_health)
    try:
        async with get_sessionmaker()() as s_hb:
            await config_store.set_config_value(
                s_hb, config_store.WORKER_LAST_SUCCESS_KEY, now.isoformat()
            )
    except Exception as e:  # noqa: BLE001  # 기록 실패가 배치를 멈추면 안 됨
        _log.warning("워커 상태 기록 실패: %r", e)

    if now.hour == DIARY_HOUR:
        # 하루 1회(UTC 04:00 틱만): 해석 불가 tz 경보 — 15분마다 새 프로세스라 in-process dedup이 안 통한다.
        if tz_unresolvable and now.minute < 15:
            try:
                await slack_notify.alert(
                    "⚠️ 해석 불가 timezone " + ", ".join(sorted(tz_unresolvable))
                    + " — 해당 유저 일기·푸시 전원 스킵 중(컨테이너 tzdata/별칭 확인)",
                    dedup_key="tz_unresolvable",
                )
            except Exception as e:  # noqa: BLE001
                _log.warning("해석 불가 tz 경보 실패(무시): %r", e)

    elapsed = time.monotonic() - start

    # 틱 상세는 로그에 보존한다.
    # diary_attempted 기준이면 15분 케이던스에서 DIARY_HOUR 시간대마다 요약이 4번 나가고
    # 그중 3번은 _diary_exists skip이라 "일기 0건" — 감시 채널이 오탐으로 도배된다.
    # diary_none(tombstone)은 사용자 노출 0이라 요약 트리거에서 제외 — 지정본 없는 조용한 날에
    # 매 틱 요약이 나가 채널이 도배되는 걸 막는다(위 오탐 방지와 같은 취지).
    # 소프트 데드라인 도달은 처리 건수가 0이어도 로그에 남긴다(실패 경보와 구분).
    worked = (
        counts["diaries"] + counts["diary_failed"] + counts["morning"] + counts["evening"]
        + counts["routine_morning"] + counts["routine_check_failed"]
    )
    if worked + counts["deadline_skipped"] > 0:
        summary = _build_summary(now, counts, elapsed, active_tzs)
        _log.info("%s", summary)

    # --- 데드맨 핑(네트워크 — 세션 밖) ---
    # 최후 방어: 모니터링은 무슨 일이 있어도 배치 틱을 깨면 안 된다(일기·푸시는 이미 커밋됨).
    try:
        await _emit_worker_health(now, counts)
    except Exception as e:  # noqa: BLE001
        _log.warning("워커 헬스 emit 실패(무시): %s", type(e).__name__)

    return counts


async def _emit_worker_health(now: datetime, counts: dict) -> None:
    """데드맨 핑(결과 반영). best-effort(실패해도 워커 미중단).

    anomaly = 실패 카운트만으로 판정 — 멱등 재실행의 전원 스킵(diary_skipped)은 정상이라 제외(오탐 방지).
    유저 타임아웃(멈춘 LLM/DB)과 푸시 전면 장애도 이상이다. 푸시는 FCM 수락이 0건인데 토큰 문제가
    아닌 실패(설정·인증·일시·페이로드)가 하한 이상일 때만 본다 — 무효 토큰은 평시에도 매일 나온다.
    """
    timed_out = counts.get("timed_out", 0)
    push_sent = counts.get("push_sent", 0)
    push_failed = (
        counts.get("push_setup_error", 0) + counts.get("push_transient", 0)
        + counts.get("push_payload_error", 0)
    )
    push_outage = push_sent == 0 and push_failed >= settings.worker_push_outage_min
    anomaly = (
        counts["diary_failed"] > 0 or counts["memory_failed"] > 0 or timed_out > 0 or push_outage
    )
    if settings.worker_ping_url:
        url = settings.worker_ping_url + ("/fail" if anomaly else "")
        try:
            async with httpx.AsyncClient(timeout=5.0) as client:
                await client.get(url)
        except Exception as e:  # noqa: BLE001
            _log.warning("워커 데드맨 핑 실패: %r", e)
