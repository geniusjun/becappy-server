"""v2 기억 회상 — 벡터 검색 결과를 registry 상태로 거른다.

**벡터 검색만으로는 안 된다.** mem0는 candidate-add-only라 과거와 현재의 상반된 기억이 벡터
저장소에 함께 남는다. provider 삭제는 늦어질 수 있고 실패할 수도 있다. 그래서 "지금 유효한
기억이 무엇인가"의 판정은 registry가 갖고, 검색 결과는 **반드시 그 판정을 통과해야** 한다.

거르지 않으면 사용자가 "이제 회사 안 다녀"라고 말한 뒤에도 캐피가 예전 직장을 계속 꺼낸다.

`ambiguous`는 버리지 않는다. consolidation이 어느 쪽이 현재인지 판정하지 못한 상태이고,
그건 "모른다"이지 "없다"가 아니다. 양쪽을 발생 시각과 함께 넘겨 캐피가 단정하지 않게 한다.

**이 모듈은 예외를 올리지 않는다.** 회상은 대화의 보조지 전제가 아니다. provider가 죽었다고
대화가 죽으면 안 되므로 실패는 빈 목록이다.
"""
from __future__ import annotations

import logging
import re
import time
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone

from app.core.time_utils import reward_date_for
from app.services.common import i18n
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

_log = logging.getLogger("moly")

# 검색에 통과시키는 semantic 상태. 이 목록이 이 모듈의 전부다.
VISIBLE_STATUSES = ("active", "ambiguous")

# provider에서 넉넉히 받아 registry로 거른 뒤 상위 N개를 쓴다. 거르고 나서 모자라면
# 회상이 비니, 필터로 빠지는 몫을 감안해 더 많이 받는다.
_PROVIDER_FETCH = 40
DEFAULT_LIMIT = 8
# 이보다 오래 걸린 회상은 성공해도 단계별 소요를 WARNING으로 남긴다(정상 회상은 남기지 않는다).
# 동작은 바꾸지 않는다 — 느린 회상이 임베딩·벡터 검색·registry 중 어디서 생기는지 가르는 계측이다.
SLOW_RECALL_WARN_S = 1.0

# 거친 상한. 이것만으로는 **부족하다** — 아래 RELEVANCE_MARGIN 설명 참고.
MAX_DISTANCE = 0.90

# 가장 가까운 기억으로부터 이만큼 안쪽만 남긴다.
#
# **절대 임계값은 원리적으로 안 된다.** 짧거나 내용 없는 입력은 임베딩 공간 중심 근처에
# 놓여 모든 것과 적당히 가깝다. 측정한 예:
#     'ㅇㅇ'                 최소 거리 0.668   ← 의미 없는 입력이 더 '가깝다'
#     '여자친구랑 요즘 어때?'  최소 거리 0.726
# 절대값으로 자르면 'ㅇㅇ'이 기억을 더 많이 끌어온다. 그래서 **그 질의 안에서의 상대
# 거리**로 자른다. 질의가 흐릿하면 결과가 뭉쳐 있어 적게 남고, 뾰족하면 가까운 것만 남는다.
#
# **이 값은 검증되지 않았다.** 한 대화에서 나온 적은 기억 표본으로 고른 값이라 일반화할
# 근거가 없다. margin 0.08에서 '오늘 루틴 했어?'→루틴 3건, '여자친구랑 요즘 어때?'→
# 여자친구 관련 3건으로 맞았지만, **'안녕' 같은 내용 없는 발화에도 여전히 기억이 딸려온다**
# (2건). 벡터 유사도만으로는 "이 발화에 회상할 대상이 있는가"를 구분할 수 없다.
# 이건 임계값 조정으로 풀 문제가 아니며, golden set(회상 정답 200건)으로 재보고 정해야 한다.
RELEVANCE_MARGIN = 0.08

# margin과 무관하게 최소 이만큼은 남긴다.
#
# **margin만 쓰면 같은 주제 기억이 여럿일 때 정작 찾는 게 밀려난다.** 예:
#     "여자친구 이름 기억나?" → 여자친구 관련 3건이 앞을 채우고
#                              "내 여자친구 서윤이다"는 margin 밖으로 잘림
#     → 캐피가 "이름은 아직 들은 적이 없어"라고 답함
#
# margin을 느슨하게 해도 인사에 기억이 딸려오지 않는다 — 그 방어는 `needs_recall`이
# 따로 한다. margin은 회상하기로 정한 뒤 **긴 꼬리를 자르는 용도**일 뿐이다.
MIN_KEEP = 5


# 되짚는 발화의 표지. 이게 있으면 짧아도 회상한다("서윤이?" 4글자).
#
# **언어마다 따로 둔다.** 한국어 표지만 쓰면 영어·일본어에서 어긋난다 —
#    영어는 `sounds good`·`good morning` 같은 호응이 전부 회상을 켜고(글자 기준이 6이라),
#    일본어는 `彼女の名前`처럼 되짚는 말을 놓친다(표지가 없어서).
_LOOKBACK = {
    "ko": re.compile(
        r"[?？]|뭐|무슨|언제|어디|누구|얼마|어떻|어땠|했지|있었|였지|이었|"
        r"기억|어제|지난|전에|예전|아까|그때|저번|이름"
    ),
    "en": re.compile(
        r"[?？]|\bwh(at|en|ere|o|ich|y)\b|\bhow\b|\bremember\b|\bforget\b|"
        r"\brecall\b|\byesterday\b|\blast (week|time|night|month)\b|\bname\b|"
        r"\bbefore\b|\bearlier\b|\bago\b|\btold you\b|\bsaid\b",
        re.IGNORECASE,
    ),
    "ja": re.compile(
        r"[?？]|何|なに|いつ|どこ|誰|だれ|どう|どんな|いくら|"
        r"覚え|おぼえ|昨日|きのう|この前|前に|さっき|以前|去年|先週|名前"
    ),
}

# 표지가 없을 때 "되짚을 거리가 있는 길이인가"를 재는 기준.
#
# 한국어·일본어는 글자 하나가 담는 뜻이 많아 글자 수로 재도 된다. **영어는 안 된다** —
# 같은 내용에 글자가 3배쯤 들어서 6자 기준이면 `haha ok`(7자)도 통과한다. 영어는 낱말 수로 잰다.
#
# 어느 쪽으로 잴지는 **프로필 언어가 아니라 글자 종류로** 정한다. 프로필이 `en`인데
# 한국어로 말하는 사람이 있고, 그 반대도 된다. 눈앞의 글을 보고 정한다.
SHORT_TURN_CHARS = 6
SHORT_TURN_WORDS = 3

_CJK = re.compile(r"[가-힣ぁ-んァ-ヶ一-龯]")


def needs_recall(query: str) -> bool:
    """이 발화에 회상할 대상이 있는가.

    **벡터 거리로는 판정할 수 없다.** 짧거나 내용 없는 입력은 임베딩 공간 중심 근처에 놓여
    모든 것과 적당히 가깝다. 측정한 예:

        '안녕'(2자)              최소 거리 0.697
        'ㅇㅇ'(2자)              최소 거리 0.667   ← 의미 없는 입력이 더 '가깝다'
        '내 루틴 뭐있었지?'(10자)   최소 거리 0.623

    거리로 자르면 'ㅇㅇ'이 기억을 더 많이 끌어온다. '안녕' 한마디에 관계없는 기억이
    여러 건 프롬프트에 들어갈 수 있다. 그래서 **발화 자체**를 본다 —
    되짚는 표지가 있거나 충분히 길면 회상하고, 짧은 인사·호응은 넘긴다.
    """
    text = (query or "").strip()
    if not text:
        return False
    # 프로필 언어와 다른 언어로 말할 수 있으므로 표지는 전부 훑는다.
    for rx in _LOOKBACK.values():
        if rx.search(text):
            return True
    # 글자 종류로 재는 방식을 고른다. 한글·가나·한자가 있으면 글자 수, 없으면 낱말 수.
    if _CJK.search(text):
        return len(text) > SHORT_TURN_CHARS
    return len([w for w in text.split() if w]) > SHORT_TURN_WORDS


@dataclass(frozen=True, slots=True)
class Recalled:
    text: str
    status: str                      # active | ambiguous
    distance: float                  # cosine 거리 — **낮을수록 관련 있다**
    occurred_at: datetime | None     # 사건 시각(있으면). ambiguous 판단 근거로 보여준다
    conflict_group_id: uuid.UUID | None
    provider_memory_id: str | None = None

    @property
    def uncertain(self) -> bool:
        return self.status == "ambiguous"


# 벡터 id → registry. 상태 필터와 user 재검증을 **DB에서** 한 번에 한다.
# provider payload의 user_id는 adapter가 이미 봤지만, registry로 한 번 더 본다 —
# 벡터 저장소가 오염돼도 남의 기억이 프롬프트에 실리면 안 된다.
# 시점의 기준값은 **근거가 된 발화의 시각**이지 registry 행이 만들어진 시각이 아니다.
# `event_started_at`은 채우는 곳이 없는 컬럼이라(읽는 곳만 있다) 그것만 보면 항상
# `created_at`으로 떨어진다. 그런데 새 사용자를 넣을 때는 과거 대화 전체를 한 번에
# 옮기므로 그 사람의 registry 행 수백 개가 전부 같은 날이 된다 — 반년 전 얘기가
# "(오늘)"로 찍힌다.
# `mem0_registry_repo`가 쓰는 형태로 맞춰 같은 기준값을 보게 한다.
# 공개본: 실제 SQL은 생략했다.
_FILTER = text("[공개본에서는 SQL 본문을 생략함: 기억 상태·발생 시각으로 회상 후보 거르기]")


def _warn_if_slow(user_id: uuid.UUID, stages: dict[str, float], *, hits: int) -> None:
    """성공했지만 느린 회상의 단계별 누적 초를 남긴다. 단계 간 차이가 그 단계의 소요다."""
    total = max(stages.values(), default=0.0)
    if total >= SLOW_RECALL_WARN_S:
        _log.warning(
            "v2 회상 느림 — user=%s total=%.2fs stages=%s hits=%d",
            user_id, total, stages, hits,
        )


async def recall(
    session: AsyncSession,
    user_id: uuid.UUID,
    *,
    query: str,
    adapter,
    embed_query,
    collection_version: str = "v2",
    limit: int = DEFAULT_LIMIT,
    timeout: float = 3.0,
    trace: dict[str, float] | None = None,
    availability: dict[str, str] | None = None,
) -> list[Recalled]:
    """질의와 관련된 **현재 유효한** 기억. 실패하면 빈 목록이다.

    adapter·embed_query를 주입받는다 — 워커와 챗이 같은 코드를 쓰되 각자의 클라이언트를
    들고 있고, 테스트가 provider 없이 돌 수 있어야 한다.

    `trace`를 주면 끝난 단계마다 이 함수 시작부터의 누적 초를 채운다(embed_s → search_s →
    registry_s, 실패하면 failed_s·registry_failed_s). 호출측이 경계에서 회상을 끊은 뒤에도
    어느 단계까지 왔는지 로그로 남길 수 있다.
    """
    if availability is not None:
        availability["status"] = "ok"
    stages: dict[str, float] = trace if trace is not None else {}
    if not needs_recall(query):
        if availability is not None:
            availability["status"] = "skipped"
        # 인사·호응에 기억을 끌어오면 캐피가 뜬금없이 옛 얘기를 꺼낸다. 임베딩 호출도 아낀다.
        return []
    t0 = time.monotonic()

    def _mark(stage: str) -> None:
        stages[stage] = round(time.monotonic() - t0, 3)

    try:
        # 임베딩에도 **같은 예산**을 건다. 안쪽이 60초를 쓰면 경계의 wait_for가 걸리기 전에
        # 이미 마감을 넘긴다.
        vector = await embed_query(query, timeout=timeout)
        _mark("embed_s")
        hits = await adapter.search(
            vector, user_id=str(user_id), limit=_PROVIDER_FETCH, timeout=timeout
        )
        _mark("search_s")
    except Exception as e:  # noqa: BLE001  회상 실패가 대화를 막지 않는다
        if availability is not None:
            availability["status"] = "unavailable"
        _mark("failed_s")
        _log.warning("v2 회상 실패(빈 목록으로 진행) — user=%s stages=%s: %r", user_id, stages, e)
        return []
    if not hits:
        # 기억이 없는 사용자도 임베딩·검색은 똑같이 거친다. 느렸다면 여기서도 남긴다.
        _warn_if_slow(user_id, stages, hits=0)
        return []

    by_id = {h.id: h for h in hits}
    try:
        rows = (await session.execute(_FILTER, {
            "user_id": user_id,
            "collection_version": collection_version,
            "statuses": list(VISIBLE_STATUSES),
            "ids": list(by_id),
        })).all()
    except Exception as e:  # noqa: BLE001
        if availability is not None:
            availability["status"] = "unavailable"
        _mark("registry_failed_s")
        _log.warning("v2 회상 registry 조회 실패 — user=%s stages=%s: %r", user_id, stages, e)
        return []
    _mark("registry_s")
    _warn_if_slow(user_id, stages, hits=len(hits))

    out: list[Recalled] = []
    for pid, status, occurred_at, group in rows:
        hit = by_id.get(pid)
        if hit is None:
            continue
        body = (hit.payload or {}).get("text")
        if not body:
            # 본문은 provider payload가 갖는다. 없으면 보여줄 게 없다.
            continue
        out.append(Recalled(
            text=str(body), status=str(status), distance=float(hit.distance or 0.0),
            occurred_at=occurred_at, conflict_group_id=group, provider_memory_id=pid,
        ))

    # 거리 **오름차순** — 가까운 것이 먼저다. 같은 거리면 최근 사건을 앞에 둔다.
    out.sort(key=lambda r: (r.distance, -(r.occurred_at.timestamp() if r.occurred_at else 0)))
    if not out:
        return []
    # 상대 컷: 이 질의에서 가장 가까운 것 기준으로 자른다(절대값이 안 되는 이유는 위 주석).
    cut = min(out[0].distance + RELEVANCE_MARGIN, MAX_DISTANCE)
    kept = [r for r in out if r.distance <= cut]
    if len(kept) < MIN_KEEP:
        # 꼬리를 너무 많이 잘랐다. 절대 상한 안쪽에서 최소한은 채운다.
        kept = [r for r in out if r.distance <= MAX_DISTANCE][:MIN_KEEP]
    return kept[:limit]


# 어긋나는 기억을 보여줄 때의 안내. **언어별로 있어야 한다** — 영어 사용자에게 한국어
# 지시문이 가면 모델이 그 언어로 답할 수 있다.
_UNCERTAIN: dict[str, str] = {
    "ko": "(아래는 서로 어긋나는 기억이야. 어느 쪽이 지금인지 단정하지 말고, "
          "궁금하면 자연스럽게 물어봐.)",
    "en": "(These memories conflict. Do not assert which one is current; "
          "ask naturally if you want to know.)",
    "ja": "(以下は食い違う記憶。どちらが今かは断定せず、気になるなら自然に聞いて。)",
}


# 시점 표기 — **절대 날짜가 아니라 상대 표현**이다. 이유가 둘이다.
#   1. 페르소나 [날짜] 절이 "날짜나 요일을 숫자로 굳이 입에 올리진 마"라고 못 박는다.
#      프롬프트에 '2026-07-25'를 넣으면 캐피가 그 숫자를 그대로 말할 여지를 준다.
#   2. 사람은 "칠월 이십오일에"가 아니라 "저번에"로 떠올린다. 회상은 그쪽이 자연스럽다.
# 대화의 오늘/어제는 사용자 현지 달력 날짜 기준이다. 저장·할당량의 04시 활동일과 다르다.
_WHEN_LABELS: dict[str, dict[str, str]] = {
    "ko": {"today": "오늘", "yesterday": "어제", "days": "{n}일 전", "last_week": "지난주",
           "weeks": "{n}주 전", "last_month": "지난달", "months": "{n}달 전", "long_ago": "오래전",
           "unknown": "시점 모름"},
    "en": {"today": "today", "yesterday": "yesterday", "days": "{n} days ago",
           "last_week": "last week", "weeks": "{n} weeks ago", "last_month": "last month",
           "months": "{n} months ago", "long_ago": "a long time ago", "unknown": "time unknown"},
    "ja": {"today": "きょう", "yesterday": "きのう", "days": "{n}日前", "last_week": "先週",
           "weeks": "{n}週間前", "last_month": "先月", "months": "{n}か月前",
           "long_ago": "ずっと前", "unknown": "時期はわからない"},
}


def _when_label(occurred_at: datetime | None, today: date | None, tz_name: str, lang: str) -> str:
    """사건 시각 → 상대 표현. 기준일이 없으면 지금 시각으로 근사한다.

    표에 없는 언어는 `en`으로 떨어뜨린다 — `i18n.FALLBACK`과 같은 방향이다. 한국어로 떨어뜨리면
    영어 사용자에게 한국어 라벨이 가고, 모델이 그 언어로 답한다.
    """
    t = _WHEN_LABELS.get(lang, _WHEN_LABELS[i18n.FALLBACK])
    if occurred_at is None:
        return t["unknown"]
    try:
        then = reward_date_for(occurred_at, tz_name)
        base = today if today is not None else reward_date_for(datetime.now(timezone.utc), tz_name)
        d = (base - then).days
    except Exception:  # noqa: BLE001  회상 한 줄 때문에 대화가 죽으면 안 된다
        # `safe_zone`이 깨진 시간대를 이미 폴백하므로 여기까지 오는 건 시각 값 자체가
        # datetime이 아닐 때뿐이다. 그런 일이 생기면 모든 기억이 "시점 모름"으로 나가므로
        # 조용히 넘기지 않고 남긴다.
        _log.warning("시점 라벨 계산 실패 — 시점 모름으로 진행: %r", occurred_at, exc_info=True)
        return t["unknown"]
    if d <= 0:
        return t["today"]
    if d == 1:
        return t["yesterday"]
    if d < 7:
        return t["days"].format(n=d)
    if d < 14:
        return t["last_week"]
    if d < 30:
        return t["weeks"].format(n=d // 7)
    if d < 60:
        return t["last_month"]
    if d < 300:
        return t["months"].format(n=d // 30)
    # 300일을 넘기면 달로 세지 않는다. "12달 전"은 한국어로 어색하고, 이 나이의 기억은
    # 정확한 개월 수보다 "한참 됐다"가 대화에 맞다.
    return t["long_ago"]


def render_block(
    items: list[Recalled],
    *,
    language: str = "ko",
    today: date | None = None,
    tz_name: str = "Asia/Seoul",
) -> str:
    """프롬프트에 넣을 서버 소유 블록. 항목이 없으면 빈 문자열이다.

    **모든 항목에 시점을 붙인다.** ambiguous에만 붙이면 대부분인 확실한 기억이 시점 없이
    들어가 옛일이 지금 일로 말해진다(반년 전 얘기를 "지금 하고 있지"로 답한다).

    ambiguous는 **단정하지 않는 문장**으로 렌더한다. 캐피가 "너 회사 그만뒀잖아"라고
    말해버리면 틀렸을 때 사용자가 정정해야 하고, 그건 기억이 아니라 사고다.
    """
    if not items:
        return ""
    lang = i18n.resolve(language)
    sure = [i for i in items if not i.uncertain]
    unsure = [i for i in items if i.uncertain]

    def line(i: Recalled) -> str:
        return f"- ({_when_label(i.occurred_at, today, tz_name, lang)}) {i.text}"

    lines: list[str] = [line(i) for i in sure]
    if unsure:
        lines.append(_UNCERTAIN[lang])
        lines += [line(i) for i in unsure]

    header = {"ja": "[記憶]", "en": "[memory]"}.get(lang, "[기억]")
    return f"{header}\n" + "\n".join(lines)
