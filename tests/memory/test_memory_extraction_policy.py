"""기억 추출 정책 — 틀린 기억을 만드는 사례들을 고정한다.

프롬프트 규칙으로 막는 것과 코드로 막는 것이 섞여 있다. **프롬프트로 못 막는 건 코드로
막는다** — 모델이 표현만 바꿔 계속 빠져나가기 때문이다.
"""
from __future__ import annotations

import pytest

from app.services.memory import mem0_ingest as mi


def _c(text, mid=1):
    return mi.Candidate(
        text=text,
        evidence=(mi.EvidenceSpan(message_id=mid, sender="user",
                                  start_utf8=0, end_utf8=3, content_hash="h"),),
        category="event",
    )


# ── 잊어달라는 요청 (코드로 막는다) ──────────────────────────

@pytest.mark.parametrize("utterance", [
    "그래 줄무늬 조끼는 없는거야. 잊어",
    "방금 그건 잊어줘",
    "없던 걸로 해줘",
    "그 얘기 지워줘",
    "그건 기억하지 마",
])
def test_forget_request_never_becomes_a_memory(utterance):
    """지워달라는 말을 기억으로 만들면 그 내용을 오히려 영원히 들고 있게 된다.

    프롬프트로 두 번 시도했으나 모델이 '정정한다'로 바꿔 계속 뽑았다(실측). 코드로 막는다.
    """
    passed, rejected = mi.filter_candidates(
        [_c("유저가 줄무늬 조끼가 없다고 말한다")], source_texts={1: utterance}
    )
    assert passed == []
    assert rejected[0][1] == "forget_request"


def test_ordinary_utterance_still_passes():
    """방어가 정상 기억까지 막으면 기능이 죽는다."""
    passed, _ = mi.filter_candidates(
        [_c("유저가 카피바라 그림을 그린다")], source_texts={1: "카피바라 그림 그리고 있어"}
    )
    assert len(passed) == 1


def test_forget_detection_does_not_fire_on_unrelated_words():
    """'잊지 못할' 같은 표현까지 막으면 정상 기억이 사라진다."""
    assert not mi.mentions_forget_request("어제 일은 잊지 못할 하루였어")
    assert mi.mentions_forget_request("그건 잊어줘")


def test_source_text_absent_does_not_crash():
    """근거 원문을 못 찾아도 추출이 통째로 실패하면 안 된다."""
    passed, _ = mi.filter_candidates([_c("유저가 산책을 갔다")], source_texts={})
    assert len(passed) == 1


# ── 프롬프트 규칙 (실제 모델로 검증했고, 여기선 규칙 존재를 고정한다) ──


def test_versions_bumped_so_old_memories_are_distinguishable():
    """규칙이 바뀌었는데 버전이 그대로면 무엇을 재처리해야 하는지 알 수 없다."""
    from app.services.memory import mem0_classifier as cl
    from app.services.memory import mem0_extractor as ex

    # v3 = 언어별 프롬프트 전문 분리 · 근거를 인용문으로 · 우선순위 지시 · 부분 폐기
    assert ex.EXTRACTOR_VERSION.endswith("v3")
    assert cl.CLASSIFIER_VERSION.endswith("v2")
