"""트레이닝 채점 — 객관식은 원고 정답과 비교하고, 주관식은 규칙 검사 뒤 AI에 묻는다.

AI가 실패하거나 10초 안에 답하지 못하거나 형식이 깨지면 통과시킨다(연습을 막지 않는다).
AI에는 단계 내용과 답만 보낸다. 닉네임·계정 정보는 넣지 않는다(원장의 user_id는 원가 집계용).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import unicodedata
import uuid
from dataclasses import dataclass
from typing import Literal

from app.config import settings
from app.services.common import i18n
from app.services.providers import llm
from app.services.quota import usage_ledger
from app.services.content.training_catalog import TrainingStage

Judge = Literal["answer_key", "rule", "ai", "fallback"]

AI_DEADLINE_S = 10.0
PROMPT_VERSION = "training-grade-v4"
_HINT_MAX = 200
_COPY_MIN = 10  # 이야기 줄 일부를 옮긴 답으로 보는 최소 길이
_QUOTE_MIN = 4  # 힌트가 답을 옮겨 적은 것으로 보는 최소 길이

# 문장부호·숫자·단독 자모를 제외한 글자 수가 이보다 적으면 짧은 답이다.
_MIN_CHARS = {"ko": 2, "en": 4, "ja": 2}
_SHORT_HINT = {
    "ko": "조금 더 길게 써 볼까요?",
    "en": "Could you write a little more?",
    "ja": "もう少しくわしく書いてみませんか？",
}
_COPIED_HINT = {
    "ko": "이야기 속 문장 말고, 내 말로 써 보세요.",
    "en": "Try your own words instead of a line from the story.",
    "ja": "お話の文ではなく、自分の言葉で書いてみましょう。",
}
_DEFAULT_HINT = {
    "ko": "미션에 맞게 한 번 더 써 볼까요?",
    "en": "Could you try once more with the mission in mind?",
    "ja": "ミッションに合わせて、もう一度書いてみませんか？",
}
_LANGUAGE_NAME = {"ko": "Korean", "en": "English", "ja": "Japanese"}

_log = logging.getLogger("moly-backend")


@dataclass(frozen=True)
class Verdict:
    passed: bool
    judge: Judge
    hint: str | None = None


def grade_pick(stage: TrainingStage, option_id: str, language: str) -> Verdict:
    option = stage.option(option_id)
    if option is None:
        raise ValueError("unknown option")
    if option.correct:
        return Verdict(True, "answer_key")
    return Verdict(False, "answer_key", option.hint.pick(language))


def _bare(value: str) -> str:
    """비교용: NFC·대소문자 무시, 공백·문장부호 제거."""
    return "".join(
        c for c in unicodedata.normalize("NFC", value).casefold()
        if not c.isspace() and not unicodedata.category(c).startswith("P")
    )


def _copied(stage: TrainingStage, text: str, language: str) -> bool:
    answer = _bare(text)
    sources = [stage.mission.pick(language)]
    sources += [line.text.pick(language) for line in stage.lines if line.text]
    for source in map(_bare, sources):
        if answer == source or (len(answer) >= _COPY_MIN and answer in source):
            return True
    return False


def check_rules(stage: TrainingStage, text: str, language: str) -> Verdict | None:
    """AI 없이 가릴 수 있는 답. 걸리지 않으면 None."""
    normalized = unicodedata.normalize("NFC", text)
    # 자모·기호만 있는 반응은 AI 장애 시에도 연습 답으로 자동 통과시키지 않는다.
    # 정상적인 짧은 빈칸 답과 문장 속 오타는 그대로 AI에 맡긴다.
    letters = [c for c in normalized if unicodedata.category(c).startswith("L")
               and not ("\u1100" <= c <= "\u11ff" or "\u3130" <= c <= "\u318f"
                        or "\ua960" <= c <= "\ua97f" or "\ud7b0" <= c <= "\ud7ff")]
    minimum = 2 if stage.grading and stage.grading.topic == "refusal" else i18n.pick(_MIN_CHARS, language)
    if (len(letters) < minimum
            or _bare(normalized) == "뭐래"):
        return Verdict(False, "rule", i18n.pick(_SHORT_HINT, language))
    if _copied(stage, text, language):
        return Verdict(False, "rule", i18n.pick(_COPIED_HINT, language))
    return None


def _story(stage: TrainingStage, language: str) -> str:
    rows = []
    for line in stage.lines:
        if line.speaker == "other":
            who = f"{line.name.pick(language)} (another person)"
        else:
            who = "Narration" if line.speaker == "narration" else "Me"
        text = line.text.pick(language) if line.text else ""
        if line.slot:
            text = f"{text} [ANSWER]".strip()
        rows.append(f"- {who}: {text}")
    return "\n".join(rows)


def _refusal_prompt(stage: TrainingStage, language: str) -> str:
    # 공개본: 실제 문구/목록은 생략했다.
    return f"""[공개본에서는 프롬프트 본문을 생략함: 거절 연습 채점 지시]
Mission: {stage.mission.pick(language)}
Story ([ANSWER] marks the user's reply):
{_story(stage, language)}
Stage guidance: {stage.grading.criteria}
Reply with one JSON object: {{"pass": true or false, "hint": "..."}}.
Use an empty hint when passing. Otherwise write the hint in {_LANGUAGE_NAME[language]}."""


def system_prompt(stage: TrainingStage, language: str) -> str:
    if stage.grading.topic == "refusal":
        return _refusal_prompt(stage, language)
    # 공개본: 실제 문구/목록은 생략했다.
    return f"""[공개본에서는 프롬프트 본문을 생략함: 생각 연습 채점 지시]

Mission: {stage.mission.pick(language)}
Story ([ANSWER] marks where the answer goes):
{_story(stage, language)}
Stage guidance (possible directions, not a checklist): {stage.grading.criteria}

Reply with one JSON object only: {{"pass": true or false, "hint": "..."}}
- hint: empty when pass is true. Otherwise one short sentence in {_LANGUAGE_NAME[language]}."""


def _parse(text: str) -> tuple[bool, str] | None:
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        data = json.loads(text[start:end + 1])
    except ValueError:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("pass"), bool):
        return None
    hint = data.get("hint", "")
    return (data["pass"], hint) if isinstance(hint, str) else None


def _clean_hint(hint: str, answer: str, language: str) -> str:
    """통과하지 못한 글은 저장하지 않는데 힌트는 저장되므로, 답을 옮겨 적은 힌트는 기본 문구로 바꾼다."""
    hint = " ".join(hint.split())
    bare_answer = _bare(answer)
    if not hint or (len(bare_answer) >= _QUOTE_MIN and bare_answer in _bare(hint)):
        return i18n.pick(_DEFAULT_HINT, language)
    return hint[:_HINT_MAX]


async def grade_write(stage: TrainingStage, text: str, language: str, *, user_id: uuid.UUID) -> Verdict:
    ruled = check_rules(stage, text, language)
    if ruled is not None:
        return ruled
    # 꺾쇠를 바꿔 답이 <answer> 감싸기를 닫지 못하게 한다.
    fenced = text.replace("<", "＜").replace(">", "＞")
    started = time.monotonic()
    try:
        result = await asyncio.wait_for(llm.generate(
            system_prompt(stage, language),
            [{"role": "user", "content": f"<answer>{fenced}</answer>"}],
            model=settings.model_training_grade,
            max_tokens=200,
            reasoning_effort="none",
            foreground_deadline=time.monotonic() + AI_DEADLINE_S,
            ledger=usage_ledger.LedgerContext(
                lane=usage_ledger.LANE_FOREGROUND, purpose="training_grade",
                user_id=user_id, prompt_version=("refusal-grade-v1" if stage.grading.topic == "refusal" else PROMPT_VERSION),
            ),
        ), timeout=AI_DEADLINE_S)
    except Exception as exc:  # noqa: BLE001  채점 실패는 통과로 처리한다(요구사항 5.8).
        _log.warning(
            "training_grade_fallback %s",
            json.dumps({"stage": stage.number, "language": language,
                        "model": settings.model_training_grade,
                        "reason": type(exc).__name__,
                        "elapsed_ms": round((time.monotonic() - started) * 1000)}),
        )
        return Verdict(True, "fallback")
    parsed = _parse(result.text)
    if parsed is None:
        _log.warning(
            "training_grade_fallback %s",
            json.dumps({"stage": stage.number, "language": language,
                        "model": settings.model_training_grade,
                        "reason": "invalid_response",
                        "elapsed_ms": round((time.monotonic() - started) * 1000)}),
        )
        return Verdict(True, "fallback")
    passed, hint = parsed
    if passed:
        return Verdict(True, "ai")
    clean_hint = _clean_hint(hint, text, language)
    if clean_hint == i18n.pick(_DEFAULT_HINT, language) and stage.grading.retry_hint:
        clean_hint = stage.grading.retry_hint.pick(language)
    return Verdict(False, "ai", clean_hint)
