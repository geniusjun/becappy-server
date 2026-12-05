"""서버 푸시 문구 — 문구 id × 언어. DB 접근 없음(greetings.py 선례).

분기(갈래·경우 판정)는 notify.py가 소유하고, 여기는 문구만 안다. 언어는 i18n.pick
(미지원 언어는 en 폴백).
한국어는 확정 문구를 사용하며 영어·일본어는 같은 id의 뜻을 현지화한다.

- 제목은 모든 언어에서 앱 이름 `BeCappy`(루틴 푸시만 문구별 제목).
- 저녁 대화(c.*)는 캐피가 직접 하는 말: 1인칭 반말, 쉼표·이모지 없음, ko는 마침표도 없음.
  누르면 같은 본문이 대화창 첫마디가 된다(chat.get_greeting) — 문구 id로 다시 찾는다.
- 루틴(rm.*, rr)은 앱이 하는 말: 해요체, 제목 끝 이모지 하나. 스트릭은 이미 이어 온 기록이
  깨지지 않게 하라는 뜻으로만 쓴다.
- 대화 갈래별 문구 수는 사용자 확정값 — test_push_copy._POOL_SIZES가 기준.
"""
from __future__ import annotations

import random

from app.services.common import i18n

TITLE = "BeCappy"

# 저녁 대화 갈래 키 — notify._category가 반환하는 값.
MORE_CHAT = "more_chat"            # 오늘(활동일) 대화함
FIRST_TOUCH = "first_touch"        # 가입 후 아직 첫 대화 전
DEFAULT_RECENT = "default_recent"  # 마지막 대화 1~2일 전
DEFAULT_MISSING = "default_missing"  # 3~6일
DEFAULT_LONG = "default_long"      # 7일+, 또는 대화 없이 가입 8일+

CATEGORIES: tuple[str, ...] = (MORE_CHAT, FIRST_TOUCH, DEFAULT_RECENT, DEFAULT_MISSING, DEFAULT_LONG)

FALLBACK = "c.fallback"  # 갈래 판단 실패 시 — 어떤 상태에도 거짓이 되지 않는 말

# 공개본: 실제 문구/목록은 생략했다.
_CHAT: dict[str, dict[str, str]] = {
    v: {"ko": "[공개본에서는 문구를 생략함: 저녁 대화 푸시]", "en": "[Copy omitted in the public copy: evening chat push (en)]", "ja": "[公開版では文言を省略: 夜の会話プッシュ(ja)]"}
    for v in ("c.more.1", "c.more.2", "c.more.3", "c.more.4", "c.more.5", "c.more.6", "c.first.1", "c.first.2", "c.first.3", "c.recent.1", "c.recent.2", "c.recent.3", "c.recent.4", "c.recent.5", "c.missing.1", "c.missing.2", "c.missing.3", "c.missing.4", "c.missing.5", "c.missing.6", "c.missing.7", "c.long.1", "c.long.2", "c.long.3", FALLBACK)
}

_CHAT_PREFIX = {
    MORE_CHAT: "c.more.",
    FIRST_TOUCH: "c.first.",
    DEFAULT_RECENT: "c.recent.",
    DEFAULT_MISSING: "c.missing.",
    DEFAULT_LONG: "c.long.",
}
_POOLS: dict[str, tuple[str, ...]] = {
    category: tuple(v for v in _CHAT if v.startswith(prefix)) for category, prefix in _CHAT_PREFIX.items()
}

# 공개본: 실제 문구/목록은 생략했다.
_ROUTINE_BODY = {"ko": "[공개본에서는 문구를 생략함: 루틴 아침 푸시 본문]", "en": "[Copy omitted in the public copy: routine morning push body (en)]", "ja": "[公開版では文言を省略: ルーティン朝プッシュ本文(ja)]"}

# 루틴 아침 요일 제목 — isoweekday 순서(월=1 … 일=7).
WEEKDAYS: tuple[str, ...] = ("rm.mon", "rm.tue", "rm.wed", "rm.thu", "rm.fri", "rm.sat", "rm.sun")
ROUTINE_BREAK = "rm.break"
ROUTINE_RISK = "rr"

# 공개본: 실제 문구/목록은 생략했다.
_ROUTINE: dict[str, dict[str, tuple[str, str]]] = {
    v: {lang: ("[공개본에서는 문구를 생략함: 루틴 푸시 제목]", body) for lang, body in _ROUTINE_BODY.items()}
    for v in (*WEEKDAYS, ROUTINE_BREAK, ROUTINE_RISK)
}

# 공개본: 실제 문구/목록은 생략했다.
_DIARY = {"ko": "[공개본에서는 문구를 생략함: 새 일기 푸시]", "en": "[Copy omitted in the public copy: new diary push (en)]", "ja": "[公開版では文言を省略: 新しい日記プッシュ(ja)]"}


def pick(category: str) -> str:
    """대화 갈래 안에서 문구 id 하나를 무작위로."""
    return random.choice(_POOLS[category])


def chat_body(variant: str, language: str | None) -> str | None:
    """대화 문구 id의 본문. 대화 문구가 아니면 None(첫마디 이어 주기가 쓴다)."""
    table = _CHAT.get(variant)
    return i18n.pick(table, language) if table else None


def chat(variant: str, language: str | None) -> tuple[str, str]:
    return TITLE, i18n.pick(_CHAT[variant], language)


def routine(variant: str, language: str | None, *, n: int = 0, lost: int = 0) -> tuple[str, str]:
    title, body = i18n.pick(_ROUTINE[variant], language)
    return title.format(n=n, lost=lost), body


def diary(language: str | None) -> tuple[str, str]:
    return TITLE, i18n.pick(_DIARY, language)
