"""LLM 래퍼 — 비스트리밍(완성본 반환) + 토큰 usage.

provider는 model-id 프리픽스로 라우팅한다: gpt-* → OpenAI, 그 외(claude-*) → Anthropic.
generate() 시그니처는 provider 무관하게 고정 — 호출부(chat·diary)는 provider를 몰라도 된다.
model 을 claude-* 로 되돌리면 _generate_anthropic 경로로 즉시 복귀(롤백·재사용).

대화는 HTTP 요청-응답 완성본. 스트리밍 없음.
토큰 집계 = 모델 실측 usage. Anthropic은 system prefix(페르소나+기억) 캐싱, OpenAI는 자동캐시.

계약은 둘이다: 텍스트 in/텍스트 out인 generate()(워커·일기·한자복원)와, 도구 호출을 표현하는
generate_step()(파일 하단, OpenAI 전용). 두 계약은 서로 독립이다.
"""
from __future__ import annotations

import asyncio
import json
import logging
import sys
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from math import ceil
from time import monotonic, perf_counter
from typing import Literal
from app.services.conversation.context_provenance import SourceRef

from pydantic import BaseModel, ValidationError

from app.config import settings
from app.services.quota import usage_ledger

_log = logging.getLogger(__name__)

_client = None
_openai_client = None


def provider_for(model: str | None) -> str:
    """model-id 프리픽스로 provider 판정. gpt-* → openai, 그 외 → anthropic(claude-*)."""
    return "openai" if (model or "").startswith("gpt-") else "anthropic"


def _get_client():
    global _client
    if _client is None:
        from anthropic import AsyncAnthropic

        _client = AsyncAnthropic(api_key=settings.anthropic_api_key)
    return _client


def _get_openai_client():
    global _openai_client
    if _openai_client is None:
        from openai import AsyncOpenAI

        _openai_client = AsyncOpenAI(api_key=settings.openai_api_key)
    return _openai_client


def _no_retry(client):
    """마감이 있는 호출용 사본 — SDK 자동 재시도(기본 2회)를 끈다. 연결 풀은 원본과 공유한다.

    SDK의 timeout은 **시도당** 값이다. 재시도를 켠 채 남은 예산을 timeout으로 넘기면 실제
    소요는 그 3배 + 백오프가 되어 호출측의 마감·fallback 계산이 어긋날 수 있다.
    재시도 여부와 fallback은 호출측이 남은 예산 안에서 결정한다.

    테스트 대역처럼 `with_options`가 없는 클라이언트는 재시도 개념이 없으므로 그대로 쓴다.
    """
    copy = getattr(client, "with_options", None)
    return copy(max_retries=0) if callable(copy) else client


def is_transient_failure(exc: BaseException) -> bool:
    """다시 부르면 될 수 있는 제공자 쪽 실패인가 — timeout·연결 실패·408/409/429·5xx.

    SDK가 자동 재시도하던 바로 그 집합이다(openai `_should_retry`). 재시도를 끈 호출측은 이걸로
    fallback 여부와 사용자 응답(503 재시도 안내 vs 500 버그)을 가른다. 400·401·404 같은 요청/설정
    오류는 다시 불러도 같으므로 False다.
    """
    if isinstance(exc, (TimeoutError, IncompleteResponseError)):  # Deadline or incomplete publication
        return True
    # SDK는 이미 import된 것만 본다 — 실패 처리 중에 안 쓰는 SDK를 처음 import하면(anthropic ~0.25초)
    # 그만큼 이벤트 루프가 멈추고 fallback 예산이 깎인다. import된 적 없는 SDK의 예외는 올 수도 없다.
    for name in ("openai", "anthropic"):
        sdk = sys.modules.get(name)
        if sdk is None:
            continue
        if isinstance(exc, sdk.APIConnectionError):
            return True  # APITimeoutError는 APIConnectionError의 하위 클래스다
        if isinstance(exc, sdk.APIStatusError):
            return exc.status_code in (408, 409, 429) or exc.status_code >= 500
    return False


def _is_timeout_failure(exc: BaseException) -> bool:
    """timeout으로 끝난 실패인가 — 예산을 다 쓴 것이므로 같은 예산 안에서 다시 부를 수 없다."""
    if isinstance(exc, TimeoutError):
        return True
    return any(
        sdk is not None and isinstance(exc, sdk.APITimeoutError)
        for sdk in (sys.modules.get("openai"), sys.modules.get("anthropic"))
    )


# 같은 timeout 예산 안에서 한 번 더 부를 최소 잔여 시간. 단발 p50(운영 tool_decide 1.8초,
# dev 1.45초 — FALLBACK_MIN_S와 같은 근거)보다 짧으면 다시 불러도 대개 못 끝난다.
_IN_BUDGET_RETRY_MIN_S = 1.5
_IN_BUDGET_RETRY_BACKOFF_S = 0.25


def _retry_after_s(exc: BaseException) -> float:
    """429·503의 Retry-After(-ms) 헤더. 없으면 짧은 고정 백오프."""
    headers = getattr(getattr(exc, "response", None), "headers", None) or {}
    try:
        if "retry-after-ms" in headers:
            return max(0.0, float(headers["retry-after-ms"]) / 1000)
        if "retry-after" in headers:
            return max(0.0, float(headers["retry-after"]))
    except (TypeError, ValueError):
        pass
    return _IN_BUDGET_RETRY_BACKOFF_S


async def _create_attempt(client, kwargs: dict, *, purpose: str, trace_id: str, attempt: int):
    """One physical send, traceable even if no response headers arrive.

    Only transport metadata is logged: never prompts, outputs, user IDs or keys.
    X-Client-Request-Id lets provider support locate timed-out requests; it does
    not change caching, routing, retry policy or the user's idempotency key.
    """
    client_request_id = f"{trace_id}-{attempt}"
    request = {**kwargs, "extra_headers": {
        **(kwargs.get("extra_headers") or {}), "X-Client-Request-Id": client_request_id,
    }}
    fields = {
        "purpose": purpose, "model": kwargs.get("model"), "attempt": attempt,
        "client_request_id": client_request_id,
        "max_tokens": kwargs.get("max_completion_tokens"),
        "timeout_s": round(kwargs["timeout"], 3),
    }
    _log.info("llm_attempt_started %s", json.dumps(fields))
    started = perf_counter()
    try:
        response = await client.chat.completions.create(**request)
    except BaseException as exc:
        fields.update(
            outcome="failed", error=type(exc).__name__,
            request_id=getattr(exc, "request_id", None),
            status=getattr(exc, "status_code", None),
        )
        raise
    else:
        # An HTTP response is not necessarily a publishable conversational reply.
        fields.update(outcome="received", request_id=getattr(response, "_request_id", None))
        return response
    finally:
        fields["latency_ms"] = round((perf_counter() - started) * 1000)
        _log.info("llm_attempt %s", json.dumps(fields))


async def _create_in_budget(client, kwargs: dict, *, purpose: str):
    """chat.completions.create를 **kwargs["timeout"] 안에서** 최대 두 번 시도한다.

    SDK 재시도는 시도마다 timeout을 새로 줘서 총 소요가 timeout의 3배까지 늘어난다. 여기서는
    첫 시도가 일시 오류로 **빨리** 끝났을 때만(502·연결 끊김·짧은 Retry-After의 429) 남은 예산으로
    한 번 더 부른다. timeout으로 끝난 시도는 예산을 다 썼으니 다시 부르지 않는다 — 합계는 언제나
    timeout 이하라 호출측의 마감·fallback 계산이 그대로 맞는다.

    재시도는 기존처럼 `prompt_cache_key`를 새로 준다. 캐시 적중 변화만으로 실제 서버가
    바뀌었거나 지연을 우회했다고 단정할 수는 없다.
    """
    budget = kwargs["timeout"]
    started = perf_counter()
    trace_id = uuid.uuid4().hex
    try:
        return await _create_attempt(client, kwargs, purpose=purpose, trace_id=trace_id, attempt=1)
    except Exception as e:  # noqa: BLE001
        # timeout은 예산을 다 쓴 실패다 — 다시 부르지 않는다(남은 시간 계산과 무관하게 명시적으로).
        if not is_transient_failure(e) or _is_timeout_failure(e):
            raise
        first = e
    # 재시도 판단은 except 밖에서 한다 — 안에서 부르면 재시도 실패가 첫 실패에 암묵 연결돼 traceback이 겹친다.
    wait = _retry_after_s(first)
    remaining = budget - (perf_counter() - started) - wait
    if remaining < _IN_BUDGET_RETRY_MIN_S:
        raise first
    _log.warning(
        "llm_retry_in_budget %s",
        json.dumps(
            {
                "purpose": purpose,
                "error": type(first).__name__,
                "status": getattr(first, "status_code", None),
                "wait_s": round(wait, 2),
                "remaining_s": round(remaining, 2),
            },
            ensure_ascii=False,
        ),
    )
    if wait:
        await asyncio.sleep(wait)
    retry = {**kwargs, "timeout": remaining, "prompt_cache_key": f"retry-{uuid.uuid4().hex[:12]}"}
    try:
        return await _create_attempt(client, retry, purpose=purpose, trace_id=trace_id, attempt=2)
    except Exception as again:  # noqa: BLE001
        if is_transient_failure(again):
            raise
        # 재시도 자체가 거부되면(예: 400) 판정은 첫 실패(일시 오류) 그대로 둔다 — 호출측이
        # fallback·503을 고를 수 있게. 거부 사유는 __cause__와 아래 로그로 남긴다(예: 모델이
        # prompt_cache_key를 거부하면 여기서만 보인다).
        _log.warning(
            "llm_retry_rejected %s",
            json.dumps(
                {
                    "purpose": purpose,
                    "error": type(again).__name__,
                    "status": getattr(again, "status_code", None),
                },
                ensure_ascii=False,
            ),
        )
        raise first from again


@dataclass
class LLMResult:
    text: str
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int = 0   # 캐시에서 읽음(0.1× 실원가) — 기본 0이라 기존 positional 생성 호환
    cache_write_tokens: int = 0  # 사용자 차감용 버킷: Anthropic 실측 / OpenAI 기존 추정 정책
    model: str = ""              # 실제 호출 모델 — _billable이 이 prefix로 provider별 가중치 선택
    model_snapshot: str = ""     # 응답이 알려준 실제 model(alias 호출의 스냅샷). 원장 귀속용
    request_id: str = ""         # provider request id — invoice 대사 키
    cache_write_estimated: bool = False  # 원가 버킷의 쓰기량이 추정인지 표시
    # 응답이 왜 끝났는가. `"length"`면 **출력 상한에서 잘린 것**이다. 이 값이 없으면 잘림과
    # 모델의 형식 오류를 구분할 수 없어, 잘렸는데도 같은 입력으로 재시도만 반복하다 잡이 죽는다.
    finish_reason: str = ""
    # 사용자 quota 버킷은 기존 정책을 유지한다. 아래 두 필드만 회사 원가에 사용한다.
    cost_input_tokens: int | None = None
    cost_cache_write_tokens: int | None = None

    def ledger_usage(self) -> dict:
        return {
            "input_tokens": self.input_tokens if self.cost_input_tokens is None else self.cost_input_tokens,
            "cached_input_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens if self.cost_cache_write_tokens is None else self.cost_cache_write_tokens,
            "output_tokens": self.output_tokens,
            "cache_write_estimated": self.cache_write_estimated,
        }


class IncompleteResponseError(RuntimeError):
    """A provider result cannot become a successful conversational reply."""

    diagnostic: dict | None = None

def require_completed_text(
    text: str | None,
    finish_reason: str,
    *,
    allow_legacy: bool = True,
    allow_tool_calls: bool = False,
) -> None:
    """Opt-in publication guard; generation/usage remain available to other callers.

    Empty reason remains compatible with legacy text-only adapters. Agent steps provide an
    explicit reason and must opt out. `tool_calls` is complete text only for a validated
    structured final response, never for a pending executable tool call.
    """
    completed = {"stop", "end_turn", "stop_sequence"}
    if allow_legacy:
        completed.add("")
    if allow_tool_calls:
        completed.add("tool_calls")
    if finish_reason not in completed or not isinstance(text, str) or not text.strip():
        # Never include provider text or unrecognized finish metadata in logs/errors.
        raise IncompleteResponseError("LLM response is incomplete")

@dataclass
class LlmCall:
    """턴 내 LLM 호출 1건의 회계 단위 — 호출별 usage + 그 호출 단독 billable.

    한 턴이 LLM을 여러 번 부른다(주 chat + 한자 복원, 이후 도구 루프). 청구는 호출별로
    계산해 합산해야 provider·model이 섞여도(주=chat 모델, 복원=utility 모델) 가중치가 맞는다.
    billable 계산은 회계 소유자인 chat._billable이 하고 여기엔 결과만 담는다(순환 import 회피).
    """
    provider: str          # "openai" | "anthropic"
    model: str
    purpose: str           # "chat" | "tool_decide" | "tool_final" | "foreign_repair"
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_write_tokens: int
    billable: int


# OpenAI 자동 프리픽스 캐시가 걸리는 최소 프롬프트 길이. 이 밑이면 캐시 자체가 없다(전량 일반 입력).
_OPENAI_CACHE_MIN_PREFIX_TOKENS = 1024


def billable_tokens(r: LLMResult) -> int:
    """사용자 한도 차감 단위. chat._billable과 **같은 식**이며 등가는 테스트로 고정한다.

    회계 소유자는 chat이지만(순환 import 회피) generate_step은 LlmCall.billable을 채워 반환해야 해서
    여기에도 같은 계산이 필요하다. 두 계산의 가중치는 같아야 한다.
    """
    if provider_for(r.model) == "openai":
        w_out = settings.bill_weight_output_openai
        w_read = settings.bill_weight_cache_read_openai
        w_write = settings.bill_weight_cache_write_openai
    else:
        w_out = settings.bill_weight_output
        w_read = settings.bill_weight_cache_read
        w_write = settings.bill_weight_cache_write
    return ceil(
        r.input_tokens
        + w_out * r.output_tokens
        + w_read * r.cache_read_tokens
        + w_write * r.cache_write_tokens
    )


def _cc(ttl: str) -> dict:
    """cache_control 블록. 기본 5m. '1h'면 write 2×(워밍률 측정 후에만)."""
    return {"type": "ephemeral"} if ttl != "1h" else {"type": "ephemeral", "ttl": "1h"}


def _system_blocks(system: str | list[str], ttl: str) -> list[dict]:
    """system을 텍스트 블록 리스트로. 각 블록에 cache_control(각각 breakpoint).

    리스트로 주면 [페르소나(불변), 닉네임+기억(가변)] → 뒤 블록이 바뀌어도 앞(페르소나) 캐시 생존.
    """
    blocks = [system] if isinstance(system, str) else list(system)
    return [{"type": "text", "text": b, "cache_control": _cc(ttl)} for b in blocks if b]


def _cache_last(convo: list[dict], ttl: str) -> list[dict]:
    """마지막 메시지 content를 블록형으로 바꿔 cache_control 부착(증분만 write, 이후 read)."""
    if not convo:
        return convo
    out = [dict(m) for m in convo]
    out[-1] = {
        **out[-1],
        "content": [{"type": "text", "text": out[-1]["content"], "cache_control": _cc(ttl)}],
    }
    return out


def _timeout(timeout: float | None) -> float:
    """per-request 타임아웃(초). None이면 config 기본. SDK 기본(수 분)을 유한값으로 대체."""
    return settings.llm_timeout_s if timeout is None else timeout


def _foreground_timeout(deadline: float, timeout: float | None) -> float:
    remaining = min(_timeout(timeout), deadline - monotonic())
    if remaining <= 0:
        raise TimeoutError("foreground inference deadline exceeded before send")
    return remaining

def _foreground_error_code(exc: BaseException) -> str:
    if isinstance(exc, asyncio.CancelledError):
        return "foreground_cancelled"
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "APITimeoutError":
        return "foreground_timeout"
    return "foreground_response_unavailable"


async def generate(
    system: str | list[str],
    convo: list[dict],
    *,
    max_tokens: int | None = None,
    model: str | None = None,
    cache_messages: bool = False,
    ttl_system: str = "5m",
    ttl_messages: str = "5m",
    timeout: float | None = None,
    ledger: "usage_ledger.LedgerContext | None" = None,
    reasoning_effort: str | None = None,
    sdk_retries: bool = True,
    foreground_deadline: float | None = None,
) -> LLMResult:
    """system(페르소나+기억) + convo(user/assistant) → 응답 텍스트 + 실측 토큰.

    model 미지정 = 대화 모델(settings.model_chat). 일기 self-check·기억통합은 utility 지정.
    provider는 model 프리픽스로 자동 분기. cache_messages/ttl_* 는 Anthropic 전용(OpenAI 자동캐시).
    timeout 미지정 = settings.llm_timeout_s. 초과 시 SDK가 APITimeoutError를 던진다(호출측이 처리).

    `ledger`를 주면 호출 **전** started 행을 남기고 완료 시 usage/원가를 확정한다(opt-in).
    계측 실패는 삼키므로 이 인자 때문에 대화가 깨지지 않는다.

    `reasoning_effort`를 안 주면 **모델 기본 추론이 켜진 채로 돈다.** GPT-5.x는 추론 토큰이
    `max_completion_tokens`에서 함께 빠지므로, 짧은 상한을 준 유틸리티 호출은 추론이 상한을
    먹고 답이 통째로 잘릴 수 있다. 구조화된 짧은 답만
    필요한 호출은 `"none"`을 준다. 대화 경로는 그대로 두려고 기본값을 None으로 둔다.

    `sdk_retries=False`는 마감이 있는 호출(대화)용이다 — SDK 자동 재시도를 끄고, 빨리 끝난 일시
    오류만 같은 timeout 안에서 한 번 더 부른다(`_no_retry`·`_create_in_budget` 참조). OpenAI 경로만
    해당하고, 워커·일기는 마감이 없으니 기본(SDK 재시도 켬) 그대로 둔다.
    """
    from app.services.conversation.context_provenance import wire_messages
    convo = wire_messages(convo)
    model = model or settings.model_chat
    provider = provider_for(model)
    if foreground_deadline is not None:
        sdk_retries = False

    async def _dispatch() -> LLMResult:
        if provider == "openai":
            return await _generate_openai(
                system, convo, model=model, max_tokens=max_tokens, timeout=call_timeout,
                reasoning_effort=reasoning_effort, sdk_retries=sdk_retries,
            )
        return await _generate_anthropic(
            system, convo, model=model, max_tokens=max_tokens,
            cache_messages=cache_messages, ttl_system=ttl_system, ttl_messages=ttl_messages,
            timeout=call_timeout, sdk_retries=sdk_retries,
        )

    call_timeout = timeout
    call_id = await usage_ledger.open_call(ledger, provider=provider, model=model) if ledger is not None else None
    started = perf_counter()
    dispatch_started = False
    try:
        if foreground_deadline is None:
            r = await _dispatch()
        else:
            call_timeout = _foreground_timeout(foreground_deadline, timeout)
            async with asyncio.timeout(call_timeout):
                dispatch_started = True
                r = await _dispatch()
    except BaseException as e:
        if foreground_deadline is not None and dispatch_started:
            await usage_ledger.close_unknown(call_id, error_code=_foreground_error_code(e))
        elif isinstance(e, Exception):
            await usage_ledger.close_failed(
                call_id, error_code="deadline_before_send" if foreground_deadline is not None else type(e).__name__,
                latency_ms=_elapsed_ms(started),
            )
        raise
    if ledger is None:
        return r
    await usage_ledger.close_call(
        call_id,
        provider=provider,
        model=model,
        **r.ledger_usage(),
        model_snapshot=r.model_snapshot or None,
        provider_request_id=r.request_id or None,
        latency_ms=_elapsed_ms(started),
        **({"preserve_on_cancel": True} if foreground_deadline is not None else {}),
    )
    return r


def _elapsed_ms(started: float) -> int:
    return max(0, int((perf_counter() - started) * 1000))


async def _generate_anthropic(
    system: str | list[str],
    convo: list[dict],
    *,
    model: str,
    max_tokens: int | None = None,
    cache_messages: bool = False,
    ttl_system: str = "5m",
    ttl_messages: str = "5m",
    timeout: float | None = None,
    sdk_retries: bool = True,
) -> LLMResult:
    """Anthropic 경로(보존). system 리스트면 블록별 breakpoint. cache_messages=True면 마지막 메시지도 캐싱."""
    messages = _cache_last(convo, ttl_messages) if cache_messages else convo
    client = _get_client() if sdk_retries else _no_retry(_get_client())
    resp = await client.messages.create(
        model=model,
        max_tokens=max_tokens or settings.llm_max_tokens,
        system=_system_blocks(system, ttl_system),
        messages=messages,
        timeout=_timeout(timeout),
    )
    text = "".join(block.text for block in resp.content if block.type == "text")
    u = resp.usage
    return LLMResult(
        text=text,
        # None-safe: 캐시 미참여/게이트웨이/SDK 변경 시 None → ceil(None) 500·메시지 유실 방지.
        input_tokens=getattr(u, "input_tokens", None) or 0,
        output_tokens=getattr(u, "output_tokens", None) or 0,
        cache_read_tokens=getattr(u, "cache_read_input_tokens", None) or 0,
        cache_write_tokens=getattr(u, "cache_creation_input_tokens", None) or 0,
        model=model,
        model_snapshot=getattr(resp, "model", None) or "",
        request_id=getattr(resp, "id", None) or "",
        # Anthropic은 cache_creation_input_tokens를 실측으로 준다 — 추정 아님.
        cache_write_estimated=False,
        finish_reason=getattr(resp, "stop_reason", None) or "",
    )


async def _generate_openai(
    system: str | list[str],
    convo: list[dict],
    *,
    model: str,
    max_tokens: int | None = None,
    timeout: float | None = None,
    reasoning_effort: str | None = None,
    sdk_retries: bool = True,
) -> LLMResult:
    """OpenAI 경로(신설). system(str|list) → messages[0] system 합침(평문, cache_control 미부착).

    OpenAI는 프리픽스 자동캐시라 cache_control/ttl 불필요. usage 정규화(이중계상 방지):
    prompt_tokens를 캐시읽기/캐시쓰기/일반입력 3버킷에 **배타** 배분 / output=completion.
    방어: usage None·choices 빈·content None 에도 500 없이 빈 결과로 폴백(응답을 막지 않음).
    """
    sys = system if isinstance(system, str) else "\n\n".join(b for b in system if b)
    messages = ([{"role": "system", "content": sys}] if sys else []) + list(convo)
    # GPT-5.x는 max_tokens 대신 max_completion_tokens.
    # 추론 토큰도 이 상한에서 함께 빠진다. `reasoning_effort`를 안 주면 모델 기본 추론이
    # 켜진 채로 돌아, 짧은 상한을 준 호출은 답이 잘린다. 호출측이 정한다.
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens or settings.llm_max_tokens,
        "timeout": _timeout(timeout),
    }
    if reasoning_effort is not None:
        kwargs["reasoning_effort"] = reasoning_effort
    if sdk_retries:
        resp = await _get_openai_client().chat.completions.create(**kwargs)
    else:
        resp = await _create_in_budget(_no_retry(_get_openai_client()), kwargs, purpose="chat")
    choices = getattr(resp, "choices", None) or []
    text = (choices[0].message.content or "") if choices else ""
    # 왜 끝났는가. `length`면 상한에서 잘린 것 — 호출측이 형식 오류와 구분해야 한다.
    finish = (getattr(choices[0], "finish_reason", None) or "") if choices else ""
    # alias 호출의 실제 스냅샷과 request id — 원가 원장의 귀속·invoice 대사 키.
    snapshot = getattr(resp, "model", None) or ""
    req_id = getattr(resp, "id", None) or ""
    r = _openai_usage(getattr(resp, "usage", None), model)
    r.text = text
    r.model_snapshot = snapshot
    r.request_id = req_id
    r.finish_reason = finish
    return r


def _openai_usage(u: object, model: str) -> LLMResult:
    """Quota 분류는 유지하고, 원가는 API가 보고한 배타 버킷으로 계산한다.

    명시적 cache_write_tokens=0은 미보고(None)와 다르다. 이전 SDK도 추가 필드를
    보존하므로 getattr로 읽는다. 미보고 시 GPT-5.6/6만 기존 보수적 추정을 사용하며
    별도 쓰기 요금이 없는 GPT-4.1은 일반 입력으로 계산한다.
    """
    prompt = max(0, getattr(u, "prompt_tokens", None) or 0)
    details = getattr(u, "prompt_tokens_details", None)
    cached = min(prompt, max(0, getattr(details, "cached_tokens", None) or 0))
    output = max(0, getattr(u, "completion_tokens", None) or 0)
    uncached = prompt - cached
    cacheable = prompt >= _OPENAI_CACHE_MIN_PREFIX_TOKENS
    legacy_write = uncached if cacheable else 0
    reported_write = getattr(details, "cache_write_tokens", None)
    billed_write = model.startswith(("gpt-5.6-", "gpt-6-"))
    estimated = reported_write is None and billed_write and legacy_write > 0
    write = (
        min(uncached, max(0, reported_write)) if reported_write is not None
        else legacy_write if billed_write else 0
    )
    return LLMResult(
        text="", input_tokens=uncached - legacy_write, output_tokens=output,
        cache_read_tokens=cached, cache_write_tokens=legacy_write, model=model,
        cost_input_tokens=uncached - write, cost_cache_write_tokens=write,
        cache_write_estimated=estimated,
    )


# =====================================================================================
# 툴콜 계약(generate_step). 위의 generate() 경로와 독립이다(워커·일기·복원은 generate()를 쓴다).
#
# generate()는 텍스트 in/텍스트 out이라 도구 호출을 표현할 수 없고, _generate_openai는
# `choices[0].message.content`를 문자열로 가정한다 — 툴콜 응답은 content가 None이라 빈 답변으로
# 오인된다. 아래 계약은 typed transcript로 그 구멍을 닫는다: content=None은 "텍스트 없음"이지
# "빈 답변"이 아니다(text가 None으로 그대로 나간다).
# =====================================================================================


@dataclass(frozen=True)
class UserText:
    text: str
    source_ref: "SourceRef | None" = None


@dataclass(frozen=True)
class AssistantText:
    text: str
    source_ref: "SourceRef | None" = None


@dataclass(frozen=True)
class SystemText:
    """대화 **중간**에 들어가는 서버 소유 블록(요약·기억·서버 상태).

    이게 없으면 chat이 넣은 `role="system"` 항목이 `AssistantText`로 떨어져 **캐피가 과거에
    한 말**로 전달된다. 그러면 서버 정본(장비·루틴)이 대화 기억과 같은 무게로 경쟁하고,
    정본(지금 장비)보다 옛 대화 속 장비가 이길 수 있다.

    맨 앞 system(페르소나)과 달리 이 블록은 **최근 원문 뒤**에 온다 — 자주 바뀌므로 캐시
    프리픽스에 두면 매 턴 전체가 다시 청구된다.
    """

    text: str
    source_ref: "SourceRef | None" = None


@dataclass
class ToolCall:
    """모델이 요청한 도구 호출 1건.

    arguments는 validation_error가 None일 때만 검증 완료 값이다. 인자 JSON 파싱 실패·미지 도구명·
    스키마 불일치는 여기서 validation_error로 표시만 하고 **실행하지 않는다** — 호출측이
    unavailable_result()로 형식만 닫는다.
    """
    call_id: str
    tool_name: str
    arguments: dict
    validation_error: str | None = None  # malformed_json|unknown_tool|schema_mismatch|malformed_call


@dataclass(frozen=True)
class AssistantToolCalls:
    calls: tuple[ToolCall, ...]


@dataclass(frozen=True)
class ControlIntent:
    """모델이 표명한 기억 제어 의도. 호출측 Phase 2만 이를 durable 변경으로 적용한다.

    자유문 정규식으로 보충하지 않는다(control_tools로 넘긴 도구명만 인식). kind는 "pin"|"forget"뿐이고
    그 밖은 validation error로 버린다.
    """
    kind: str
    target_fact_ids: tuple[uuid.UUID, ...] = ()
    value: str | None = None
    future_learning: str = "allow"


@dataclass(frozen=True)
class GroundedRef:
    """최종 응답이 선택한 서버 후보 식별자.

    모델이 만든 식별자는 아직 신뢰하지 않는다. 런타임이 같은 턴의 원본 도구 결과 allowlist와
    대조한 뒤에만 Phase B로 넘긴다.
    """

    ref_type: str
    ref_id: str


@dataclass(frozen=True)
class FinalResponse:
    """텍스트와 제어 정보를 분리한 최소 final sidecar."""

    text: str
    response_mode: str = "summary"
    selected_refs: tuple[GroundedRef, ...] = ()
    focus_ref: GroundedRef | None = None
    control_intents: tuple[ControlIntent, ...] = ()


CONTROL_INTENT_KINDS = ("pin", "forget")


@dataclass(frozen=True)
class ToolResult:
    """도구 실행 결과 1건. 불변식: unavailable → data=None + 비어있지 않은 error_code / ok → error_code=None."""
    call_id: str
    tool_name: str
    status: Literal["ok", "unavailable"]
    data: dict | list | None
    schema_version: Literal[1] = 1
    error_code: str | None = None  # timeout|cancelled|invalid_arguments|tool_call_limit|dependency_error|internal
    truncated: bool = False
    duration_ms: int = 0  # trace 전용 — 모델 wire에 넣지 않는다


TranscriptItem = UserText | AssistantText | SystemText | AssistantToolCalls | ToolResult


@dataclass
class StepResult:
    text: str | None  # None = 텍스트 블록 없음(툴콜만). 빈 답변("")과 구분해야 한다
    tool_calls: list[ToolCall]
    finish_reason: str
    usage: LlmCall
    control_intents: list[ControlIntent] = field(default_factory=list)
    final_response: FinalResponse | None = None
    raw_tool_calls: int = 0
    rejected_final_responses: int = 0


class ToolContractError(ValueError):
    """typed transcript가 계약을 어겨 모델 호출을 만들 수 없음(호출 전에 터진다)."""


class UnsupportedProviderError(NotImplementedError):
    """툴콜 미지원 provider(Anthropic dormant)."""


def unavailable_result(
    call: ToolCall, *, error_code: str = "invalid_arguments", duration_ms: int = 0
) -> ToolResult:
    """실행하지 않은 호출을 형식만 닫는 ToolResult. 불변식(data=None + error_code)을 강제한다."""
    if not error_code:
        raise ToolContractError("unavailable 결과에는 error_code가 필요하다")
    return ToolResult(
        call_id=call.call_id,
        tool_name=call.tool_name,
        status="unavailable",
        data=None,
        error_code=error_code,
        duration_ms=duration_ms,
    )


def _check_result(r: ToolResult) -> None:
    if r.status == "unavailable":
        if r.data is not None:
            raise ToolContractError(f"unavailable 결과에 data가 있다 call_id={r.call_id}")
        if not r.error_code:
            raise ToolContractError(f"unavailable 결과에 error_code가 없다 call_id={r.call_id}")
    elif r.error_code is not None:
        raise ToolContractError(f"ok 결과에 error_code가 있다 call_id={r.call_id}")


def _dump_args(arguments: dict) -> str:
    """wire용 인자 직렬화 — 결정적(sort_keys)이라 같은 인자면 같은 문자열 = 프리픽스 캐시가 산다."""
    return json.dumps(arguments, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def _dump_result(r: ToolResult) -> str:
    """모델이 읽는 도구 결과 JSON. duration_ms는 trace 전용이라 넣지 않는다."""
    return json.dumps(
        {
            "schema_version": r.schema_version,
            "tool": r.tool_name,
            "status": r.status,
            "data": r.data,
            "error_code": r.error_code,
            "truncated": r.truncated,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


def to_openai_messages(
    system: str | list[str], transcript: Sequence[TranscriptItem]
) -> list[dict]:
    """typed transcript → OpenAI wire 메시지.

    형식 완결성을 여기서 강제한다: assistant tool call 메시지 뒤에는 **원래 순서대로** 모든 call_id의
    tool message가 정확히 하나씩 와야 하고, 하나라도 비면 다음 호출을 만들지 않고 예외를 던진다
    (미완결 transcript를 그대로 보내면 OpenAI 400이거나 더 나쁘게는 무응답 턴이 된다).
    """
    sys = system if isinstance(system, str) else "\n\n".join(b for b in system if b)
    messages: list[dict] = [{"role": "system", "content": sys}] if sys else []
    pending: list[ToolCall] = []  # 아직 결과가 안 붙은 호출(원래 순서)

    def _require_closed(item: object) -> None:
        if pending:
            missing = ", ".join(c.call_id for c in pending)
            raise ToolContractError(
                f"결과가 없는 tool call이 남아 있다: {missing} (다음 항목={type(item).__name__})"
            )

    for item in transcript:
        if isinstance(item, UserText):
            _require_closed(item)
            messages.append({"role": "user", "content": item.text})
        elif isinstance(item, AssistantText):
            _require_closed(item)
            messages.append({"role": "assistant", "content": item.text})
        elif isinstance(item, SystemText):
            # 서버 소유 블록. assistant로 떨어뜨리면 캐피가 한 말이 되어 정본 권위를 잃는다.
            _require_closed(item)
            messages.append({"role": "system", "content": item.text})
        elif isinstance(item, AssistantToolCalls):
            _require_closed(item)
            if not item.calls:
                raise ToolContractError("빈 AssistantToolCalls")
            ids = [c.call_id for c in item.calls]
            if len(set(ids)) != len(ids):
                raise ToolContractError(f"call_id 중복: {ids}")
            messages.append(
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [
                        {
                            "id": c.call_id,
                            "type": "function",
                            "function": {
                                "name": c.tool_name,
                                "arguments": _dump_args(c.arguments),
                            },
                        }
                        for c in item.calls
                    ],
                }
            )
            pending = list(item.calls)
        elif isinstance(item, ToolResult):
            if not pending:
                raise ToolContractError(f"짝 없는 tool 결과 call_id={item.call_id}")
            expected = pending.pop(0)
            if expected.call_id != item.call_id:
                raise ToolContractError(
                    f"tool 결과 순서 불일치: {expected.call_id} 자리에 {item.call_id}"
                )
            if expected.tool_name != item.tool_name:
                raise ToolContractError(
                    f"tool 결과 도구명 불일치 call_id={item.call_id}: "
                    f"{expected.tool_name} != {item.tool_name}"
                )
            _check_result(item)
            messages.append(
                {"role": "tool", "tool_call_id": item.call_id, "content": _dump_result(item)}
            )
        else:  # pragma: no cover - 타입 계약 위반
            raise ToolContractError(f"알 수 없는 transcript 항목: {type(item).__name__}")
    _require_closed(None)
    return messages


def _tool_names(tools: list[dict] | None) -> set[str]:
    """wire 도구 스키마에서 도구명 집합. 미지 도구명 판정에 쓴다."""
    names = set()
    for t in tools or []:
        fn = t.get("function") if isinstance(t, dict) else None
        name = (fn or {}).get("name") if isinstance(fn, dict) else t.get("name")
        if name:
            names.add(name)
    return names


def _parse_call(
    raw: object,
    index: int,
    *,
    known: set[str],
    input_models: Mapping[str, type[BaseModel]] | None,
) -> ToolCall:
    """wire tool_call 1건 → ToolCall. 검증 실패는 예외가 아니라 validation_error로 표시한다."""
    fn = getattr(raw, "function", None)
    call_id = getattr(raw, "id", None) or f"_missing_{index}"
    name = (getattr(fn, "name", None) or "") if fn is not None else ""
    raw_args = (getattr(fn, "arguments", None) or "") if fn is not None else ""
    if not getattr(raw, "id", None) or not name:
        return ToolCall(call_id, name, {}, validation_error="malformed_call")
    try:
        args = json.loads(raw_args) if raw_args else {}
    except (ValueError, TypeError):
        return ToolCall(call_id, name, {}, validation_error="malformed_json")
    if not isinstance(args, dict):
        return ToolCall(call_id, name, {}, validation_error="malformed_json")
    if known and name not in known:
        return ToolCall(call_id, name, {}, validation_error="unknown_tool")
    model_cls = (input_models or {}).get(name)
    if model_cls is not None:
        try:
            args = model_cls.model_validate(args).model_dump(mode="json")
        except ValidationError:
            return ToolCall(call_id, name, {}, validation_error="schema_mismatch")
    return ToolCall(call_id, name, args)


def _control_intent(call: ToolCall, kind: str) -> ControlIntent | None:
    """control 도구 호출 → ControlIntent. 부적합하면 None(계측만, 실행·저장 없음)."""
    if kind not in CONTROL_INTENT_KINDS or call.validation_error:
        return None
    raw_ids = call.arguments.get("target_fact_ids") or ()
    if isinstance(raw_ids, str) or not isinstance(raw_ids, (list, tuple)):
        return None
    try:
        ids = tuple(uuid.UUID(str(x)) for x in raw_ids)
    except (ValueError, AttributeError, TypeError):
        return None
    value = call.arguments.get("value")
    if value is not None and not isinstance(value, str):
        return None
    future_learning = call.arguments.get("future_learning", "allow")
    if future_learning not in {"allow", "block"}:
        return None
    return ControlIntent(
        kind=kind,
        target_fact_ids=ids,
        value=value,
        future_learning=future_learning,
    )


def _grounded_ref(raw: object) -> GroundedRef | None:
    if not isinstance(raw, dict):
        return None
    ref_type = raw.get("type")
    ref_id = raw.get("id")
    if not isinstance(ref_type, str) or not ref_type or len(ref_type) > 40:
        return None
    if not isinstance(ref_id, str) or not ref_id or len(ref_id) > 128:
        return None
    return GroundedRef(ref_type=ref_type, ref_id=ref_id)


def _final_response(call: ToolCall) -> FinalResponse | None:
    """검증된 finish_response 호출을 내부 sidecar로 바꾼다.

    Pydantic wire 검증은 `_parse_call`이 먼저 수행한다. 여기서는 런타임 dataclass로 옮기며
    중복 reference를 순서 보존 제거한다.
    """
    if call.validation_error:
        return None
    text = call.arguments.get("text")
    mode = call.arguments.get("response_mode", "summary")
    if not isinstance(text, str) or not isinstance(mode, str):
        return None
    refs: list[GroundedRef] = []
    seen: set[tuple[str, str]] = set()
    for raw in call.arguments.get("selected_refs") or ():
        ref = _grounded_ref(raw)
        if ref is None or (ref.ref_type, ref.ref_id) in seen:
            continue
        refs.append(ref)
        seen.add((ref.ref_type, ref.ref_id))
    focus = _grounded_ref(call.arguments.get("focus_ref"))
    intents: list[ControlIntent] = []
    for raw in call.arguments.get("control_intents") or ():
        if not isinstance(raw, dict):
            continue
        pseudo = ToolCall(
            call_id=call.call_id,
            tool_name="finish_response",
            arguments=raw,
        )
        intent = _control_intent(pseudo, str(raw.get("kind") or ""))
        if intent is not None:
            intents.append(intent)
    return FinalResponse(
        text=text,
        response_mode=mode,
        selected_refs=tuple(refs),
        focus_ref=focus,
        control_intents=tuple(intents),
    )


def _step_usage(u: object, model: str, purpose: str) -> LlmCall:
    """OpenAI usage → 회계 단위 LlmCall. 버킷 배분 규칙은 _generate_openai과 동일(등가 테스트로 고정)."""
    r = _openai_usage(u, model)
    return LlmCall(
        provider="openai",
        model=model,
        purpose=purpose,
        input_tokens=r.input_tokens,
        output_tokens=r.output_tokens,
        cache_read_tokens=r.cache_read_tokens,
        cache_write_tokens=r.cache_write_tokens,
        billable=billable_tokens(r),
    )


async def generate_step(
    system: str | list[str],
    transcript: Sequence[TranscriptItem],
    *,
    tools: list[dict] | None,
    tool_choice: str,
    model: str,
    max_tokens: int,
    timeout: float,
    purpose: str = "tool_decide",
    input_models: Mapping[str, type[BaseModel]] | None = None,
    control_tools: Mapping[str, str] | None = None,
    response_tools: Mapping[str, type[BaseModel]] | None = None,
    ledger: "usage_ledger.LedgerContext | None" = None,
    foreground_deadline: float | None = None,
) -> StepResult:
    """도구 호출을 표현할 수 있는 1 step 호출. OpenAI 경로만(Anthropic은 dormant → 명시적 오류).

    - `content=None`은 빈 답변이 아니라 "텍스트 없음"이다(text=None으로 그대로 반환).
    - `tool_choice="none"`이면 도구를 강제로 못 쓰게 한다 — wire에 그대로 넘기고, 그래도 모델이
      호출을 뱉으면 버린다(최종 step이 다시 루프를 돌지 않게 하는 백스톱).
    - usage는 LlmCall로 반환해 TurnUsage에 그대로 누적한다.
    - control_intents는 control_tools로 넘긴 도구명만 인식하며 호출측이 별도 트랜잭션에서 적용한다.
      이 계층은 직접 쓰지 않고 자유문 정규식으로 보충하지 않는다.
    """
    if provider_for(model) != "openai":
        raise UnsupportedProviderError(
            f"generate_step은 OpenAI 경로만 지원한다(Anthropic 툴콜 미구현·dormant): model={model!r}"
        )
    messages = to_openai_messages(system, transcript)  # 미완결 transcript면 여기서 중단(호출 안 함)
    kwargs: dict = {
        "model": model,
        "messages": messages,
        "max_completion_tokens": max_tokens,
        # GPT-5.6/6 Luna·Sol Chat Completions 도구 경로는 reasoning=none을 사용한다. 이 경로는
        # 5초 안에 결정+도구+최종 응답을 끝내는 저지연 루프이기도 하므로 명시적으로 끈다.
        # 생략하면 모델 기본 reasoning이 적용돼 tools가 있는 요청이 API 400으로 실패한다.
        "reasoning_effort": "none",
        "timeout": _timeout(timeout),
    }
    if tools:
        kwargs["tools"] = tools
        kwargs["tool_choice"] = tool_choice
    # 원가 원장 — purpose는 step별로 다르다(tool_decide / tool_final).
    call_id = None
    if ledger is not None:
        _t_open = perf_counter()
        call_id = await usage_ledger.open_call(
            usage_ledger.with_purpose(ledger, purpose), provider="openai", model=model
        )
        # timeout은 호출측이 **진입 전에** 계산한 값인데 원장 시작 기록(동기 INSERT+COMMIT, 평시 ~3ms,
        # DB 지연·풀 대기 땐 초 단위)이 그 뒤에 돈다. 쓴 만큼 깎아야 턴 마감이 그만큼 밀리지 않는다.
        # 0에 가까워지면 SDK가 곧장 timeout을 내고 런타임이 남은 예산으로 fallback을 고른다.
        kwargs["timeout"] = max(0.001, kwargs["timeout"] - (perf_counter() - _t_open))
    _t0 = perf_counter()
    dispatch_started = False
    try:
        # 도구 루프는 턴 마감 안에서 돈다 — SDK 재시도 대신 같은 timeout 안의 재시도 1회만 하고,
        # 그 밖의 우회는 런타임이 남은 예산을 보고 fallback으로 한다.
        if foreground_deadline is None:
            resp = await _create_in_budget(_no_retry(_get_openai_client()), kwargs, purpose=purpose)
        else:
            kwargs["timeout"] = _foreground_timeout(foreground_deadline, kwargs["timeout"])
            async with asyncio.timeout(kwargs["timeout"]):
                dispatch_started = True
                resp = await _create_in_budget(_no_retry(_get_openai_client()), kwargs, purpose=purpose)
    except BaseException as e:
        latency_ms = _elapsed_ms(_t0)
        # SDK 재시도가 없으니 timeout 안의 시도(최대 2회)가 전부다. request_id는 상태 응답이 있을 때만 있다.
        _log.warning(
            "llm_step_failed %s",
            json.dumps(
                {
                    "purpose": purpose,
                    "error": type(e).__name__,
                    "status": getattr(e, "status_code", None),
                    "timeout_s": round(kwargs["timeout"], 2),
                    "latency_ms": latency_ms,
                },
                ensure_ascii=False,
            ),
        )
        if foreground_deadline is not None and dispatch_started:
            await usage_ledger.close_unknown(call_id, error_code=_foreground_error_code(e))
        elif isinstance(e, Exception):
            await usage_ledger.close_failed(
                call_id, error_code="deadline_before_send" if foreground_deadline is not None else type(e).__name__, latency_ms=latency_ms
            )
        raise

    choices = getattr(resp, "choices", None) or []
    usage = _step_usage(getattr(resp, "usage", None), model, purpose)
    await usage_ledger.close_call(
        call_id, provider="openai", model=model,
        **_openai_usage(getattr(resp, "usage", None), model).ledger_usage(),
        model_snapshot=getattr(resp, "model", None),
        provider_request_id=getattr(resp, "id", None),
        latency_ms=_elapsed_ms(_t0),
        **({"preserve_on_cancel": True} if foreground_deadline is not None else {}),
    )
    if not choices:  # content_filter 등 — 응답을 막지 않고 빈 step으로 닫는다
        return StepResult(text=None, tool_calls=[], finish_reason="", usage=usage, control_intents=[])
    choice = choices[0]
    message = getattr(choice, "message", None)
    text = getattr(message, "content", None) if message is not None else None
    raw_calls = (getattr(message, "tool_calls", None) or []) if message is not None else []

    # control 도구는 tools 스키마에 있든 없든 미지 도구가 아니다(실행은 안 하지만 의도는 읽는다).
    known = _tool_names(tools) | set(control_tools or {}) | set(response_tools or {})
    calls: list[ToolCall] = []
    intents: list[ControlIntent] = []
    final_response: FinalResponse | None = None
    rejected_final_responses = 0
    for i, raw in enumerate(raw_calls):
        call = _parse_call(raw, i, known=known, input_models=input_models)
        if call.tool_name in (response_tools or {}):
            candidate = _final_response(call)
            if candidate is None:
                rejected_final_responses += 1
                _log.info("final response 폐기 tool=%s reason=validation", call.tool_name)
            elif final_response is None:
                final_response = candidate
            else:
                _log.info("중복 final response 폐기 tool=%s", call.tool_name)
            continue
        kind = (control_tools or {}).get(call.tool_name)
        if kind is not None:  # control 도구는 실행 대상이 아니다(shadow만)
            intent = _control_intent(call, kind)
            if intent is None:
                _log.info("control intent 폐기 tool=%s reason=validation", call.tool_name)
            else:
                intents.append(intent)
            continue
        calls.append(call)
    if tool_choice == "none" and calls:
        _log.warning("tool_choice=none인데 모델이 도구를 호출해 버린다 n=%d", len(calls))
        calls = []
    return StepResult(
        text=text,
        tool_calls=calls,
        finish_reason=getattr(choice, "finish_reason", "") or "",
        usage=usage,
        control_intents=intents,
        final_response=final_response,
        raw_tool_calls=len(raw_calls),
        rejected_final_responses=rejected_final_responses,
    )
