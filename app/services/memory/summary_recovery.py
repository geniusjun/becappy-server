"""Verify replacement of exhausted legacy summaries; never replay or mutate jobs.

Only a published checkpoint backed by a successful job with the complete failed
source set can settle an incident. A larger numeric boundary is not evidence.
"""

from __future__ import annotations

from app.services.conversation import message_content

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import json
import re
import uuid

from sqlalchemy import text

from app.services.memory import checkpoint

ERRORS = frozenset({"summary_invalid", "summary_llm_failed"})
VERSIONS = frozenset({checkpoint.LEGACY_SUMMARIZER_VERSION, checkpoint.SUMMARIZER_VERSION})
RECEIPT_KEY = "monitoring:summary_recovery_receipts:v1"
MAX_RECEIPTS = 1024
MAX_FAILURES = 50
MAX_CANDIDATES = 20
MAX_SOURCE_ROWS = 4000
GRACE = timedelta(minutes=15)


def grouped_failure(job_type, error_code):
    return job_type == checkpoint.JOB_CONVERSATION_CHECKPOINT and error_code in ERRORS


def _dict(value):
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except (ValueError, TypeError):
            return {}
    return value if isinstance(value, dict) else {}


def _wire_hash(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _identity(value):
    return uuid.UUID(str(value))


def _manifest(job, *, current_generation, parents, source_rows):
    """Recompute the exact producer hash from original source and parent rows."""
    payload = _dict(job.get("payload"))
    generation = payload.get("memory_generation")
    ids = payload.get("source_message_ids")
    version = payload.get("summarizer_version")
    if (
        payload.get("schema_version") != checkpoint.SCHEMA_VERSION
        or type(generation) is not int
        or generation < 0
        or generation != current_generation
        or version not in VERSIONS
        or payload.get("retention_preparation_id") is not None
        or payload.get("mode") is not None
        or not isinstance(ids, list)
        or not ids
        or len(ids) > MAX_SOURCE_ROWS
        or any(type(mid) is not int or mid <= 0 for mid in ids)
        or len(set(ids)) != len(ids)
        or ids != sorted(ids)
        or type(payload.get("through_message_id")) is not int
        or payload["through_message_id"] != ids[-1]
        or not isinstance(payload.get("source_hash"), str)
        or re.fullmatch(r"[0-9a-f]{64}", payload["source_hash"]) is None
        or job.get("payload_redacted_at") is not None
        or _wire_hash(payload) != job.get("payload_hash")
    ):
        return None
    owner = _identity(job["user_id"])
    selected = []
    for mid in ids:
        row = source_rows.get(mid)
        if row is None or _identity(row["user_id"]) != owner:
            return None
        selected.append(
            checkpoint.SourceMessage(
                mid, row["sender"], row["kind"], row["content"], row.get("created_at")
            )
        )
    previous = None
    previous_id = payload.get("previous_checkpoint_id")
    if previous_id is not None:
        parent = parents.get(str(_identity(previous_id)))
        if (
            parent is None
            or _identity(parent["user_id"]) != owner
            or parent["memory_generation"] != generation
            or parent["publish_state"] != "published"
            or payload.get("previous_through_message_id") != parent["through_message_id"]
            or parent["through_message_id"] >= ids[0]
        ):
            return None
        previous = checkpoint.Checkpoint(
            _identity(parent["id"]),
            parent["through_message_id"],
            parent["summary"],
            parent["version"],
            parent["source_hash"],
        )
    elif payload.get("previous_through_message_id") is not None:
        return None
    if (
        checkpoint.source_hash(previous=previous, messages=selected, version=version)
        != payload["source_hash"]
    ):
        return None
    return payload, frozenset(ids)


def _retention_manifest(job, *, current_generation):
    """v5(초안 → 게시 두 단계) 요약의 계획 확인. 원문을 다시 해시하지 않는다.

    v5 게시 단계는 원문으로 source_hash를 다시 계산해 맞을 때만 게시한다. 그래서 여기서는
    게시된 계획이 실패한 메시지 id를 모두 담는지만 본다(숫자 경계만으로 판단하지 않음).
    """
    payload = _dict(job.get("payload"))
    generation = payload.get("memory_generation")
    ids = payload.get("source_message_ids")
    epoch = payload.get("privacy_epoch")
    if (
        payload.get("schema_version") != checkpoint.SCHEMA_VERSION
        or payload.get("summarizer_version") != checkpoint.RETENTION_SUMMARIZER_VERSION
        or type(epoch) is not int
        or epoch < 0
        or type(generation) is not int
        or generation < 0
        or generation != current_generation
        or payload.get("retention_preparation_id") is not None
        or payload.get("mode") not in (None, "publish_retention")
        or not isinstance(ids, list)
        or not ids
        or len(ids) > MAX_SOURCE_ROWS
        or any(type(mid) is not int or mid <= 0 for mid in ids)
        or len(set(ids)) != len(ids)
        or ids != sorted(ids)
        or type(payload.get("through_message_id")) is not int
        or payload["through_message_id"] != ids[-1]
        or not isinstance(payload.get("source_hash"), str)
        or re.fullmatch(r"[0-9a-f]{64}", payload["source_hash"]) is None
        or job.get("payload_redacted_at") is not None
        or _wire_hash(payload) != job.get("payload_hash")
    ):
        return None
    return payload, frozenset(ids)


def _failed_exhausted(failed):
    return (
        failed.get("state") == "dead"
        and failed.get("queue") == "content"
        and grouped_failure(failed.get("job_type"), failed.get("last_error_code"))
        and type(failed.get("attempt")) is int
        and type(failed.get("max_attempts")) is int
        and failed["attempt"] >= failed["max_attempts"]
    )


def _published_ids(validation):
    ids = validation.get("source_message_ids")
    if (not isinstance(ids, list) or not ids or len(ids) > MAX_SOURCE_ROWS
            or any(type(mid) is not int or mid <= 0 for mid in ids)
            or len(set(ids)) != len(ids) or ids != sorted(ids)):
        return None
    return ids


def verified_publication(failed, publication, *, generation):
    """v5: 게시된 요약 행 자체를 증거로 쓴다. 입출력·모델 호출 없음.

    게시 단계는 원문으로 계획 해시를 다시 계산하고 완성 증명을 확인한 뒤에만 게시하며, 그 계획의
    원문 범위·privacy epoch·완료 표시를 `validation_json`에 남긴다. 성공 작업의 payload는 24시간 뒤
    지워지므로 그것에 기대면 늦게 관측된 복구를 영영 증명하지 못한다. 실패한 계획과 해시가 같을 필요는
    없다. 대화가 이어지면 같은 이전 요약에서 더 큰 계획이 새로 생기고, 그 계획이 게시되면 실패한 메시지
    전체가 요약된 것이다(옛 방식과 같은 포함 기준). "바뀐 것 없음"으로 넘긴 쪽은 게시 기록의
    `empty_delta_pages`로 구분된다. 지연 사건은 해소된 것으로 본다.
    """
    try:
        old = _retention_manifest(failed, current_generation=generation)
        if (
            old is None
            or not _failed_exhausted(failed)
            or _identity(failed["user_id"]) != _identity(publication["user_id"])
            or publication["version"] != checkpoint.RETENTION_SUMMARIZER_VERSION
            or publication["memory_generation"] != generation
            or publication["publish_state"] != "published"
            or publication.get("preparation_id") is not None
            or publication["created_at"] < failed["finished_at"]
            or not isinstance(publication.get("source_hash"), str)
            or re.fullmatch(r"[0-9a-f]{64}", publication["source_hash"]) is None
        ):
            return False
        old_payload, wanted = old
        validation = _dict(publication.get("validation_json"))
        ids = _published_ids(validation)
        return (
            ids is not None
            and validation.get("processing_complete") is True
            # 같은 개인정보 상태에서 게시된 것만 인정한다.
            and type(validation.get("privacy_epoch")) is int
            and validation["privacy_epoch"] == old_payload["privacy_epoch"]
            and publication["through_message_id"] == ids[-1]
            and _published_body_ok(publication, retention=True)
            and wanted <= frozenset(ids)
        )
    except (ValueError, TypeError, KeyError, AttributeError, checkpoint.CheckpointError):
        return False


def _published_body_ok(publication, *, retention):
    """옛 방식은 빈 요약을 증거로 쓰지 않는다. v5는 활성 항목이 없으면 빈 요약이 정상 게시다."""
    if not retention:
        return bool(publication.get("summary", "").strip())
    from app.services.memory import context_retention
    state = _dict(publication.get("state_json"))
    if not state or not isinstance(publication.get("summary"), str):
        return False
    try:
        # 게시 단계는 상태를 그대로 렌더한 값을 요약으로 저장한다. 다르면 증거로 쓰지 않는다.
        return context_retention.render_state(context_retention.validate_state(state)) == publication["summary"]
    except context_retention.RetentionError:
        return False


def verified_replacement(failed, successful, publication, *, generation, parents, source_rows):
    """No I/O and no model: same owner/generation/version, exact hashes, superset."""
    if _dict(failed.get("payload")).get("summarizer_version") == checkpoint.RETENTION_SUMMARIZER_VERSION:
        # v5는 성공 작업이 아니라 게시 행으로 확인한다(snapshot도 같은 함수를 쓴다).
        return verified_publication(failed, publication, generation=generation)
    try:
        if (
            failed.get("state") != "dead"
            or failed.get("queue") != "content"
            or successful.get("state") != "succeeded"
            or not grouped_failure(failed.get("job_type"), failed.get("last_error_code"))
            or successful.get("job_type") != checkpoint.JOB_CONVERSATION_CHECKPOINT
            or type(failed.get("attempt")) is not int
            or type(failed.get("max_attempts")) is not int
            or failed["attempt"] < failed["max_attempts"]
            or _identity(failed["user_id"]) != _identity(successful["user_id"])
            or _identity(failed["user_id"]) != _identity(publication["user_id"])
            or publication["memory_generation"] != generation
            or publication["publish_state"] != "published"
            or publication.get("preparation_id") is not None
            or publication["created_at"] < failed["finished_at"]
        ):
            return False
        if not _published_body_ok(publication, retention=False):
            return False
        failed_manifest = _manifest(
            failed, current_generation=generation, parents=parents, source_rows=source_rows
        )
        successful_manifest = _manifest(
            successful, current_generation=generation, parents=parents, source_rows=source_rows
        )
        if failed_manifest is None or successful_manifest is None:
            return False
        old, wanted = failed_manifest
        new, covered = successful_manifest
        return (
            old["summarizer_version"] == new["summarizer_version"] == publication["version"]
            and publication["source_hash"] == new["source_hash"]
            and publication["through_message_id"] == new["through_message_id"]
            and wanted <= covered
        )
    except (ValueError, TypeError, KeyError, AttributeError, checkpoint.CheckpointError):
        return False


def receipt_for(failed, successful, publication, now):
    """Only immutable job/checkpoint identifiers and hashes; no owner/source/body.

    v5(successful=None)는 성공 작업 대신 게시 검증 기록(`validation_json`)의 해시를 남긴다.
    """
    success_hash = (successful["payload_hash"] if successful is not None
                    else _wire_hash(_dict(publication.get("validation_json"))))
    return {
        "schema": "summary-recovery-v1",
        "failed_payload_hash": failed["payload_hash"],
        "success_payload_hash": success_hash,
        "checkpoint_id": str(publication["id"]),
        "source_hash": publication["source_hash"],
        "verified_at": now.isoformat(),
    }


def receipt_matches(job, receipt):
    try:
        return (
            isinstance(receipt, dict)
            and set(receipt)
            == {
                "schema",
                "failed_payload_hash",
                "success_payload_hash",
                "checkpoint_id",
                "source_hash",
                "verified_at",
            }
            and receipt.get("schema") == "summary-recovery-v1"
            and all(
                isinstance(receipt.get(key), str) and re.fullmatch(r"[0-9a-f]{64}", receipt[key])
                for key in ("failed_payload_hash", "success_payload_hash", "source_hash")
            )
            and str(_identity(receipt["checkpoint_id"])) == receipt["checkpoint_id"]
            and datetime.fromisoformat(receipt["verified_at"]).tzinfo is not None
            and receipt["failed_payload_hash"] == job.get("payload_hash")
        )
    except (ValueError, TypeError, KeyError):
        return False


@dataclass(frozen=True)
class Snapshot:
    failures: tuple[dict, ...]
    recovered: frozenset[str]
    new_receipts: dict
    complete: bool
    now: datetime

    @property
    def pending(self):
        return tuple(
            job
            for job in self.failures
            if str(job["id"]) not in self.recovered
            and (
                not isinstance(job.get("finished_at"), datetime)
                or self.now - job["finished_at"] >= GRACE
            )
        )

    @property
    def waiting(self):
        return len(self.failures) - len(self.recovered) - len(self.pending)


# 공개본: 실제 SQL은 생략했다.
_FAILURES = text("[공개본에서는 SQL 본문을 생략함: 되살려 풀린 것을 빼고(WITH RECURSIVE) 죽은 요약 작업 조회]")


# 공개본: 실제 SQL은 생략했다.
_CANDIDATES = text("[공개본에서는 SQL 본문을 생략함: 이미 게시된 요약과 같은 죽은 작업 조회]")

# v5: 실패한 메시지 id를 모두 담은 게시 행. 성공 작업 payload(24시간 뒤 지워짐)와 무관하게 남는다.
# 공개본: 실제 SQL은 생략했다.
_V5_PUBLICATIONS = text("[공개본에서는 SQL 본문을 생략함: 게시된 구조화 요약 조회]")


async def _retention_publication(session, failed):
    """(검증된 게시 행 또는 None, 후보가 상한에서 잘렸는지)."""
    wanted = _dict(failed["payload"]).get("source_message_ids")
    if not isinstance(wanted, list) or not wanted or any(type(mid) is not int for mid in wanted):
        return None, False
    rows = (await session.execute(_V5_PUBLICATIONS, {
        "uid": failed["user_id"], "version": checkpoint.RETENTION_SUMMARIZER_VERSION,
        "generation": failed["current_generation"], "finished": failed["finished_at"],
        "wanted": json.dumps(sorted(wanted)), "limit": MAX_CANDIDATES + 1,
    })).mappings().all()
    for row in rows[:MAX_CANDIDATES]:
        publication = dict(row)
        if verified_publication(failed, publication, generation=failed["current_generation"]):
            return publication, False
    return None, len(rows) > MAX_CANDIDATES


async def snapshot(session, *, now=None):
    from app.config import settings
    from app.services.users import privacy

    now = now or datetime.now(timezone.utc)
    failures = [
        dict(row)
        for row in (
            await session.execute(_FAILURES, {"errors": sorted(ERRORS), "limit": MAX_FAILURES + 1,
                                              "receipt_key": RECEIPT_KEY})
        )
        .mappings()
        .all()
    ]
    complete = len(failures) <= MAX_FAILURES
    failures = failures[:MAX_FAILURES]
    # 공개본: 실제 SQL은 생략했다.
    receipts = _dict(
        await session.scalar(
            text("[공개본에서는 SQL 본문을 생략함: 복구 영수증 조회]"), {"key": RECEIPT_KEY}
        )
    )
    if len(receipts) > MAX_RECEIPTS:
        complete = False
    recovered, added = set(), {}
    for failed in failures:
        identity = str(failed["id"])
        if receipt_matches(failed, receipts.get(identity)):
            recovered.add(identity)
            continue
        if failed["user_id"] is None or failed["current_generation"] is None:
            continue
        barrier = await privacy.load_barrier(session, failed["user_id"])
        if not privacy.authorize_job(
            barrier,
            job_type=checkpoint.JOB_CONVERSATION_CHECKPOINT,
            payload_epoch=_dict(failed["payload"]).get("privacy_epoch"),
            mode=settings.privacy_barrier_mode,
        ).allowed:
            continue
        if _dict(failed["payload"]).get("summarizer_version") == checkpoint.RETENTION_SUMMARIZER_VERSION:
            # v5는 게시 행으로 확인한다. 대화 원문을 읽지 않는다.
            publication, truncated = await _retention_publication(session, failed)
            if publication is None:
                complete = complete and not truncated
            elif identity in receipts or len(receipts) + len(added) < MAX_RECEIPTS:
                recovered.add(identity)
                added[identity] = receipt_for(failed, None, publication, now)
            else:
                complete = False
            continue
        candidates = (
            (
                await session.execute(
                    _CANDIDATES,
                    {
                        "uid": failed["user_id"],
                        "generation": failed["current_generation"],
                        "finished": failed["finished_at"],
                        "limit": MAX_CANDIDATES + 1,
                    },
                )
            )
            .mappings()
            .all()
        )
        if not candidates:
            continue
        # 상한을 넘으면 뒤쪽의 유효한 게시를 못 볼 수 있다. 앞 후보로 확인되지 않으면 '확인 필요'로 남긴다.
        truncated = len(candidates) > MAX_CANDIDATES
        candidates = candidates[:MAX_CANDIDATES]
        payloads = [_dict(failed["payload"]), *(_dict(row["payload"]) for row in candidates)]
        if any(not isinstance(payload.get("source_message_ids"), list) for payload in payloads):
            continue
        ids = {
            mid
            for payload in payloads
            for mid in payload.get("source_message_ids", [])
            if type(mid) is int
        }
        if len(ids) > MAX_SOURCE_ROWS:
            complete = False
            continue
        # 공개본: 실제 SQL은 생략했다.
        source_rows = {
            row["id"]: message_content.project_message(row, user_id=failed["user_id"])
            for row in (
                await session.execute(
                    text(
                        "[공개본에서는 SQL 본문을 생략함: 근거 메시지 조회]"
                    ),
                    {"uid": failed["user_id"], "ids": sorted(ids)},
                )
            )
            .mappings()
            .all()
        }
        parent_ids = {
            payload.get("previous_checkpoint_id")
            for payload in payloads
            if payload.get("previous_checkpoint_id")
        }
        cp_ids = set(parent_ids) | {str(row["checkpoint_id"]) for row in candidates}
        try:
            cp_ids = [uuid.UUID(str(value)) for value in cp_ids]
        except ValueError:
            continue
        # 공개본: 실제 SQL은 생략했다.
        checkpoints = {
            str(row["id"]): dict(row)
            for row in (
                await session.execute(
                    text(
                        "[공개본에서는 SQL 본문을 생략함: 요약 행 조회]"
                    ),
                    {"uid": failed["user_id"], "ids": cp_ids},
                )
            )
            .mappings()
            .all()
        }
        for raw in candidates:
            successful = dict(raw)
            publication = checkpoints.get(str(raw["checkpoint_id"]))
            if publication and verified_replacement(
                failed,
                successful,
                publication,
                generation=failed["current_generation"],
                parents=checkpoints,
                source_rows=source_rows,
            ):
                if identity in receipts or len(receipts) + len(added) < MAX_RECEIPTS:
                    recovered.add(identity)
                    added[identity] = receipt_for(failed, successful, publication, now)
                else:
                    complete = False
                break
        else:
            if truncated:
                complete = False
    return Snapshot(tuple(failures), frozenset(recovered), added, complete, now)


async def persist_receipts(session, values):
    """Merge verified metadata only. Caller commits; no terminal job is touched."""
    if not values:
        return
    if len(values) > MAX_RECEIPTS:
        raise ValueError("summary_recovery_receipt_capacity")
    for identity, receipt in values.items():
        if str(uuid.UUID(identity)) != identity or not receipt_matches(
            {"payload_hash": receipt.get("failed_payload_hash")}, receipt
        ):
            raise ValueError("summary_recovery_receipt_invalid")
    # 공개본: 실제 SQL은 생략했다.
    result = await session.execute(
        text("[공개본에서는 SQL 본문을 생략함: 복구 영수증을 상한 안에서만 합치기(ON CONFLICT DO UPDATE)]"),
        {"key": RECEIPT_KEY, "value": json.dumps(values), "cap": MAX_RECEIPTS},
    )
    if result.first() is None:
        raise ValueError("summary_recovery_receipt_capacity")


async def resolved_receipt_ids(session):
    """Health checks read tiny historical receipts; no dialogue/body proof scan."""
    # 공개본: 실제 SQL은 생략했다.
    values = _dict(
        await session.scalar(
            text("[공개본에서는 SQL 본문을 생략함: 복구 영수증 조회]"), {"key": RECEIPT_KEY}
        )
    )
    if len(values) > MAX_RECEIPTS:
        return frozenset()
    identities = []
    for value in values:
        try:
            identities.append(uuid.UUID(value))
        except (TypeError, ValueError):
            continue
    if not identities:
        return frozenset()
    # 공개본: 실제 SQL은 생략했다.
    rows = (
        (
            await session.execute(
                text("[공개본에서는 SQL 본문을 생략함: 대상 죽은 요약 작업 확인]"),
                {"ids": identities, "errors": sorted(ERRORS)},
            )
        )
        .mappings()
        .all()
    )
    return frozenset(
        str(row["id"]) for row in rows if receipt_matches(row, values.get(str(row["id"])))
    )
