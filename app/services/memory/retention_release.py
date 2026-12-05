"""Private preparation storage and exact release binding; no public promotion here."""
from __future__ import annotations


import hashlib
import json
import uuid

from sqlalchemy import text


class ReleaseError(ValueError):
    pass


def binding():
    from app.services.memory.retention_preparation_context import current_binding
    return current_binding()


async def require_binding(session, value=None, *, lock=False):
    value = binding() if value is None else value
    if value is None:
        return None
    # 공개본: 실제 SQL은 생략했다.
    statement = text("[공개본에서는 SQL 본문을 생략함: 보존 준비 상태 조회]"
                     + (" [공개본에서는 SQL 본문을 생략함: 공유 잠금(FOR SHARE)]" if lock else ""))
    state = await session.scalar(statement, {"preparation_id": value.preparation_id})
    allowed = {"building", "prepared"} if value.building else {"active"}
    if state not in allowed:
        raise ReleaseError("retention_preparation_unavailable")
    return value


async def resolve(session, *, lock=False, config=None):
    """Entry points capture this once; nested helpers only use that immutable binding."""
    value = binding()
    from app.services.memory.retention_preparation_context import binding_captured
    if value is not None:
        return await require_binding(session, value, lock=lock)
    if config is None and binding_captured():
        return None
    from app.services.common import config_store
    from app.services.memory.retention_preparation_context import Binding
    raw = config if config is not None else await config_store.get_config_values(
        session, ["context_retention_active_preparation"])
    identity = raw.get("context_retention_active_preparation")
    if identity is None:
        return None
    try:
        value = Binding(uuid.UUID(str(identity)), False)
    except (ValueError, TypeError) as exc:
        raise ReleaseError("retention_preparation_identity") from exc
    return await require_binding(session, value, lock=lock)


def params(values=None):
    result = dict(values or {})
    value = binding()
    if value is not None:
        result.update(preparation_id=value.preparation_id,
                      preparation_state="ready" if value.building else "published",
                      preparation_building=json.dumps(value.building))
    return result


def checkpoint_sql(statement):
    """Every v5 parent/coverage lookup uses the same exact release and state."""
    value = binding()
    if value is None:
        return statement
    # 공개본: 실제 SQL은 생략했다.
    return text("[공개본에서는 SQL 본문을 생략함: 같은 조회를 이 보존 준비 단위의 요약만 보이도록 조건을 바꿔 다시 만들기]")


def job_sql(statement):
    """Scope both immutable release ID and building/active execution lane."""
    value = binding()
    if value is None:
        return statement
    # 공개본: 실제 SQL은 생략했다.
    return text("[공개본에서는 SQL 본문을 생략함: 같은 작업 조회를 이 보존 준비 단위의 작업만 보이도록 조건을 바꿔 다시 만들기]")


def dedup_key(key):
    value = binding()
    if value is None:
        return key
    suffix = f":preparation:{value.preparation_id}:{int(value.building)}"
    if key.endswith(suffix):
        return key
    return key + suffix


async def contract_row(session, *, user_id, generation, lock=False):
    value = binding()
    if value is None:
        return None
    await require_binding(session, value, lock=lock)
    # 공개본: 실제 SQL은 생략했다.
    sql = text("[공개본에서는 SQL 본문을 생략함: 준비된 약속 문서 조회]" + ("[공개본에서는 SQL 본문을 생략함: 행 잠금(FOR UPDATE)]" if lock else ""))
    if not value.building:
        # 공개본: 실제 SQL은 생략했다.
        sql = text("[공개본에서는 SQL 본문을 생략함: 준비 완료·게시된 약속 문서 조회]")
    return (await session.execute(sql, params({"user_id": user_id, "generation": generation}))).first()


async def contract_cursor(session, *, user_id, generation):
    row = await contract_row(session, user_id=user_id, generation=generation)
    return int(row[1]) if row is not None else 0


async def store_contract(session, *, user_id, generation, locale, items, rendered, digest, through,
                         source_rows, after, draft_items=()):
    value = await require_binding(session, lock=True)
    if value is None:
        raise ReleaseError("retention_preparation_required")
    # 공개본: 실제 SQL은 생략했다.
    parent_sql = text("[공개본에서는 SQL 본문을 생략함: 준비 중이면 준비 단위, 아니면 준비 완료·게시된 약속 문서 조회]")
    parent = (await session.execute(parent_sql,
       params({"user_id": user_id, "generation": generation}))).first()
    proof = contract_proof(value, generation=generation, locale=locale, after=after,
        through=through, rows=source_rows, document_hash=digest, parent=parent)
    parameters = params({"user_id": user_id, "generation": generation, "locale": locale,
        "document": json.dumps(items, ensure_ascii=False), "rendered": rendered,
        "digest": digest, "through": through, "validation": json.dumps(proof, sort_keys=True)})
    # 공개본: 실제 SQL은 생략했다.
    supersede = text("[공개본에서는 SQL 본문을 생략함: 준비된 이전 약속을 대체됨으로 표시]")
    await session.execute(supersede, parameters)
    # 공개본: 실제 SQL은 생략했다.
    insert_sql = text("[공개본에서는 SQL 본문을 생략함: 준비된 약속 문서 저장(INSERT … SELECT)]")
    identity = await session.scalar(insert_sql, parameters)
    if draft_items:
        from app.services.memory import interaction_contract
        draft = json.dumps(draft_items, ensure_ascii=False, sort_keys=True)
        await session.scalar(insert_sql, {**parameters, "document": draft, "rendered": "",
            "digest": interaction_contract.document_hash(draft), "preparation_state": "draft",
            "validation": "{}"})
    return identity


def preparation_id():
    value = binding()
    return value.preparation_id if value is not None else None


async def execute(session, statement, values=None):
    return await session.execute(checkpoint_sql(job_sql(statement)), params(values))


async def scalar(session, statement, values=None):
    return await session.scalar(checkpoint_sql(job_sql(statement)), params(values))


CONTRACT_PROOF_SCHEMA = "retention-contract-segment-v1"


def contract_source_hash(rows):
    """Exact normal message identity; no raw body is persisted in the proof."""
    records, previous = [], 0
    for identity, sender, body, activity_date in rows:
        if (type(identity) is not int or identity <= previous or sender not in {"user", "moly"}
                or not isinstance(body, str)):
            raise ReleaseError("contract_proof_source_order")
        records.append([identity, sender, hashlib.sha256(body.encode("utf-8")).hexdigest(),
                        str(activity_date) if activity_date is not None else None])
        previous = identity
    wire = json.dumps(records, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(wire.encode("utf-8")).hexdigest()


def contract_proof(value, *, generation, locale, after, through, rows, document_hash, parent):
    from app.services.memory import interaction_contract
    rows = tuple(rows)
    if (type(after) is not int or type(through) is not int or not 0 <= after < through
            or any(not after < row[0] <= through for row in rows)):
        raise ReleaseError("contract_proof_source_boundary")
    if parent is None:
        if after != 0:
            raise ReleaseError("contract_proof_parent_missing")
        previous_id, previous_hash = None, None
    else:
        if (len(parent) < 5 or int(parent[1]) != after or not isinstance(parent[4], dict)
                or parent[4].get("schema") != CONTRACT_PROOF_SCHEMA
                or parent[4].get("through_message_id") != after
                or parent[4].get("document_hash") != parent[2]
                or interaction_contract.document_hash(json.dumps(parent[0], ensure_ascii=False,
                    sort_keys=True)) != parent[2]):
            raise ReleaseError("contract_proof_parent_changed")
        previous_id, previous_hash = str(parent[3]), parent[2]
    return {"schema": CONTRACT_PROOF_SCHEMA, "preparation_id": str(value.preparation_id),
        "generation": generation, "locale": locale, "after_message_id": after,
        "through_message_id": through, "source_message_ids": [row[0] for row in rows],
        "source_hash": contract_source_hash(rows), "previous_contract_id": previous_id,
        "previous_document_hash": previous_hash, "previous_through_message_id": after,
        "document_hash": document_hash}


