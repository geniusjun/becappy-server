"""consolidation classifier — 고정 스키마 판정 파서.

모델은 `independent | duplicate | supersedes | ambiguous`와 **비교 대상 id만** 낸다.
자유문 판정은 거부한다 — 그걸 받으면 validator가 검사할 대상 자체가 오염된다.

**신규↔신규와 신규↔기존을 한 번에 batch 판정한다.** memory마다 top-k와 classifier를 반복하면
호출 수가 후보 수만큼 늘고 판정이 서로 모순될 수 있다.

거부 정책은 추출기와 같다.
 · JSON이 아니거나 `edges`가 배열이 아니면 → 전량 거부
 · **edge 하나의 문제는 그 edge만 버린다.** 하나만 어긋나도 전량 거부하면 재시도 끝에
   잡이 죽고, 그 턴의 기억이 영원히 미판정으로 남는다(회상에서 아예 안 보인다)
"""
from __future__ import annotations

import json
import logging
import uuid

from app.services.common import i18n
from app.services.memory.mem0_consolidation import Edge, Verdict

_log = logging.getLogger("moly-worker")

# v2: 근사 중복 duplicate · 부정이 긍정을 supersedes.
CLASSIFIER_VERSION = "mem0-classifier-v2"

# 비교 대상 개수. 덩어리 하나가 후보를 최대 24건 만들므로 그에 맞춘다.
# 12였을 때는 직전 덩어리의 절반만 비교 대상에 들어왔다.
#
# 이 목록은 **턴 번호가 최근인 것**이지 의미가 비슷한 것이 아니다. 오래전에 한 얘기를 다시
# 하면 여기서는 중복으로 안 잡힌다.
MAX_EXISTING_CANDIDATES = 24

# 출력 상한. edge 하나가 UUID 두 개 + verdict라 대략 50토큰이다.
#
# 이 호출은 추론 모델(`model_utility`)로 돌기 때문에 **추론을 반드시 꺼야 한다**
# (`llm.generate(reasoning_effort="none")`). 안 끄면 추론 토큰이 이 상한에서 함께 빠져
# 답이 통째로 잘린다.
MAX_OUTPUT_TOKENS = 3_000


class ClassifierSchemaError(ValueError):
    """판정 출력을 통째로 못 믿는다 — 그래프 전체를 쓰지 않는다."""


# 공개본: 실제 문구/목록은 생략했다.
_KO = """[공개본에서는 프롬프트 본문을 생략함: 기억 관계 판정기(ko)]

[출력]
{"edges":[{"subject":"<id>","target":"<id>","verdict":"..."}]}

[verdict] independent | duplicate | supersedes | ambiguous

- 설명도 코드펜스도 붙이지 말고 JSON만 출력한다."""

# 공개본: 실제 문구/목록은 생략했다.
_EN = """[Prompt body omitted in the public copy: memory relation judge (en)]

[Output]
{"edges":[{"subject":"<id>","target":"<id>","verdict":"..."}]}

[verdict] independent | duplicate | supersedes | ambiguous

- Output only JSON. No prose, no code fences."""

# 공개본: 실제 문구/목록은 생략했다.
_JA = """[公開版ではプロンプト本文を省略: 記憶の関係判定(ja)]

[出力]
{"edges":[{"subject":"<id>","target":"<id>","verdict":"..."}]}

[verdict] independent | duplicate | supersedes | ambiguous

- 説明もコードフェンスも付けず、JSONだけを出力します。"""

_PROMPTS = {"ko": _KO, "en": _EN, "ja": _JA}

# 입력 라벨도 언어별로 둔다. 한국어 라벨을 비한국어 프롬프트에 섞으면 모델이 번역하려 든다.
_LABELS = {
    "ko": ("[신규]", "[기존]"),
    "en": ("[new]", "[existing]"),
    "ja": ("[新規]", "[既存]"),
}


def build_system(language: str | None = None) -> str:
    """판정기 system 프롬프트.

    **언어별로 전문이 다르다.** 기억 본문은 유저 언어로 저장되는데 비교 지시만 한국어면,
    한국어 어미 예시('~하려고 한다'와 '~하고 싶다')가 일본어·영어 기억에는 아무 도움이 안 된다.
    """
    return _PROMPTS.get(i18n.resolve(language), _PROMPTS[i18n.FALLBACK])


def render_pairs(
    new_items: list[tuple[uuid.UUID, str]],
    existing: list[tuple[uuid.UUID, str]],
    *,
    language: str | None = None,
) -> str:
    """판정 입력. 신규와 기존을 라벨로 구분해 한 번에 준다."""
    new_label, existing_label = _LABELS.get(i18n.resolve(language), _LABELS[i18n.FALLBACK])
    lines = [new_label]
    lines += [f"{i}: {t}" for i, t in new_items]
    if existing:
        lines.append("")
        lines.append(existing_label)
        lines += [f"{i}: {t}" for i, t in existing]
    return "\n".join(lines)


def parse(text: str, *, known_ids: set[uuid.UUID]) -> list[Edge]:
    """판정 출력 → edge 목록.

    **전량 거부는 출력을 통째로 못 믿을 때만** 한다. edge 하나의 문제는 그 edge만 버린다 —
    하나만 어긋나도 전량 거부하면 재시도 끝에 잡이 죽고, 그 턴의 기억은 영원히
    미판정으로 남아 회상에서 아예 안 보인다.
    """
    raw = (text or "").strip()
    if raw.startswith("```"):
        raw = raw.strip("`")
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw
    try:
        obj = json.loads(raw)
    except ValueError as e:
        raise ClassifierSchemaError(f"JSON 파싱 실패: {e}") from e
    if not isinstance(obj, dict):
        raise ClassifierSchemaError("최상위가 객체가 아니다")
    items = obj.get("edges")
    if not isinstance(items, list):
        raise ClassifierSchemaError("edges가 배열이 아니다")

    out: list[Edge] = []
    skipped: dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    for item in items:
        if not isinstance(item, dict):
            skip("not_an_object")
            continue
        try:
            subject = uuid.UUID(str(item["subject"]))
            target = uuid.UUID(str(item["target"]))
        except (KeyError, ValueError, TypeError):
            skip("bad_id")
            continue
        try:
            verdict = Verdict(item.get("verdict"))
        except ValueError:
            skip("bad_verdict")
            continue
        if subject not in known_ids or target not in known_ids:
            skip("unknown_id")
            continue
        out.append(Edge(subject=subject, target=target, verdict=verdict))
    if skipped:
        _log.info("판정 edge 일부 폐기 %s", skipped)
    return out
