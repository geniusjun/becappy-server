"""도구를 언제 부르는가 — 규칙이 한 곳에 있고 모든 도구에 걸린다."""
from __future__ import annotations

import pytest


# ── 회상 켜짐 판정은 언어별이어야 한다 ────────────────────────
#
# 같은 내용에 영어는 글자가 3배쯤 든다. 한국어 기준(6글자)을 그대로 쓰면 영어의 `sounds good`·
# `good morning` 같은 호응이 전부 회상을 켜고, 일본어는 반대로 되짚는 말을 놓친다.
@pytest.mark.parametrize("q,expected", [
    ("hi", False), ("haha okay", False), ("sounds good", False), ("good morning", False),
    ("what did I tell you about my job?", True), ("do you remember my dog?", True),
    ("I went to the gym and it was really tough today", True),
])
def test_needs_recall_english(q, expected):
    from app.services.memory import mem0_recall
    assert mem0_recall.needs_recall(q) is expected


@pytest.mark.parametrize("q,expected", [
    ("うん", False), ("そうだね", False), ("おはよう", False),
    ("彼女の名前", True), ("昨日の話", True), ("何食べたっけ", True),
])
def test_needs_recall_japanese(q, expected):
    from app.services.memory import mem0_recall
    assert mem0_recall.needs_recall(q) is expected


@pytest.mark.parametrize("q,expected", [
    ("안녕", False), ("ㅇㅇ", False),
    ("서윤이?", True), ("내 루틴 뭐있었지?", True), ("오늘 힘들었어", True),
])
def test_needs_recall_korean_unchanged(q, expected):
    from app.services.memory import mem0_recall
    assert mem0_recall.needs_recall(q) is expected


def test_needs_recall_picks_the_rule_by_script_not_by_profile_language():
    """프로필이 `en`인데 한국어로 말하는 사람이 있다.

    프로필 언어로 규칙을 고르면 그 사람의 한국어 문장이 영어 낱말 수 기준으로 판정돼
    되짚는 말을 놓친다. 그래서 `needs_recall`은 언어를 아예 받지 않는다.
    """
    import inspect
    from app.services.memory import mem0_recall
    assert list(inspect.signature(mem0_recall.needs_recall).parameters) == ["query"]
    # 같은 글에 대해 판정은 하나뿐이다 — 프로필이 무엇이든 결과가 갈리지 않는다.
    assert mem0_recall.needs_recall("오늘 진짜 힘들었어") is True
    assert mem0_recall.needs_recall("haha okay") is False
