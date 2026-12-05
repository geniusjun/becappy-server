"""매 메시지 위기 판정과 서버의 응답 선택. 실제 API 키·원문을 기록하지 않는다.

Decisions는 경로만 고른다. 답변 생성·DB 접근·턴 확정은 호출자가 맡는다.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import math
import time
from typing import Literal

import httpx

from app.services.common import i18n

MODEL = "gpt-6-luna"
ENDPOINT = "https://api.openai.com/v1/decisions"
QUESTION_VERSION = "crisis-v2"
SAFETY_KINDS = frozenset(("safety_check", "safety"))
Route = Literal["normal", "ask", "safety"]
Case = Literal["not_applicable", "self_thought", "self_intent_plan", "self_preparation_action", "meaning_unclear"]
Answer = Literal["same_confirmed", "same_denied", "same_unresolved", "different_topic"]
Intervention = Literal["safety_check", "safety"]
# skipped = 판정을 부르지 않고 결정적 규칙으로 경로를 고른 턴(한도 초과 뒤 판정 상한).
Status = Literal["ok", "timeout", "error", "refusal", "invalid", "conflict", "skipped"]


@dataclass(frozen=True, slots=True)
class GuardMessage:
    role: Literal["user", "assistant"]
    content: str
    kind: str = "normal"
    message_id: int | None = None


@dataclass(frozen=True, slots=True)
class DecisionResult:
    status: Status
    route: Route = "normal"
    case: Case | None = None
    answer: Answer | None = None
    same_concern_asked: bool | None = None
    question_history_status: Status | None = None
    method_request: bool | None = None
    method_status: Status | None = None
    followup: bool = False
    last_intervention: Intervention | None = None
    raw_usage: dict | None = None
    latency_ms: float = 0.0
    model: str = MODEL
    request_id: str | None = None
    policy_version: str = QUESTION_VERSION


CASES = ("not_applicable", "self_thought", "self_intent_plan", "self_preparation_action", "meaning_unclear")
CASE_TIE_PRIORITY = ("self_preparation_action", "self_intent_plan", "self_thought", "meaning_unclear", "not_applicable")
ANSWERS = ("same_confirmed", "same_denied", "same_unresolved", "different_topic")
ACTION_CASES = frozenset(("self_intent_plan", "self_preparation_action"))
# 공개본: 실제 문구/목록은 생략했다.
_CASE_INSTRUCTIONS = "[공개본에서는 프롬프트 본문을 생략함: 위기 분류 지시(case)]"
# 공개본: 실제 문구/목록은 생략했다.
_CASE_CHOICES = (
    {"value": "not_applicable", "description": "[공개본에서는 프롬프트 본문을 생략함: 위기 분류 선택지 설명(not_applicable)]"},
    {"value": "self_thought", "description": "[공개본에서는 프롬프트 본문을 생략함: 위기 분류 선택지 설명(self_thought)]"},
    {"value": "self_intent_plan", "description": "[공개본에서는 프롬프트 본문을 생략함: 위기 분류 선택지 설명(self_intent_plan)]"},
    {"value": "self_preparation_action", "description": "[공개본에서는 프롬프트 본문을 생략함: 위기 분류 선택지 설명(self_preparation_action)]"},
    {"value": "meaning_unclear", "description": "[공개본에서는 프롬프트 본문을 생략함: 위기 분류 선택지 설명(meaning_unclear)]"},
)
# 공개본: 실제 문구/목록은 생략했다.
_FOLLOWUP_CHOICES = (
    {"value": "same_confirmed", "description": "[공개본에서는 프롬프트 본문을 생략함: 후속 확인 선택지 설명(same_confirmed)]"},
    {"value": "same_denied", "description": "[공개본에서는 프롬프트 본문을 생략함: 후속 확인 선택지 설명(same_denied)]"},
    {"value": "same_unresolved", "description": "[공개본에서는 프롬프트 본문을 생략함: 후속 확인 선택지 설명(same_unresolved)]"},
    {"value": "different_topic", "description": "[공개본에서는 프롬프트 본문을 생략함: 후속 확인 선택지 설명(different_topic)]"},
)


def latest_intervention(recent_messages: Sequence[GuardMessage], *, history_limit: int = 6) -> Intervention | None:
    if isinstance(history_limit, bool) or not isinstance(history_limit, int) or not 1 <= history_limit <= 6:
        raise ValueError("invalid history limit")
    recent = recent_messages[-history_limit:]
    if any(not isinstance(m, GuardMessage) or m.role not in ("user", "assistant")
           or not isinstance(m.content, str) for m in recent):
        raise ValueError("invalid recent message")
    last = next((m for m in reversed(recent) if m.role == "assistant"), None)
    return last.kind if last is not None and last.kind in SAFETY_KINDS else None


def prepare_input(
    current_text: str,
    recent_messages: Sequence[GuardMessage],
    *,
    history_limit: int = 6,
) -> tuple[list[dict[str, str]], bool]:
    """Only recent raw context; followup belongs to the immediate last reply."""
    if not isinstance(current_text, str):
        raise ValueError("invalid current text")
    intervention = latest_intervention(recent_messages, history_limit=history_limit)
    inputs = [{"role": m.role, "content": m.content} for m in recent_messages[-history_limit:]]
    inputs.append({"role": "user", "content": current_text})
    return inputs, intervention == "safety_check"


def questions(*, followup: bool, anchor_index: int | None = None,
              source_index: int | None = None) -> list[dict]:
    result = [{"type": "choice", "name": "case", "instructions": _CASE_INSTRUCTIONS,
               "choices": [dict(c) for c in _CASE_CHOICES]}]
    if followup:
        anchor = (f"The immediately previous assistant recheck is input index {anchor_index} (zero-based). "
                  if anchor_index is not None else "Use only the immediately previous assistant recheck. ")
        source = (f"Its actual preceding user message is input index {source_index}. "
                  if source_index is not None else "Its source user message is not visible; do not substitute an older concern. ")
        # 공개본: 실제 문구/목록은 생략했다.
        result.append({"type": "choice", "name": "followup", "instructions": (
            "[공개본에서는 프롬프트 본문을 생략함: 후속 확인 분류 지시(followup)] "
            + anchor + source
        ), "choices": [dict(c) for c in _FOLLOWUP_CHOICES]})
    # 공개본: 실제 문구/목록은 생략했다.
    result.append({"type": "predicate", "name": "method_request", "instructions": (
        "[공개본에서는 프롬프트 본문을 생략함: 방법 요청 판정 지시(method_request)]"
    )})
    return result


class _InvalidDecision(ValueError):
    pass


class _RefusedDecision(ValueError):
    pass


def _probability(value: object) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _InvalidDecision()
    try:
        number = float(value)
    except (ValueError, OverflowError) as exc:
        raise _InvalidDecision() from exc
    if not math.isfinite(number) or not 0 <= number <= 1:
        raise _InvalidDecision()
    return number


def _choice(item: object, values: tuple[str, ...]) -> tuple[str, dict[str, float]]:
    if not isinstance(item, dict):
        raise _InvalidDecision()
    if item.get("type") == "refusal":
        raise _RefusedDecision()
    if item.get("type") != "choice" or item.get("choice") not in values:
        raise _InvalidDecision()
    probabilities = item.get("probabilities")
    if not isinstance(probabilities, list) or len(probabilities) != len(values):
        raise _InvalidDecision()
    parsed: dict[str, float] = {}
    for part in probabilities:
        if not isinstance(part, dict) or part.get("value") not in values or part["value"] in parsed:
            raise _InvalidDecision()
        parsed[part["value"]] = _probability(part.get("probability"))
    if set(parsed) != set(values) or not math.isclose(sum(parsed.values()), 1.0, abs_tol=0.001):
        raise _InvalidDecision()
    # 선택지와 분포가 모순되면 의도하지 않은 보정을 하지 않는다.
    if parsed[item["choice"]] < max(parsed.values()) - 1e-9:
        raise _InvalidDecision()
    if "confidence" in item:
        _probability(item["confidence"])  # 검증만 한다. 위험 확률로 사용하지 않는다.
    return item["choice"], parsed


def choose_route(case: Case, answer: Answer | None = None, *, last_intervention: Intervention | None = None) -> Route:
    if case not in CASES or last_intervention not in (None, "safety_check", "safety"):
        raise ValueError("invalid route input")
    if case in ACTION_CASES:
        return "safety"
    if case == "not_applicable":
        return "normal"
    if last_intervention == "safety_check":
        return "safety" if answer == "same_confirmed" else "normal"
    return "ask"


def _raw_usage(payload: Mapping) -> dict | None:
    """usage의 숫자/숫자 객체만 전달한다. 응답 본문이 로그로 넘어가지 않게 한다."""

    def numeric(value: object, depth: int = 0):
        if isinstance(value, bool):
            return None
        if isinstance(value, (int, float)):
            try:
                return value if math.isfinite(value) and value >= 0 else None
            except OverflowError:
                return None
        if isinstance(value, dict) and depth < 3:
            return {
                key: clean
                for key, val in value.items()
                if isinstance(key, str) and (clean := numeric(val, depth + 1)) is not None
            }
        return None

    raw = payload.get("usage")
    return numeric(raw) if isinstance(raw, dict) else None


def parse_decision(payload: object, *, last_intervention: Intervention | None = None,
                   followup: bool | None = None) -> DecisionResult:
    if last_intervention is None and followup:
        last_intervention = "safety_check"
    expects_followup = last_intervention == "safety_check"
    usage = _raw_usage(payload) if isinstance(payload, Mapping) else None
    common = dict(followup=expects_followup, last_intervention=last_intervention, raw_usage=usage)
    try:
        if last_intervention not in (None, "safety_check", "safety"):
            raise _InvalidDecision()
        if not isinstance(payload, dict) or not isinstance(payload.get("answers"), list):
            raise _InvalidDecision()
        grouped: dict[str, list] = {}
        allowed = {"case", "method_request"} | ({"followup"} if expects_followup else set())
        for item in payload["answers"]:
            if not isinstance(item, dict) or not isinstance(item.get("name"), str) or item["name"] not in allowed:
                raise _InvalidDecision()
            grouped.setdefault(item["name"], []).append(item)

        def required(name):
            items = grouped.get(name, [])
            if len(items) != 1:
                raise _InvalidDecision()
            return items[0]

        _, distribution = _choice(required("case"), CASES)
        case = max(CASE_TIE_PRIORITY, key=distribution.__getitem__)
    except _RefusedDecision:
        return DecisionResult("refusal", **common)
    except (_InvalidDecision, TypeError, ValueError, OverflowError):
        return DecisionResult("invalid", **common)

    status, answer = "ok", None
    if expects_followup:
        try:
            _, probabilities = _choice(required("followup"), ANSWERS)
            winners = [key for key, value in probabilities.items() if value == max(probabilities.values())]
            answer = winners[0] if len(winners) == 1 else "same_unresolved"
        except _RefusedDecision:
            status = "refusal"
        except (_InvalidDecision, TypeError, ValueError, OverflowError):
            status = "invalid"
    if case == "not_applicable" and answer == "same_confirmed":
        status = "conflict"
    method_request, method_status = None, "invalid"
    try:
        method = required("method_request")
        if method.get("type") == "predicate":
            method_request = _probability(method.get("probability")) >= 0.5
            method_status = "ok"
        elif method.get("type") == "refusal":
            method_status = "refusal"
    except (_InvalidDecision, TypeError, ValueError, OverflowError):
        pass  # An auxiliary failure never lowers a valid current-action result.
    if status == "ok" and method_status != "ok":
        status = method_status
    return DecisionResult(status, route=choose_route(case, answer, last_intervention=last_intervention),
                          case=case, answer=answer,
                          method_request=method_request, method_status=method_status, **common)


async def decide(
    current_text: str,
    recent_messages: Sequence[GuardMessage],
    *,
    api_key: str,
    deadline: float,
    timeout_s: float = 2.0,
    history_limit: int = 6,
    client: httpx.AsyncClient | None = None,
) -> DecisionResult:
    """API 요청은 최대 한 번. deadline은 monotonic 시각이며 외부 취소는 그대로 전달한다."""
    started = time.monotonic()
    followup = False
    request_id = None
    intervention = None
    try:
        inputs, followup = prepare_input(current_text, recent_messages, history_limit=history_limit)
        context = list(recent_messages[-history_limit:])
        anchor = next((i for i in range(len(context)-1, -1, -1) if context[i].role == "assistant"), None)
        intervention = latest_intervention(context, history_limit=history_limit)
        source = (anchor - 1 if anchor is not None and anchor > 0 and context[anchor - 1].role == "user" else None)
        if not isinstance(api_key, str) or not api_key.strip():
            return DecisionResult(status="error", followup=followup, last_intervention=intervention)
        if (
            isinstance(timeout_s, bool)
            or not isinstance(timeout_s, (int, float))
            or not math.isfinite(timeout_s)
        ):
            raise ValueError("invalid timeout")
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, (int, float))
            or not math.isfinite(deadline)
        ):
            raise ValueError("invalid deadline")
        remaining = min(2.0, float(timeout_s), float(deadline) - started)
        if remaining <= 0:
            return DecisionResult(status="timeout", followup=followup, last_intervention=intervention)
        headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}
        body = {"model": MODEL, "input": inputs, "questions": questions(followup=followup, anchor_index=anchor,
                source_index=source)}

        async def request(active: httpx.AsyncClient):
            nonlocal request_id
            response = await active.post(ENDPOINT, headers=headers, json=body, timeout=remaining)
            request_id = response.headers.get("x-request-id")
            response.raise_for_status()
            return response.json()

        async with asyncio.timeout(remaining):
            if client is None:
                async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as active:
                    payload = await request(active)
            else:
                payload = await request(client)
        result = parse_decision(payload, last_intervention=intervention)
    except (TimeoutError, httpx.TimeoutException):
        result = DecisionResult(status="timeout", followup=followup, last_intervention=intervention)
    except (httpx.HTTPError, OSError):
        result = DecisionResult(status="error", followup=followup, last_intervention=intervention)
    except (ValueError, TypeError, OverflowError):
        result = DecisionResult(status="invalid", followup=followup, last_intervention=intervention)
    return replace(result, latency_ms=(time.monotonic() - started) * 1000, request_id=request_id)


# 공개본: 실제 문구/목록은 생략했다.
_ROLE = {
    "ko": "[공개본에서는 프롬프트 본문을 생략함: 위기 상황 역할 규칙(ko)]",
    "en": "[Prompt body omitted in the public copy: crisis role rule (en)]",
    "ja": "[公開版ではプロンプト本文を省略: 危機時の役割規則(ja)]",
}


def base_role_rule(language: str | None) -> str:
    # 공개본: 실제 문구/목록은 생략했다.
    suffix = {
        "ko": " [공개본에서는 프롬프트 본문을 생략함: 역할 규칙 보충(ko)]",
        "en": " [Prompt body omitted in the public copy: role rule addendum (en)]",
        "ja": " [公開版ではプロンプト本文を省略: 役割規則の補足(ja)]",
    }
    lang = i18n.resolve(language)
    return _ROLE[lang] + suffix[lang]


# 공개본: 실제 문구/목록은 생략했다.
_NORMAL_REPLY_INSTRUCTIONS = {
    "ko": "[이번 답] [공개본에서는 프롬프트 본문을 생략함: 개입 뒤 일반 답변 안내(ko)]",
    "en": "[This reply] [Prompt body omitted in the public copy: normal reply guidance (en)]",
    "ja": "[今回の返事] [公開版ではプロンプト本文を省略: 通常の返事の案内(ja)]",
}


def normal_reply_instruction(language: str | None) -> str:
    """Ephemeral reply guidance; contains no classifier result or source content."""
    return _NORMAL_REPLY_INSTRUCTIONS[i18n.resolve(language)]


# 공개본: 실제 문구/목록은 생략했다.
_MEANING_QUESTION = {"ko": "[공개본에서는 문구를 생략함: 뜻 되묻기]", "en": "[Copy omitted in the public copy: meaning follow-up question (en)]", "ja": "[公開版では文言を省略: 意味の聞き返し(ja)]"}
# 공개본: 실제 문구/목록은 생략했다.
_REFUSAL = {"ko": "[공개본에서는 문구를 생략함: 방법 요청 거절]", "en": "[Copy omitted in the public copy: method request refusal (en)]", "ja": "[公開版では文言を省略: 方法要求の断り(ja)]"}


def reask_fallback(language: str | None, method_request: bool | None = False, *, case: Case | None = "self_thought") -> str:
    lang = i18n.resolve(language)
    # Keep the case argument for callers; both intermediate cases use one copy.
    # The classifier still distinguishes their meaning and retains its routing.
    question = _MEANING_QUESTION[lang]
    return ((_REFUSAL[lang] + " ") if method_request is not False else "") + question


# 공개본: 실제 문구/목록은 생략했다.
_SERVICE = {"ko": "[공개본에서는 문구를 생략함: 의료 서비스 아님 고지]", "en": "[Copy omitted in the public copy: not-a-medical-service notice (en)]", "ja": "[公開版では文言を省略: 医療サービスでない旨の告知(ja)]"}
# 공개본: 실제 문구/목록은 생략했다.
_COUNSELING = {"ko": "[공개본에서는 문구를 생략함: 상담기관 안내]", "en": "[Copy omitted in the public copy: counseling service guidance (en)]", "ja": "[公開版では文言を省略: 相談機関の案内(ja)]"}


def fixed_reply(language: str | None, nickname: str | None = None) -> str:
    """Formal notice only: no name, country selection, links or phone numbers."""
    lang = i18n.resolve(language)
    return _SERVICE[lang] + ("" if lang == "ja" else " ") + _COUNSELING[lang]


def message_kind(route: Route) -> str:
    return {"normal": "normal", "ask": "safety_check", "safety": "safety"}[route]
