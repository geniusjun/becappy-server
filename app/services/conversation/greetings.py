"""선발화(캐피가 먼저 말 걸기) — LLM 대신 코드 프리셋에서 랜덤 픽.

캐피 성격상 개인화가 오히려 캐릭터를 깨므로(먼저 캐묻지 않음) 프리셋이 맞다.
비용·지연 0, 톤 완전 통제. 온보딩만 유저 닉네임을 부르며, 한글 받침에 맞춰
호격(아/야)·되받기(이라고/라고) 조사를 자동으로 붙인다.
"""
from __future__ import annotations

import random

from app.services.common import i18n

CONTEXTS = {"onboarding", "home_enter", "morning", "evening", "comeback"}


def vocative(name: str) -> str:
    """이름 호격 — 받침 있으면 '아', 없으면 '야'. 비한글은 이름 그대로."""
    if not name:
        return ""
    last = name[-1]
    if "가" <= last <= "힣":
        return name + ("아" if (ord(last) - 0xAC00) % 28 else "야")
    return name


def quote_ira(name: str) -> str:
    """이름 되받기 — 받침 있으면 '이라고', 없으면 '라고'. 비한글은 이름 그대로(조사 미부착)."""
    if not name:
        return ""
    last = name[-1]
    if "가" <= last <= "힣":
        return name + ("이라고" if (ord(last) - 0xAC00) % 28 else "라고")
    return name


def copula(name: str) -> str:
    """서술격 조사 — 받침 있으면 '이야', 없으면 '야'. ("이름은 '지훈'이야" / "'지호'야")

    프롬프트에 이름을 박을 때 쓴다. 지시문 자체가 조사를 틀리면 캐피도 따라 틀린다.
    비한글 이름(Alex 등)엔 한국어 조사를 붙이지 않는다 — 'Alex야' 같은 어색한 결합 방지.
    """
    if not name:
        return ""
    last = name[-1]
    if "가" <= last <= "힣":
        return name + ("이야" if (ord(last) - 0xAC00) % 28 else "야")
    return name


def with_wa(name: str) -> str:
    """동반 조사 — 받침 있으면 '과', 없으면 '와'. ("서준과" / "지호와"). 비한글은 이름 그대로."""
    if not name:
        return ""
    last = name[-1]
    if "가" <= last <= "힣":
        return name + ("과" if (ord(last) - 0xAC00) % 28 else "와")
    return name


def subject(name: str) -> str:
    """주격 조사 — 받침 있으면 '이', 없으면 '가'. ("서준이" / "지호가")"""
    if not name:
        return ""
    last = name[-1]
    if "가" <= last <= "힣":
        return name + ("이" if (ord(last) - 0xAC00) % 28 else "가")
    return name


# {ira}=이름 되받기, {voc}=이름 호격. 온보딩(첫 만남)은 닉네임을 부른다(온보딩 후라 항상 있음).
# 공개본: 실제 문구/목록은 생략했다.
_ONBOARDING = ["[공개본에서는 문구를 생략함: 온보딩 첫인사(ko)]"]
# home_enter는 유저가 그날 처음 들어온 시각에 맞춰 고른다(하루 1회 발급이라 버킷도 1회 확정).
# {subj}=주격 이름(서준이/지호가) 치환.
# 공개본: 실제 문구/목록은 생략했다.
_HOME_BY_TIME = {b: ["[공개본에서는 문구를 생략함: 시간대별 첫인사(ko)]"] for b in ("dawn", "morning", "day", "evening", "night")}
# 공개본: 실제 문구/목록은 생략했다.
_POOLS = {c: ["[공개본에서는 문구를 생략함: 상황별 첫인사(ko)]"] for c in ("morning", "evening", "comeback")}


def time_bucket(hour: int) -> str:
    """로컬 시각 → home_enter 인사 버킷. 하루 경계(04:00)와 맞춰 새벽부터 시작한다."""
    if 4 <= hour <= 6:
        return "dawn"
    if 7 <= hour <= 10:
        return "morning"
    if 11 <= hour <= 16:
        return "day"
    if 17 <= hour <= 20:
        return "evening"
    return "night"  # 21~03


def _personalize(tpl: str, nickname: str | None) -> str:
    """{subj}=주격 이름, {voc}=호격 이름 치환. 닉네임 없으면 '너'로(온보딩 후라 보통 있음)."""
    n = nickname or "너"
    return tpl.format(subj=subject(nickname) or "너", voc=vocative(n), name=n)


# 영어 유저용 선발화(profile.language != 'ko') — 한글 조사 무관, 이름은 {name} 그대로.
# 공개본: 실제 문구/목록은 생략했다.
_ONBOARDING_EN = ["[Copy omitted in the public copy: onboarding greeting (en)]"]
# 공개본: 실제 문구/목록은 생략했다.
_HOME_BY_TIME_EN = {b: ["[Copy omitted in the public copy: time-of-day greeting (en)]"] for b in ("dawn", "morning", "day", "evening", "night")}
# 공개본: 실제 문구/목록은 생략했다.
_POOLS_EN = {c: ["[Copy omitted in the public copy: context greeting (en)]"] for c in ("morning", "evening", "comeback")}


# 일본어 선발화 풀 — 한글 받침 조사가 필요 없어 영어와 같은 {name} 치환 방식.
# 공개본: 실제 문구/목록은 생략했다.
_ONBOARDING_JA = ["[公開版では文言を省略: オンボーディングの挨拶(ja)]"]
# 공개본: 실제 문구/목록은 생략했다.
_HOME_BY_TIME_JA = {b: ["[公開版では文言を省略: 時間帯別の挨拶(ja)]"] for b in ("dawn", "morning", "day", "evening", "night")}
# 공개본: 실제 문구/목록은 생략했다.
_POOLS_JA = {c: ["[公開版では文言を省略: 状況別の挨拶(ja)]"] for c in ("morning", "evening", "comeback")}

# 비한국어 버킷 → (온보딩, 시간대별, 일반풀, 온보딩 무명 폴백, 이름 없을 때 대명사).
_NONKO_POOLS = {
    "en": (
        _ONBOARDING_EN, _HOME_BY_TIME_EN, _POOLS_EN,
        "[Copy omitted in the public copy: unnamed onboarding greeting (en)]", "you",
    ),
    "ja": (
        _ONBOARDING_JA, _HOME_BY_TIME_JA, _POOLS_JA,
        "[公開版では文言を省略: 名前なしのオンボーディング挨拶(ja)]", "あなた",
    ),
}


def _pick_nonko(bucket: str, context: str, nickname: str | None, hour: int | None) -> str:
    """비한국어 선발화 — 버킷(en·ja) 풀에서 픽. 조사 없이 이름 그대로 치환."""
    onboarding, by_time, pools, noname, you = _NONKO_POOLS[bucket]
    if context == "onboarding":
        if not nickname:
            return noname
        return random.choice(onboarding).format(name=nickname)
    if context == "home_enter":
        pool = by_time[time_bucket(hour if hour is not None else 12)]
    else:
        pool = pools[context]
    tpl = random.choice(pool)
    return tpl.format(name=nickname or you) if "{" in tpl else tpl


def pick(
    context: str, nickname: str | None = None, hour: int | None = None, language: str | None = None
) -> str:
    """context별 프리셋에서 하나 선택. home_enter만 시각에 따라 풀이 갈린다(hour 없으면 낮).

    언어 버킷별로 갈린다: ko=받침 조사 경로, 그 외(en·ja)=이름 그대로 치환. 지원 밖 언어는
    en 버킷으로 폴백(i18n.resolve).
    """
    bucket = i18n.resolve(language)
    if bucket != "ko":
        return _pick_nonko(bucket if bucket in _NONKO_POOLS else "en", context, nickname, hour)
    if context == "onboarding":
        if not nickname:  # 온보딩은 닉네임 확정 후라 정상 경로엔 안 오지만, 안전 폴백.
            return "[공개본에서는 문구를 생략함: 이름 없는 온보딩 첫인사(ko)]"
        tpl = random.choice(_ONBOARDING)
        return tpl.format(ira=quote_ira(nickname), voc=vocative(nickname))
    if context == "home_enter":
        pool = _HOME_BY_TIME[time_bucket(hour if hour is not None else 12)]
    else:
        pool = _POOLS[context]
    tpl = random.choice(pool)
    return _personalize(tpl, nickname) if "{" in tpl else tpl
