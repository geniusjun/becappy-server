"""구조화 진행 정보의 변경 적용과 원문 처리 완료 검사.

모델이 출력하지 않은 기존 항목은 서버가 유지한다. 이 모듈은 사실·선호를
요약에서 추출하지 않으며 safety 종류의 원문을 파생 정보로 되돌리지 않는다.
"""
from __future__ import annotations

from app.services.conversation import message_content

import copy
import hashlib
import json
import logging
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timezone
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.message import SUMMARY_EXCLUDED_MESSAGE_KINDS
from app.services.memory import context_compat, retention_release
from app.services.common import memory, naming
from app.config import settings

_log = logging.getLogger("moly-backend")

STATE_SCHEMA = "conversation-progress-v1"
MAX_STATE_BYTES = 24_000
MAX_ACTIVE_TOKENS = 2_048
MAX_UPDATES = 40
# Application safety budget in conservative UTF-8-byte units, not measured
# provider tokens. Foreground personas/tools alone exceed 16k in some locales.
# Keep background/correction budgets independent; never raise their defaults.
FOREGROUND_INPUT_LIMIT = 32_768
_ITEM_ID = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class RetentionError(ValueError):
    """근거·구조·범위가 불완전하다. 기존 상태와 원문을 유지한다."""


async def capture_privacy_epoch(session, *, user_id) -> int | None:
    """Only a new server-owned snapshot may bind the current authorized epoch."""
    from app.services.users import privacy
    barrier = await privacy.load_barrier(session, user_id)
    epoch = barrier.epoch
    if not privacy.authorize_job(barrier, job_type="conversation_checkpoint", payload_epoch=epoch,
                                 mode=settings.privacy_barrier_mode).allowed:
        return None
    return epoch


async def privacy_epoch_matches(session, *, user_id, privacy_epoch, lock: bool = False) -> bool:
    """Never rebind old work. Busy barriers are not missing compatibility rows."""
    from app.services.users import privacy
    if type(privacy_epoch) is not int or privacy_epoch < 0:
        return False
    if lock:
        barrier = await privacy.load_barrier_nonblocking(session, user_id)
        if barrier is None:
            return False
    else:
        barrier = await privacy.load_barrier(session, user_id)
    if barrier.epoch != privacy_epoch:
        return False
    return privacy.authorize_job(barrier, job_type="conversation_checkpoint", payload_epoch=privacy_epoch,
                                 mode=settings.privacy_barrier_mode).allowed


# 공개본: 실제 SQL은 생략했다.
_FLAG_LOCK = text("[공개본에서는 SQL 본문을 생략함: 보존 기능 플래그를 공유 잠금(FOR SHARE)으로 읽기]")


async def enabled_now(session: AsyncSession, *, lock: bool = False) -> bool:
    """게시 트랜잭션은 설정 행을 공유 잠가 끄기와 게시의 순서를 정한다."""
    bound = retention_release.binding()
    if bound is not None:
        await retention_release.require_binding(session, bound, lock=lock)
        if bound.building:
            return True
    if lock:
        row = (await session.execute(_FLAG_LOCK)).first()
        value = row[0] if row is not None else settings.context_retention_v2_enabled
    else:
        from app.services.common import config_store
        values = await config_store.get_config_values(session, ["context_retention_v2_enabled"])
        value = values.get("context_retention_v2_enabled", settings.context_retention_v2_enabled)
    return value is True


# 공개본: 실제 SQL은 생략했다.
_ADOPTED_USER = text("[공개본에서는 SQL 본문을 생략함: 사용자가 구조화 요약을 이미 쓰고 있는지 확인]")


async def adopted_user(session: AsyncSession, *, user_id: uuid.UUID | str,
                       config: dict[str, Any] | None = None, lock: bool = False) -> bool:
    """The global switch admits everyone; published v5 remains readable while off.

    Existing data format is a compatibility check, never a rollout cohort.
    This does not certify legacy sources or advance any processing cursor.
    """
    bound = retention_release.binding()
    if bound is not None:
        await retention_release.require_binding(session, bound, lock=lock)
        return True
    if lock:
        enabled = await enabled_now(session, lock=True)
    else:
        if config is None:
            from app.services.common import config_store
            config = await config_store.get_config_values(session, ["context_retention_v2_enabled", "context_retention_active_preparation"])
        enabled = config.get("context_retention_v2_enabled", settings.context_retention_v2_enabled) is True
    if enabled:
        return True
    if config is None:
        from app.services.common import config_store
        config = await config_store.get_config_values(session, ["context_retention_active_preparation"])
    if config.get("context_retention_active_preparation") is not None:
        await retention_release.resolve(session, config=config, lock=lock)
        return True
    return (await session.scalar(_ADOPTED_USER, {"user_id": user_id})) is True


class EvidenceQuote(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    message_id: StrictInt = Field(gt=0)
    quote: str = Field(min_length=1, max_length=600)
    occurrence: StrictInt | None = Field(default=None, ge=1)


class ProgressUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    op: Literal["add", "amend", "resolve", "dormant"]
    item_id: str = Field(min_length=1, max_length=80)
    kind: Literal["topic", "open_question", "reference"]
    text: str = Field(min_length=1, max_length=600)
    evidence: list[EvidenceQuote] = Field(min_length=1, max_length=8)


class ProgressDelta(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    base_checkpoint_id: str | None
    source_message_ids: list[StrictInt]
    updates: list[ProgressUpdate] = Field(max_length=MAX_UPDATES)


def token_upper_bound(value: str) -> int:
    """토크나이저 미설치 경로의 보수 상한. UTF-8 바이트당 최대 1토큰.

    실제 모델 토큰 수라고 부르지 않는다. 모델별 오차 측정 전 입력 상한과
    작업 예약을 보수적으로 판단하는 값이며 역할·시각 오버헤드는 별도 포함한다.
    """
    return len(value.encode("utf-8"))


def source_tokens(messages: Sequence[Any]) -> int:
    total = 0
    for message in messages:
        body = message.content or ""
        if hasattr(message, "content_ciphertext") or hasattr(message, "content_chars"):
            body = message_content.read_message_content(user_id=message.user_id, legacy_text=message.content,
                ciphertext=getattr(message, "content_ciphertext", None), chars=getattr(message, "content_chars", None))
        total += token_upper_bound(body) + 24
    return total


def assert_input_budget(system, messages, *, tools=(), input_limit: int = 16_384,
                        output_reserve: int = 1_024) -> int:
    """전체 직렬화 입력의 보수 상한을 검사한다. 이 함수는 초과를 고치지 않는다.

    원문을 덜 보내는 경우는 둘뿐이다. 게시된 요약이 덮은 원문을 빼는 경우(`without_covered`)와,
    요약 게시를 기다리지 못한 대화 요청이 그 요청에서만 가장 오래된 원문부터 빼고 "앞 대화가
    빠졌을 수 있다" 안내를 붙이는 경우다. 뒤의 경우도 앵커와 요약 범위는 바꾸지 않는다.
    """
    payload = json.dumps({"system": system, "messages": messages, "tools": tools},
                         ensure_ascii=False, sort_keys=True, default=str)
    bound = token_upper_bound(payload) + 1_024 + max(0, output_reserve)
    if bound > input_limit:
        raise RetentionError("context_input_budget")
    return bound


def fits_input_budget(system, messages, *, tools=(), input_limit: int = 16_384,
                      output_reserve: int = 1_024) -> bool:
    """실제 전체 입력과 필수 입력만 남긴 입력을 같은 계산으로 비교한다.

    호출측이 필수 블록을 명시한다. 역할 이름만 보고 중요 정보를 임의로 빼지 않는다.
    """
    try:
        assert_input_budget(system, messages, tools=tools, input_limit=input_limit,
                            output_reserve=output_reserve)
    except RetentionError:
        return False
    return True


def empty_state() -> dict[str, Any]:
    return {"schema_version": STATE_SCHEMA, "sequence": 0, "items": []}


def validate_state(state: dict[str, Any] | None) -> dict[str, Any]:
    if state is None:
        return empty_state()
    if not isinstance(state, dict) or set(state) != {"schema_version", "sequence", "items"}:
        raise RetentionError("state_schema")
    if state["schema_version"] != STATE_SCHEMA:
        raise RetentionError("state_version")
    if type(state["sequence"]) is not int or state["sequence"] < 0:
        raise RetentionError("state_sequence")
    if not isinstance(state["items"], list):
        raise RetentionError("state_items")
    seen: set[str] = set()
    for item in state["items"]:
        if not isinstance(item, dict) or set(item) != {
            "id", "kind", "text", "status", "evidence", "changed_sequence", "idle_checkpoints"
        }:
            raise RetentionError("state_item_schema")
        if not isinstance(item["id"], str) or not _ITEM_ID.fullmatch(item["id"]) or item["id"] in seen:
            raise RetentionError("state_item_id")
        seen.add(item["id"])
        if item["kind"] not in {"topic", "open_question", "reference"}:
            raise RetentionError("state_item_kind")
        if item["status"] not in {"active", "resolved", "dormant"}:
            raise RetentionError("state_item_status")
        if not isinstance(item["text"], str) or not item["text"].strip() or len(item["text"]) > 600:
            raise RetentionError("state_item_text")
        if not isinstance(item["evidence"], list) or not item["evidence"]:
            raise RetentionError("state_item_evidence")
        for ev in item["evidence"]:
            if not isinstance(ev, dict) or set(ev) != {"message_id", "start_utf8", "end_utf8", "source_hash"}:
                raise RetentionError("state_evidence_schema")
            if any(type(ev[k]) is not int for k in ("message_id", "start_utf8", "end_utf8")):
                raise RetentionError("state_evidence_coordinates")
            if ev["message_id"] <= 0 or not 0 <= ev["start_utf8"] < ev["end_utf8"]:
                raise RetentionError("state_evidence_coordinates")
            if not isinstance(ev["source_hash"], str) or not re.fullmatch(r"[0-9a-f]{64}", ev["source_hash"]):
                raise RetentionError("state_evidence_hash")
        if any(type(item[k]) is not int or item[k] < 0 for k in ("changed_sequence", "idle_checkpoints")):
            raise RetentionError("state_item_sequence")
    if len(json.dumps(state, ensure_ascii=False).encode()) > MAX_STATE_BYTES:
        raise RetentionError("state_budget")
    return copy.deepcopy(state)


def _evidence(update: ProgressUpdate, sources: dict[int, Any]) -> list[dict[str, Any]]:
    evidence = []
    for quote in update.evidence:
        message = sources.get(quote.message_id)
        if message is None or message.kind in SUMMARY_EXCLUDED_MESSAGE_KINDS:
            raise RetentionError("evidence_source")
        body = message.content or ""
        # A repeated literal must identify its occurrence in this provided
        # fragment. Never silently choose the first match. Overlapping starts
        # count too, matching the legacy ambiguity check's find(start+1).
        start = body.find(quote.quote)
        if start < 0:
            raise RetentionError("evidence_quote")
        if quote.occurrence is None:
            if body.find(quote.quote, start + 1) >= 0:
                raise RetentionError("evidence_quote")
        else:
            for _ in range(1, quote.occurrence):
                start = body.find(quote.quote, start + 1)
                if start < 0:
                    raise RetentionError("evidence_quote")
        begin = len(body[:start].encode("utf-8"))
        end = begin + len(quote.quote.encode("utf-8"))
        offset = getattr(message, "start_utf8", 0)
        whole_hash = getattr(message, "source_hash", None)
        segment_end = getattr(message, "end_utf8", None)
        if type(offset) is not int or offset < 0:
            raise RetentionError("evidence_segment")
        if segment_end is not None and segment_end != offset + len(body.encode("utf-8")):
            raise RetentionError("evidence_segment")
        if offset and whole_hash is None:
            raise RetentionError("evidence_segment_hash")
        if whole_hash is not None and (not isinstance(whole_hash, str)
                or not re.fullmatch(r"[0-9a-f]{64}", whole_hash)):
            raise RetentionError("evidence_segment_hash")
        evidence.append({"message_id": message.id, "start_utf8": offset + begin,
                         "end_utf8": offset + end,
                         "source_hash": whole_hash or hashlib.sha256(body.encode("utf-8")).hexdigest()})
    return evidence


# apply_delta가 모델 출력 내용만 보고 거부하는 이유 코드. 입력·구조 검사(excluded_source, evidence_segment*,
# 상태 형식 등)는 넣지 않는다 — 그런 결정적 실패를 "바뀐 것 없음"으로 덮으면 버그가 가려진다.
# delta_parent·delta_source_range도 넣지 않는다. 모델의 되돌려주기 실패이기도 하지만 요청과 검증 대상이
# 어긋난 배선 결함도 같은 코드로 드러나기 때문이다.
OUTPUT_CONTRACT_ERRORS = frozenset({
    "delta_schema", "delta_duplicate_item",
    "delta_item_operation", "delta_item_kind", "open_question_needs_resolution",
    "delta_empty_text", "evidence_source", "evidence_quote",
    "active_state_budget", "state_budget",
})
# provider가 완료 응답을 주지 않은 경우(빈 응답·콘텐츠 필터·한 조각 길이 초과). 같은 원문에서 반복될 수 있다.
INCOMPLETE_OUTPUT = "incomplete_output"


def empty_delta_json(*, previous_id: uuid.UUID | None, messages: Sequence[Any]) -> str:
    """모델이 "바뀐 것 없음"이라고 답한 것과 같은 변경. 근거가 필요 없어 원문 검사를 건너뛰지 않는다."""
    return json.dumps({"base_checkpoint_id": str(previous_id) if previous_id is not None else None,
                       "source_message_ids": sorted(m.id for m in messages), "updates": []})


def apply_delta(
    raw: str, *, previous_state: dict[str, Any] | None, previous_id: uuid.UUID | None,
    messages: Sequence[Any], nickname: str | None = None,
    advance_checkpoint: bool = True, compact_previous: bool = True,
) -> dict[str, Any]:
    """검증된 변경만 적용한다. 누락된 항목의 본문·근거를 다시 생성하지 않는다."""
    state = validate_state(previous_state)
    try:
        delta = ProgressDelta.model_validate_json(raw)
    except ValidationError as exc:
        raise RetentionError("delta_schema") from exc
    expected_id = str(previous_id) if previous_id is not None else None
    if delta.base_checkpoint_id != expected_id:
        raise RetentionError("delta_parent")
    sources = {m.id: m for m in messages}
    if len(sources) != len(messages) or delta.source_message_ids != sorted(sources):
        raise RetentionError("delta_source_range")
    if any(m.kind in SUMMARY_EXCLUDED_MESSAGE_KINDS for m in messages):
        raise RetentionError("excluded_source")
    sequence = state["sequence"] + 1
    # 이전에 게시된 checkpoint에 본문과 종료 근거가 이미 보관된 비활성 항목만
    # 현재 작업 목록에서 뺀다. 이번 변경에서 종료되는 항목은 한 번 게시한 뒤
    # 다음 변경에서 빠진다. 항목은 크기를 이유로 지우지 않는다. 활성 본문이 상한을 넘을 때만
    # 가장 오래 언급되지 않은 주제·지칭을 보관으로 옮긴다(archive_overflow).
    items = {item["id"]: item for item in state["items"]
             if not compact_previous or previous_id is None or item["status"] == "active"}
    changed: set[str] = set()
    for update in delta.updates:
        if not _ITEM_ID.fullmatch(update.item_id) or update.item_id in changed:
            raise RetentionError("delta_duplicate_item")
        changed.add(update.item_id)
        existing = items.get(update.item_id)
        if (update.op == "add") != (existing is None):
            raise RetentionError("delta_item_operation")
        if existing is not None and existing["kind"] != update.kind:
            raise RetentionError("delta_item_kind")
        if update.op == "dormant" and update.kind == "open_question":
            raise RetentionError("open_question_needs_resolution")
        refs = _evidence(update, sources)
        cleaned = memory.sanitize_text(naming.to_placeholder(update.text, nickname) or "").strip()
        if not cleaned:
            raise RetentionError("delta_empty_text")
        item = {"id": update.item_id, "kind": update.kind, "text": cleaned,
                "status": {"resolve": "resolved", "dormant": "dormant"}.get(update.op, "active"),
                "evidence": refs, "changed_sequence": sequence, "idle_checkpoints": 0}
        # 종료·보관은 기존 본문을 보존하고 종료 근거만 추가한다.
        if existing is not None and update.op in {"resolve", "dormant"}:
            item["text"] = existing["text"]
            item["evidence"] = [*existing["evidence"], *refs]
        items[update.item_id] = item
    for key, item in items.items():
        if (not advance_checkpoint or key in changed or item["status"] != "active"
                or item["changed_sequence"] == sequence):
            continue
        item["idle_checkpoints"] += 1
        if item["kind"] != "open_question" and item["idle_checkpoints"] >= 3:
            item["status"] = "dormant"
    archived = archive_overflow(items.values(), keep=changed)
    if archived:
        _log.info("progress_active_archived count=%d", len(archived))
    result = {"schema_version": STATE_SCHEMA,
              "sequence": sequence if advance_checkpoint else state["sequence"],
              "items": sorted(items.values(), key=lambda item: item["id"])}
    validate_state(result)
    render_state(result)
    return result


def _render_active(items) -> str:
    return "\n".join(f"{item['kind']}: {item['text']}" for item in items if item["status"] == "active")


def archive_overflow(items, *, keep=frozenset()) -> list[str]:
    """활성 본문이 상한을 넘으면 가장 오래 언급되지 않은 주제·지칭부터 보관(dormant)으로 옮긴다.

    본문과 근거는 그대로 남아 게시 이력에서 ID로 찾을 수 있다. 미해결 질문과 `keep`의 항목은
    옮기지 않는다. 그것만으로 상한을 넘으면 그대로 두고, 호출자의 상한 검사가 거부한다.
    마지막 언급은 근거의 가장 큰 message_id다. 옮긴 항목 ID를 옮긴 순서로 돌려준다.
    """
    items = sorted(items, key=lambda item: item["id"])
    candidates = sorted(
        (item for item in items
         if item["status"] == "active" and item["kind"] != "open_question" and item["id"] not in keep),
        key=lambda item: (max(ev["message_id"] for ev in item["evidence"]), item["changed_sequence"], item["id"]),
        reverse=True)
    archived = []
    while candidates and token_upper_bound(_render_active(items)) > MAX_ACTIVE_TOKENS:
        item = candidates.pop()
        item["status"] = "dormant"
        archived.append(item["id"])
    return archived


def render_state(state: dict[str, Any] | None) -> str:
    valid = validate_state(state)
    rendered = _render_active(valid["items"])
    if token_upper_bound(rendered) > MAX_ACTIVE_TOKENS:
        raise RetentionError("active_state_budget")
    return rendered


def build_delta_system(language: str | None) -> str:
    # 공개본: 실제 문구/목록은 생략했다.
    return (
        "[공개본에서는 프롬프트 본문을 생략함: 진행 정보 delta 추출기] "
        "출력형식: {\"base_checkpoint_id\":null,\"source_message_ids\":[1],\"updates\":["
        "{\"op\":\"add|amend|resolve|dormant\",\"item_id\":\"stable-id\","
        "\"kind\":\"topic|open_question|reference\",\"text\":\"short text\","
        "\"evidence\":[{\"message_id\":1,\"quote\":\"exact quote\",\"occurrence\":1}]}]}. "
        f"본문 언어는 {language or 'ko'}다. JSON 이외의 설명·코드펜스를 출력하지 않는다."
    )


def build_delta_input(*, previous_state: dict[str, Any] | None, previous_id: uuid.UUID | None,
                      messages: Sequence[Any], compact_previous: bool = True,
                      brief_closed: bool = False) -> str:
    """`brief_closed`: 닫힌 항목(종료·보관)은 본문 없이 id·kind·status만 싣는다. 모델이 같은 ID를 다시
    쓰지 않게 하는 데는 그것으로 충분하다."""
    state = validate_state(previous_state)
    return json.dumps({
        "base_checkpoint_id": str(previous_id) if previous_id else None,
        "source_message_ids": sorted(m.id for m in messages),
        "previous_state": {"schema_version": state["schema_version"],
                           "sequence": state["sequence"],
                           "items": [{key: item[key] for key in (
                                          ("id", "kind", "status") if brief_closed and item["status"] != "active"
                                          else ("id", "kind", "text", "status"))}
                                     for item in state["items"]
                                     if not compact_previous or previous_id is None
                                     or item["status"] == "active"]},
        "messages": [{"id": m.id, "sender": m.sender, "kind": m.kind,
                      "content": m.content, "created_at": str(m.created_at) if m.created_at else None}
                     for m in messages],
    }, ensure_ascii=False, sort_keys=True)


# 공개본: 실제 SQL은 생략했다.
_PROGRESS_SOURCES = text("[공개본에서는 SQL 본문을 생략함: 근거 메시지 조회]")

# 공개본: 실제 SQL은 생략했다.
_HISTORICAL_ITEM = text("[공개본에서는 SQL 본문을 생략함: 이전 요약 항목 펼쳐 조회(jsonb_array_elements)]")


async def load_historical_item(session: AsyncSession, *, user_id: uuid.UUID | str,
                               generation: int, item_id: str) -> dict[str, Any] | None:
    """작업 목록 밖의 정확한 ID를 이력에서 찾고 현재 원문으로 근거를 재검증한다.

    반환은 이력 자료다. 응답에 자동 주입하거나 활성 상태로 승격하지 않는다.
    재개는 새 원문을 근거로 add를 적용해야 한다.
    """
    if not isinstance(item_id, str) or not _ITEM_ID.fullmatch(item_id):
        raise RetentionError("history_item_id")
    row = (await retention_release.execute(session, _HISTORICAL_ITEM, {
        "user_id": user_id, "generation": generation, "item_id": item_id,
    })).first()
    if row is None:
        return None
    state = {**empty_state(), "items": [row[2]]}
    valid = validate_state(state)
    await validate_progress_sources(session, user_id=user_id, state=valid)
    return {"checkpoint_id": str(row[0]), "through_message_id": int(row[1]),
            "item": valid["items"][0]}


async def validate_progress_sources(session: AsyncSession, *, user_id: uuid.UUID | str,
                                    state: dict[str, Any] | None) -> None:
    valid = validate_state(state)
    refs = [ref for item in valid["items"] for ref in item["evidence"]]
    if not refs:
        return
    rows = (await session.execute(_PROGRESS_SOURCES, {
        "user_id": user_id, "ids": sorted({ref["message_id"] for ref in refs}),
    })).all()
    sources = {row[0]: (row[1], message_content.read_message_content(user_id=user_id,
        legacy_text=row[2], ciphertext=row[3] if len(row)>3 else None,
        chars=row[4] if len(row)>4 else None)) for row in rows}
    for ref in refs:
        source = sources.get(ref["message_id"])
        if source is None or source[0] in SUMMARY_EXCLUDED_MESSAGE_KINDS:
            raise RetentionError("progress_source_excluded")
        body = source[1].encode("utf-8")
        if hashlib.sha256(body).hexdigest() != ref["source_hash"]:
            raise RetentionError("progress_source_changed")
        if not 0 <= ref["start_utf8"] < ref["end_utf8"] <= len(body):
            raise RetentionError("progress_source_span")
        try:
            body[ref["start_utf8"]:ref["end_utf8"]].decode("utf-8")
        except UnicodeDecodeError as exc:
            raise RetentionError("progress_source_utf8") from exc


# 공개본: 실제 SQL은 생략했다.
_REQUIRED = text("[공개본에서는 SQL 본문을 생략함: 반드시 넣을 기억 조회]")

# 공개본: 실제 SQL은 생략했다.
_REQUIRED_SOURCES = text("[공개본에서는 SQL 본문을 생략함: 반드시 넣을 기억의 근거 구절과 원문 조회]")


# 공개본: 실제 SQL은 생략했다.
_REQUIRED_LEGACY_CANONICAL = text("[공개본에서는 SQL 본문을 생략함: 이전 형식 기억의 원래 후보 문장 조회]")


async def _required_legacy_texts(session, *, user_id, rows, canonical_overrides):
    from app.services.memory import provided_memory
    identities = [row[0] for row in rows]
    try:
        overrides = provided_memory._overrides(canonical_overrides, set(identities))
        missing = [row[0] for row in rows if row[1] is None and row[0] not in overrides]
        if missing:
            available = (await session.execute(_REQUIRED_LEGACY_CANONICAL,
                {"user_id": user_id, "ids": missing})).all()
            for identity, digest, candidates, owner, data, body in available:
                values = list(candidates or ())
                if owner == str(user_id):
                    values.extend((data, body))
                approved = set()
                for value in values:
                    try:
                        approved.add(provided_memory.certified_legacy_text(value, digest))
                    except provided_memory.ProvidedMemoryError:
                        continue
                if len(approved) != 1:
                    raise RetentionError("required_legacy_unproved")
                overrides[identity] = next(iter(approved))
        return {row[0]: (provided_memory.certified_legacy_text(overrides.get(row[0]), row[3])
                if row[1] is None else row[1]) for row in rows}
    except provided_memory.ProvidedMemoryError as exc:
        raise RetentionError("required_legacy_unproved") from exc


async def load_required_facts(session: AsyncSession, *, user_id: uuid.UUID | str,
                              generation: int, referenced_ids: Sequence[uuid.UUID | str] = (),
                              canonical_overrides=None) -> str:
    """필수 사실을 exact subset으로 읽는다. NULL legacy는 자료만 인증하며 쓰지 않는다."""
    if type(generation) is not int or generation < 0:
        raise RetentionError("required_generation")
    try:
        references = [uuid.UUID(str(value)) for value in referenced_ids]
    except (ValueError, TypeError, AttributeError) as exc:
        raise RetentionError("required_reference_id") from exc
    if len(references) > 256:
        raise RetentionError("required_facts_budget")
    rows = (await session.execute(_REQUIRED, {
        "user_id": user_id, "generation": generation, "referenced_ids": references,
    })).all()
    if len(rows) > 256:
        raise RetentionError("required_facts_budget")
    texts = await _required_legacy_texts(session, user_id=user_id, rows=rows,
        canonical_overrides=canonical_overrides) if rows else {}
    if rows:
        from app.services.memory.mem0_ingest import candidate_hash
        source_rows = (await session.execute(_REQUIRED_SOURCES, {
            "user_id": user_id, "ids": [row[0] for row in rows],
        })).all()
        verified = set()
        for source in source_rows:
            if (source[8] != "normal" or source[2] != "user" or source[9] != "user"
                    or source[3] not in {"explicit_user", "confirmed_user"}):
                raise RetentionError("required_source_excluded")
            data = memory.sanitize_text(message_content.read_message_content(user_id=user_id,
                legacy_text=source[7], ciphertext=source[10] if len(source)>10 else None,
                chars=source[11] if len(source)>11 else None)).encode("utf-8")
            start, end = source[4], source[5]
            if type(start) is not int or type(end) is not int or not 0 <= start < end <= len(data):
                raise RetentionError("required_source_span")
            try:
                data[start:end].decode("utf-8")
            except UnicodeDecodeError as exc:
                raise RetentionError("required_source_utf8") from exc
            if hashlib.sha256(data[start:end]).hexdigest() != source[6]:
                raise RetentionError("required_source_changed")
            verified.add(source[0])
        for row in rows:
            if row[0] not in verified or not texts[row[0]] or candidate_hash(texts[row[0]]) != row[3]:
                raise RetentionError("required_fact_unverified")
    rendered = "\n".join(memory.sanitize_text(texts[row[0]]) for row in rows)
    if token_upper_bound(rendered) > 2_048:
        raise RetentionError("required_facts_budget")
    return rendered


# 공개본: 실제 SQL은 생략했다.
_COVERAGE = text("[공개본에서는 SQL 본문을 생략함: 요약이 덮은 범위와 남은 원문 집계]")

_CORRECTION = re.compile(
    r"정정|잘못\s*(?:말|알|기억)|(?:아니라|아니고)|"
    r"(?:아니|아냐)[,，]?\s*(?:그게|그거|그건|내가|말한|기억한)|"
    r"(?:이제|이젠|더\s*이상).{0,45}(?:아니|안\s|않)|"
    r"\b(?:correction|no longer|not anymore|I meant)\b|"
    r"\bactually\b.{0,45}\b(?:not|instead|my|I)\b|"
    r"訂正|言い間違|じゃなく|ではなく|もう.{0,30}(?:ない|ません)", re.IGNORECASE,
)
# 공개본: 실제 SQL은 생략했다.
_PENDING_CORRECTIONS = text("[공개본에서는 SQL 본문을 생략함: 아직 반영되지 않은 정정 발화 조회]")
CORRECTION_PAGE_SIZE = 200
MAX_CORRECTION_SOURCE_BYTES = 16_384


def correction_candidate(value: str) -> bool:
    """명시 정정 후보의 보수적 차단용 단서. 의미 추출이나 사실 변경을 하지 않는다."""
    from app.services.memory.mem0_ingest import mentions_forget_request
    return bool(_CORRECTION.search(value or "")) or mentions_forget_request(value)


async def pending_correction(session: AsyncSession, *, user_id: uuid.UUID | str,
                             generation: int, current_text: str) -> bool:
    if correction_candidate(current_text):
        return True
    pending_sql = _PENDING_CORRECTIONS
    pending_params = {}
    baseline = None
    if retention_release.binding() is not None:
        pending_params["contract_through"] = await retention_release.contract_cursor(
            session, user_id=user_id, generation=generation)
        # 공개본: 실제 SQL은 생략했다.
        pending_sql = text("[공개본에서는 SQL 본문을 생략함: 주어진 약속 처리 위치 이후의 정정 발화 조회]")
    else:
        baseline = await context_compat.load(session, user_id, generation)
        if baseline is not None:
            from app.services.memory import contract_repo
            pending_params['contract_through'] = await contract_repo.effective_contract_cursor(
                session, user_id=user_id, generation=generation, compat_baseline=baseline)
            # 공개본: 실제 SQL은 생략했다.
            pending_sql = text("[공개본에서는 SQL 본문을 생략함: 주어진 약속 처리 위치 이후의 정정 발화 조회]")
    after_id = baseline.source_after if baseline is not None else 0
    source_bytes = 0
    while True:
        rows = (await session.execute(retention_release.checkpoint_sql(pending_sql), retention_release.params({**pending_params,
            "user_id": user_id, "generation": generation, "after_id": after_id,
            "page_size": CORRECTION_PAGE_SIZE,
        }))).all()
        for row in rows:
            identity = row[0]
            content = message_content.read_message_content(user_id=user_id, legacy_text=row[1],
                ciphertext=row[2] if len(row)>2 else None, chars=row[3] if len(row)>3 else None)
            if type(identity) is not int or identity<=after_id:
                raise RetentionError("correction_source_order")
            after_id = identity
            body = content or ""
            if correction_candidate(body):
                return True
            source_bytes += token_upper_bound(body) + 24
            if source_bytes > MAX_CORRECTION_SOURCE_BYTES:
                raise RetentionError("correction_processing_backlog")
        if len(rows)<CORRECTION_PAGE_SIZE:
            return False


# 공개본: 실제 SQL은 생략했다.
_CONTRACT_ACTIVE = text("[공개본에서는 SQL 본문을 생략함: 진행 중인 약속 정리 작업이 있는지 확인]")
# 공개본: 실제 SQL은 생략했다.
_CONTRACT_BASE_JOB = text("[공개본에서는 SQL 본문을 생략함: dedup 키로 기준 약속 정리 작업 찾기]")
# 0번째 열(state)은 그대로 두고 dead 재생성 판단에 쓰는 열만 뒤에 붙인다.
# 마지막 열(no_model)은 상한 뒤 모델 없이 진행만 하는 마지막 작업 표시다.
# 공개본: 실제 SQL은 생략했다.
_CONTRACT_LATEST_TERMINAL = text("[공개본에서는 SQL 본문을 생략함: 가장 최근에 끝난 약속 정리 작업 조회]")
# 공개본: 실제 SQL은 생략했다.
_CONTRACT_UNPROCESSED_TERMINAL = text("[공개본에서는 SQL 본문을 생략함: 결과가 반영되지 않은 끝난 약속 정리 작업 조회]")

# dead가 된 약속 정리 작업을 시간을 두고 다시 만드는 일시 장애 코드. 소비자·회수 작업이 실제로
# 남기는 값이다(app/services/queue/jobs.py ERROR_* 상수와 worker/consumer.py).
_CONTRACT_TRANSIENT_DEAD_CODES = frozenset({
    "unexpected_error",      # worker/consumer.py: 분류되지 않은 예외(모델 호출 장애 등)
    "timeout",               # worker/consumer.py: 작업 시간 초과
    "lease_expired",         # jobs.ERROR_LEASE_EXPIRED: 처리 권한 만료 후 회수
    "attempts_exhausted",    # jobs.ERROR_ATTEMPTS_EXHAUSTED: 처리 권한 만료 상태로 시도 소진
    # 대체 출력 모드의 남은 호출 수가 0인 채로 다시 잡힌 경우. 내용 실패는 마지막 호출에서
    # 진행하므로, 여기 오는 것은 앞 호출의 일시 장애 뒤뿐이다.
    "contract_fallback_attempts_exhausted",
})
# 내용 실패 코드. 마지막 시도에서는 더 이상 dead가 되지 않는다. 그 전에 이미 dead가 된
# 원본 작업(redo_depth 없음)만 한 번 다시 만든다.
_CONTRACT_CONTENT_DEAD_CODES = frozenset({
    "contract_retention_evidence", "contract_retention_schema", "contract_retention_length",
    "contract_retention_merge", "contract_retention_budget", "contract_retention_incomplete",
})


def contract_redo(row, *, now: datetime):
    """마지막 종료 작업(row)이 dead일 때 다시 만들 작업(`jobs.DeadRedo`), 아니면 None.

    row = `_CONTRACT_LATEST_TERMINAL` 결과(state, id, finished_at, last_error_code, redo_depth, no_model).
    `exhausted`면 모델을 다시 부르지 않고 커서만 넘기는 마지막 작업 한 건을 만든다.
    그 마지막 작업(no_model)이 dead가 되면 아무것도 만들지 않는다(같은 작업이 반복되지 않게).
    """
    from app.services.queue import jobs
    if len(row) > 5 and row[5] == "true":
        return None
    return jobs.dead_redo(row, now=now, repeat_codes=_CONTRACT_TRANSIENT_DEAD_CODES,
                          original_once_codes=_CONTRACT_CONTENT_DEAD_CODES)


async def enqueue_contract_processing(session: AsyncSession, *, user_id: uuid.UUID | str,
                                      generation: int, through_id: int, privacy_epoch: int | None = None,
                                      config: dict | None = None):
    """현재 턴과 같은 커밋에서 명시 선호/정정의 기존 계약 작업을 예약한다."""
    from app.services.memory import contract_repo
    from app.services.queue import jobs
    if (retention_release.binding() is None and config is not None
            and config.get("context_retention_active_preparation") is not None):
        # A new child plan captures current publication identity explicitly;
        # the already-running public fact job itself remains unbound.
        from app.services.memory.retention_preparation_context import use_binding
        value = await retention_release.resolve(session, config=config)
        with use_binding(value):
            return await enqueue_contract_processing(session, user_id=user_id,
                generation=generation, through_id=through_id, privacy_epoch=privacy_epoch)
    epoch = await capture_privacy_epoch(session, user_id=user_id) if privacy_epoch is None else privacy_epoch
    if epoch is None or not await privacy_epoch_matches(session, user_id=user_id, privacy_epoch=epoch):
        return None
    if retention_release.binding() is not None:
        cursor = await retention_release.contract_cursor(session, user_id=user_id, generation=generation)
        baseline = None
    else:
        baseline = await context_compat.load(session, user_id, generation)
        if baseline is None and (await session.scalar(_ADOPTED_USER, {"user_id": user_id})) is not True:
            return None  # First real request captures its visible suffix; never scan inactive history.
        cursor = await contract_repo.effective_contract_cursor(session, user_id=user_id,
            generation=generation, compat_baseline=baseline)
    if cursor is None or int(cursor) >= through_id:
        return None
    params = {"user_id": user_id, "generation": generation, "through_id": through_id,
              "cursor": int(cursor),
              "dedup_key": retention_release.dedup_key(f"contract-retention:{user_id}:{generation}:{int(cursor)}:{through_id}")}
    if await session.scalar(retention_release.job_sql(_CONTRACT_ACTIVE), retention_release.params(params)) is not None:
        return None
    latest_terminal = (await session.execute(retention_release.job_sql(_CONTRACT_LATEST_TERMINAL), retention_release.params(params))).first()
    if latest_terminal is not None and latest_terminal[0] == "dead":
        # 일시 장애로 dead가 된 경우만 시간을 두고(30분·1시간·2시간·4시간) 다시 만든다.
        # 결정적 실패(예: 입력 한도)는 다시 만들지 않는다. 같은 dead마다 한 건만 생기도록
        # dead id로 dedup하고, payload는 죽은 작업 것을 복제하지 않고 지금 기준으로 새로 만든다.
        redo = contract_redo(latest_terminal, now=datetime.now(timezone.utc))
        if redo is None:
            return None
        dead_id = str(latest_terminal[1])
        payload = {"retention_enabled": True, "memory_generation": generation,
                   "through_message_id": through_id, "after_message_id": int(cursor), "privacy_epoch": epoch,
                   "redo_of": dead_id, "redo_depth": redo.depth}
        key = f"contract-retention-redo:{dead_id}"
        if redo.exhausted:
            # 상한(jobs.REDO_MAX_DEPTH): 모델을 다시 부르지 않는 마지막 작업 한 건. 문서는 그대로 두고
            # 이 범위의 커서만 넘겨 요약 게시가 영구히 멈추지 않게 한다.
            payload["no_model"] = True
            key = f"contract-retention-skip:{dead_id}"
        if baseline is not None:
            payload['baseline_binding'] = baseline.payload()
        made = await jobs.enqueue(session, queue=jobs.QUEUE_MEMORY, job_type="contract_compile",
            user_id=user_id, dedup_key=key, payload=payload, max_attempts=3)
        if made is not None:
            _log.info("%s dead_job=%s error_code=%s redo_depth=%d",
                      "contract_redo_exhausted_skip_enqueued" if redo.exhausted else "contract_redo_enqueued",
                      dead_id, latest_terminal[3], redo.depth)
        return made
    existing = (await session.execute(retention_release.job_sql(_CONTRACT_BASE_JOB), retention_release.params(params))).first()
    if existing is None and latest_terminal is None:
        payload = {"retention_enabled": True, "memory_generation": generation,
                   "through_message_id": through_id, "after_message_id": int(cursor), "privacy_epoch": epoch}
        if baseline is not None:
            payload['baseline_binding'] = baseline.payload()
        key = params["dedup_key"]
    else:
        terminal_sql = _CONTRACT_UNPROCESSED_TERMINAL
        if retention_release.binding() is not None or baseline is not None:
            # 공개본: 실제 SQL은 생략했다.
            terminal_sql = text("[공개본에서는 SQL 본문을 생략함: 처리 위치 조건을 뺀 같은 조회]")
        terminal = (await session.execute(retention_release.job_sql(terminal_sql), retention_release.params(params))).first()
        if terminal is None:
            return None
        payload = terminal[1] if isinstance(terminal[1], dict) else json.loads(terminal[1])
        if (payload.get("retention_enabled") is not True
                or payload.get("memory_generation") != generation
                or payload.get("through_message_id") != through_id):
            raise RetentionError("contract_resume_plan_changed")
        if payload.get("privacy_epoch") != epoch or type(payload.get("privacy_epoch")) is not int:
            return None  # Old/unbound or stale work cannot adopt a fresh privacy epoch.
        if payload.get('baseline_binding') != (baseline.payload() if baseline is not None else None):
            return None  # Never rebind a partial plan to a new visible boundary.
        payload = {**payload, "after_message_id": int(cursor)}
        key = f"contract-retention-resume:{terminal[0]}"
    return await jobs.enqueue(session, queue=jobs.QUEUE_MEMORY, job_type="contract_compile",
        user_id=user_id, dedup_key=key, payload=payload, max_attempts=3)


async def processing_complete(session: AsyncSession, *, user_id: uuid.UUID | str,
                              generation: int, through_id: int) -> bool:
    """이 범위의 실제 사실·선호 완료와 정책 제외를 함께 확인한다."""
    baseline = (await context_compat.load(session, user_id, generation)
                if retention_release.binding() is None else None)
    row = (await session.execute(_COVERAGE, {
        "user_id": user_id, "generation": generation, "through_id": through_id,
        "after_id": baseline.source_after if baseline is not None else 0,
    })).first()
    if row is not None and retention_release.binding() is not None:
        row = list(row)
        row[1] = generation
        row[2] = await retention_release.contract_cursor(session, user_id=user_id, generation=generation)
    elif row is not None and baseline is not None:
        from app.services.memory import contract_repo
        row = list(row)
        row[1] = generation
        row[2] = await contract_repo.effective_contract_cursor(session, user_id=user_id,
            generation=generation, compat_baseline=baseline)
    if row is None or int(row[0]) != generation:
        return False
    if int(row[6]) == 0:  # safety/운세 등 정책 제외만 있는 범위
        return True
    return (int(row[1]) == generation and int(row[2]) >= int(row[6])
            and row[3] == "v2" and row[4] == "ready"
            and int(row[5] or 0) >= int(row[7]) and int(row[8]) == 0
            and not row[9] and not row[10])
