"""mem0 ingest 잡 handler — 파이프라인을 실 provider·DB에 잇는다.

**이 handler가 지키는 순서**
 1. bootstrap이 `ready`가 아니면 처리하지 않는다 — historical backfill 전에 live turn을
    먼저 색인하면 cursor 연속성이 깨진다
 2. 외부 호출 구간에는 DB session도 advisory lock도 잡지 않는다
 3. 단계별 예산 안에서만 provider를 부른다. 남은 시간이 부족하면 시작하지 않고 retry
 4. 계획 저장 → embedding → upsert → registry pending 순서(파이프라인이 강제)

`mode=legacy` 사용자에겐 애초에 이 잡이 enqueue되지 않는다.
"""
from __future__ import annotations

from app.services.conversation import message_content

import logging
import uuid

from sqlalchemy import text

from app.config import settings
from app.core.db import get_sessionmaker
from app.services.queue import jobs
from app.services.providers import llm
from app.services.memory import mem0_adapter, mem0_classifier, mem0_consolidation, mem0_registry_repo, memory_embeddings, mem0_extractor, mem0_ingest, mem0_pipeline, memory_pipeline
from app.services.quota import usage_ledger
from app.services.common import config_store
from app.services.queue.jobs import ClaimedJob
from app.services.memory.mem0_budget import (
    BudgetExceeded,
    memory_consolidation_budget,
    memory_ingest_budget,
)
from worker import consumer
from worker.consumer import JobCancelled, JobFatal, JobResult, JobRetry

_log = logging.getLogger("moly-worker")

JOB_MEM0_INGEST = "mem0_ingest"

# v2 컬렉션 이름·버전. migration 롤이 만든 것만 쓴다(런타임 DDL 금지).
COLLECTION_VERSION = "v2"

# 추출 범위는 **턴 하나가 아니라 대화 덩어리**다(커서 다음부터 이번 대상 턴까지).
#
# 한 턴만 보면 한 사건이 여러 턴에 걸칠 때 조각난다. 예를 들어 유저가 캐피의 모습을 보고
# "귀여워"라고 한 턴만 보면 `유저가 상대를 귀엽다고 한다`만 남고 무엇을 귀여워했는지가
# 사라진다. 앞 턴을 안 보기 때문이다.
#
# 측정해 보면 유저 발화 대부분이 직전 발화로부터 3분 안에 이어진다. 대화는 턴이 아니라
# 덩어리로 온다. 같은 주제가 여러 턴에 걸치니 비슷한 후보가 반복 생성돼 중복 판정이 늘어난다.
#
# 근거(evidence)는 `message_id`로 묶이므로(mem0_extractor의 `by_id` 대조) 범위를 넓혀도
# 어느 발화가 근거인지는 그대로 정확하다.
# 공개본: 실제 SQL은 생략했다.
_SOURCE_MESSAGES = text("[공개본에서는 SQL 본문을 생략함: 수집 범위의 대화 메시지 조회]")

# 배치: 계획 전량을 unnest 배열 1문으로 넣는다(후보 N개 = 왕복 N회 → 1회).
# `INSERT…RETURNING`을 CTE로 이어 자식을 넣지 않는다 — RETURNING은 ON CONFLICT DO
# NOTHING에 걸린 기존 행을 돌려주지 않아, resume(이어받은 계획)에서 근거 연결이 소실된다.
# 자식은 아래 배치문이 부모 테이블 조인으로 연결한다.
# 공개본: 실제 SQL은 생략했다.
_STAGE_CANDIDATES_BATCH = text("[공개본에서는 SQL 본문을 생략함: 기억 후보 묶음 저장(INSERT … SELECT, ON CONFLICT)]")

# 후보의 근거. **이게 없으면 정정을 기존 기억에 연결할 수 없다** — 사용자가 "산책 안 했어"라고
# 해도 어느 기억을 닫아야 하는지 특정할 방법이 없다.
# 부모 연결은 사용자·기억 id 조인 — RETURNING 미사용.
# 공개본: 실제 SQL은 생략했다.
_CANDIDATE_SOURCES_BATCH = text("[공개본에서는 SQL 본문을 생략함: 기억 후보 근거 묶음 저장]")

# registry 확정 시 같은 근거를 시간 좌표와 함께 옮긴다. timeline 원문 hydration과
# tombstone 검증이 이 표를 읽는다.
# 공개본: 실제 SQL은 생략했다.
_MEMORY_SOURCES_BATCH = text("[공개본에서는 SQL 본문을 생략함: 기억 근거 묶음 저장]")

# 공개본: 실제 SQL은 생략했다.
_COMMIT_CANDIDATES_BATCH = text("[공개본에서는 SQL 본문을 생략함: 계획된 후보를 확정으로 표시]")

# 재시도가 앞 시도의 계획을 이어받는다. **extractor를 다시 부르면 안 된다** — LLM이라
# 결과가 달라지고, 그러면 앞 시도가 남긴 candidate/registry 행을 아무도 닫지 않는다.
#
# **세대(`repair_generation`)를 반드시 함께 본다.** 이 조건이 없으면 지난 세대가 같은 턴에
# 남긴 후보를 "앞 시도의 계획"으로 착각해 **추출을 통째로 건너뛴다.** 옛 후보를 그대로 다시
# 올리고 registry는 `ON CONFLICT DO NOTHING`에 걸려, 잡은 성공으로 찍히는데 새 기억은
# 한 건도 안 생긴다.
#
# **근거도 함께 되살린다.** 본문 세 값만 읽으면 이어받은 계획으로 만든 기억에
#    근거 행이 한 건도 안 생긴다. 그러면 회상이 시점을 registry 생성일로
#    떨어뜨려 **반년 전 얘기가 "(오늘)"로 나간다**. 근거는 이미
#    `mem0_ingest_candidate_sources`에 저장돼 있으므로 여기서 같이 읽어 오면 된다.
# 공개본: 실제 SQL은 생략했다.
_RESUME_PLAN = text("[공개본에서는 SQL 본문을 생략함: 중단된 수집 계획을 근거와 함께 다시 읽기(json_agg)]")

# 이 turn에 아직 판정 안 된 기억이 남았는가. 커서를 통과시키기 전에 반드시 본다.
# 공개본: 실제 SQL은 생략했다.
_PENDING_FOR_TURN = text("[공개본에서는 SQL 본문을 생략함: 그 턴의 판정 대기 기억 수]")

# 공개본: 실제 SQL은 생략했다.
_REGISTER_PENDING_BATCH = text("[공개본에서는 SQL 본문을 생략함: 판정 대기 기억 묶음 등록(ON CONFLICT DO NOTHING)]")


# 덩어리 경계 — 커서 다음부터 **아래 셋 중 먼저 걸리는 곳**까지가 한 덩어리다.
#
#   1. 활동일이 바뀌면 끊는다. 하루 경계 뒷정리(관계 투영·약속 추출·재판정)의 유일한 진입
#      경로가 "앞 턴과 날짜가 다른가"라서, 덩어리가 자정을 넘으면 그 감지가 통째로 막힌다.
#      어제와 오늘은 실제로 다른 자리이기도 하다.
#   2. 앞 턴과의 간격이 idle을 넘으면 끊는다. 측정해 보면 유저 발화 대부분이 3분 안에
#      이어진다 — 그보다 벌어졌으면 다른 자리의 대화로 본다.
#   3. max_turns에서 끊는다. 프롬프트가 모델 상한을 넘지 않게 하는 안전장치다.
#
# 시간은 "의미가 끊기는 지점"이 아니라 **기다릴 수 있는 한계**다. 하루치를 통째로 넣는 게
# 맥락은 가장 온전하지만 그러면 기억이 하루 늦는다. 그래서 조용해지면
# 그 자리는 끝난 것으로 보고 처리한다.
# 공개본: 실제 SQL은 생략했다.
_CHUNK_BOUNDS = text("[공개본에서는 SQL 본문을 생략함: 수집 범위를 시간 간격 기준 덩어리로 나누기]")


async def resolve_chunk(
    session, *, user_id, from_seq: int, upper: int, idle_s: float, max_turns: int
) -> tuple[int, int] | None:
    """이 잡이 먹을 구간 `(from, to]`와 그 구간의 첫 턴. 처리할 게 없으면 None.

    반환 = `(first_turn, last_turn)`. `first_turn`은 하루 경계 판정에 쓴다 — 마지막 턴을 주면
    덩어리 안이 전부 같은 날이라 경계가 안 보인다.
    """
    row = (await session.execute(_CHUNK_BOUNDS, {
        "user_id": user_id, "from_seq": from_seq, "upper": upper,
        "idle_s": float(idle_s), "max_turns": int(max_turns),
    })).first()
    if row is None or row[0] is None or row[1] is None:
        return None
    return int(row[0]), int(row[1])


async def handle_mem0_ingest(job: ClaimedJob) -> JobResult:
    payload = job.payload or {}
    try:
        turn_seq = int(payload["turn_seq"])
    except (KeyError, TypeError, ValueError) as e:
        raise JobFatal("invalid_payload") from e
    if job.user_id is None:
        raise JobFatal("missing_user")
    uid = job.user_id

    # ── 짧은 read: 상태·원문 확인 후 세션을 닫는다 ──
    async with get_sessionmaker()() as session:
        raw_config = await config_store.get_config_values(session,
            ["context_retention_v2_enabled"])
        from app.services.memory import context_retention
        retention_enabled = (raw_config.get("context_retention_v2_enabled",
            settings.context_retention_v2_enabled) is True
            and await context_retention.adopted_user(session, user_id=uid, config=raw_config))
        state = await memory_pipeline.load(session, uid)
        if not state.records_v2:
            raise JobCancelled("not_v2_user")
        if not state.accepts_live_ingest:
            # historical backfill 전 — 이 turn은 아직 차례가 아니다.
            raise JobRetry("bootstrap_not_ready")

        generation = int(state.repair_generation)
        from_seq = int(state.ingest_through_turn_seq)
        # 구간은 **첫 시도에서 확정해 payload에 적어둔다.** 매 시도마다 다시 계산하면 그 사이
        # 사용자가 새 턴을 보냈을 때 끝이 밀려, 앞 시도가 남긴 계획을 `_RESUME_PLAN`이 못 찾는다.
        # 그러면 추출을 다시 부르고(결과가 달라진다) 벡터가 중복되고 판정 안 된 기억이 고아로
        # 남는다.
        frozen = payload.get("chunk")
        if isinstance(frozen, dict) and "first" in frozen and "last" in frozen:
            first_turn, to_seq = int(frozen["first"]), int(frozen["last"])
        else:
            chunk = await resolve_chunk(
                session, user_id=uid, from_seq=from_seq,
                # 상한은 **source 커서까지**다. payload 턴이 그보다 크다고 거기까지 먹으면
                # 커서 전진이 `turn_seq <= source` 조건에 걸려 조용히 0행이 되고,
                # 기억은 만들어졌는데 커서가 그대로라 그 사용자가 멈춘다.
                upper=int(state.source_through_turn_seq),
                idle_s=settings.memory_chunk_idle_s,
                max_turns=settings.memory_chunk_max_turns,
            )
            if chunk is None:
                # 커서 뒤에 처리할 턴이 없다 — 커서만 맞추고 끝낸다(잡이 되돌아오지 않게).
                raise JobCancelled("no_source_messages")
            first_turn, to_seq = chunk
            await jobs.freeze_job_payload(
                session, job_id=job.id, patch={"chunk": {"first": first_turn, "last": to_seq}}
            )
        # 아래 단계(staging·registry·커서·판정 잡)는 전부 이 구간의 끝을 기준으로 돈다.
        turn_seq = to_seq

        rows = (await session.execute(
            _SOURCE_MESSAGES, {"user_id": uid, "from_seq": from_seq, "to_seq": to_seq}
        )).all()
        # 공개본: 실제 SQL은 생략했다.
        profile = (await session.execute(
            text("[공개본에서는 SQL 본문을 생략함: 사용자 닉네임·언어 조회]"), {"u": uid}
        )).first()
        resumed = [
            mem0_pipeline.PlannedCandidate(
                provider_memory_id=r[0], candidate_hash=r[1], text=r[2], category=r[3],
                context_priority=r[5] if len(r) > 5 else "related",
                restored_evidence=tuple(
                    mem0_ingest.EvidenceSpan(
                        message_id=int(e["message_id"]), sender=e["sender"],
                        start_utf8=int(e["start"]), end_utf8=int(e["end"]),
                        content_hash=e["hash"],
                    )
                    for e in (r[4] or [])
                ),
            )
            for r in (await session.execute(_RESUME_PLAN, {
                "user_id": uid, "turn_seq": turn_seq,
                "schema_version": mem0_ingest.SCHEMA_VERSION,
                "generation": generation,
            })).all()
        ]

    if not rows:
        raise JobCancelled("no_source_messages")
    # **살균본으로 만든다.** 모델이 보는 글과 근거를 대조하는 글이 같아야 한다 — 다르면
    # 전각 문자(`ＡＢＣ`·`ｱｲｳ`)나 괄호가 있는 발화에서 그 뒤 좌표가 통째로 어긋난다.
    messages = [
        mem0_extractor.SourceMessage.sanitized(id=r[0], sender=r[1], content=message_content.read_message_content(user_id=uid,
            legacy_text=r[2], ciphertext=r[3] if len(r)>3 else None,
            chars=r[4] if len(r)>4 else None)) for r in rows
    ]
    nickname = profile[0] if profile else None
    language = profile[1] if profile else None
    extractor_version = (mem0_extractor.RETENTION_EXTRACTOR_VERSION if retention_enabled
                         else mem0_extractor.EXTRACTOR_VERSION)

    budget = memory_ingest_budget(total_s=settings.job_memory_timeout_s)
    ledger = usage_ledger.LedgerContext(
        lane=usage_ledger.LANE_BACKGROUND, purpose="memory_extract",
        user_id=uid, turn_seq=turn_seq, job_id=job.id, attempt=job.attempt,
    )

    # ── 외부 호출: DB 커넥션 0 ──
    async def _extract(timeout: float):
        result = await llm.generate(
            (mem0_extractor.build_system(language, retention_enabled=True) if retention_enabled
             else mem0_extractor.build_system(language)),
            [{"role": "user", "content": mem0_extractor.render_conversation(messages)}],
            model=mem0_extractor.EXTRACTOR_MODEL,
            max_tokens=mem0_extractor.MAX_OUTPUT_TOKENS,
            timeout=timeout,
            ledger=ledger,
        )
        try:
            candidates, dropped = mem0_extractor.parse(
                result.text, messages=messages, finish_reason=result.finish_reason
            )
        except mem0_extractor.OutputTruncated as e:
            # 잘림은 **재시도해도 같다.** 같은 입력을 8번 다시 넣어봐야 8번 다 잘리고 잡이 죽는다.
            # 그러면 그 사람의 기억이 통째로 멈춘다. 그래서 덩어리를 반으로 줄여 다시 시도한다.
            if to_seq > first_turn:
                half = first_turn + (to_seq - first_turn) // 2
                async with get_sessionmaker()() as s:
                    await jobs.freeze_job_payload(
                        s, job_id=job.id, patch={"chunk": {"first": first_turn, "last": half}}
                    )
                _log.warning(
                    "추출 출력이 잘렸다 — 덩어리를 %s~%s에서 %s~%s로 줄인다 (job=%s)",
                    first_turn, to_seq, first_turn, half, job.id,
                )
                raise JobRetry("output_truncated_split") from e
            # 한 턴짜리가 잘리면 더 쪼갤 수 없다. 그 턴은 기억 없이 넘긴다 —
            # 사슬을 멈춰 그 사람의 이후 기억을 전부 잃는 것보다 낫다.
            _log.warning("한 턴이 출력 상한을 넘었다 — 기억 없이 넘긴다 (job=%s 턴 %s)",
                         job.id, to_seq)
            if retention_enabled:
                raise JobRetry("output_truncated_unprocessed") from e
            return []
        except mem0_extractor.ExtractionSchemaError as e:
            # 계약 위반 — 다음 샘플은 통과할 수 있으니 재시도.
            raise JobRetry("candidate_schema") from e
        if dropped:
            # **사유별로** 남긴다. 개수만 남기면 무엇이 왜 빠졌는지 알 수 없어 정책을 고칠 수 없다.
            reasons: dict[str, int] = {}
            for _body, why in dropped:
                reasons[why] = reasons.get(why, 0) + 1
            _log.info("근거 미검증 후보 폐기 %d건 %s — job=%s", len(dropped), reasons, job.id)
        return candidates

    async def _embed(texts: list[str], timeout: float) -> list[list[float]]:
        # 통과 후보 전체를 한 번에. 후보마다 부르면 비용·지연이 배로 든다.
        return await memory_embeddings.embed_texts(texts)

    async def _upsert(rows_, timeout: float):
        records = [
            mem0_adapter.VectorRecord(id=str(rid), embedding=vec, payload=payload_)
            for rid, vec, payload_ in rows_
        ]
        return await _adapter().insert_many(records, user_id=str(uid), timeout=timeout)

    def _evidence_arrays(planned: list[mem0_pipeline.PlannedCandidate]) -> dict:
        """후보 전체의 근거를 평탄화한 병렬 배열(unnest 입력)."""
        pmids, mids, senders, hashes, starts, ends = [], [], [], [], [], []
        for p in planned:
            for ev in p.evidence:
                pmids.append(p.provider_memory_id)
                mids.append(ev.message_id)
                senders.append(ev.sender)
                hashes.append(ev.content_hash)
                starts.append(ev.start_utf8)
                ends.append(ev.end_utf8)
        return {
            "e_provider_memory_ids": pmids, "e_message_ids": mids, "e_senders": senders,
            "e_content_hashes": hashes, "e_starts": starts, "e_ends": ends,
        }

    async def _stage(planned: list[mem0_pipeline.PlannedCandidate]) -> None:
        if not planned:
            return
        async with get_sessionmaker()() as session:
            await session.execute(_STAGE_CANDIDATES_BATCH, {...})
            ev_arrays = _evidence_arrays(planned)
            if ev_arrays["e_message_ids"]:
                await session.execute(
                    _CANDIDATE_SOURCES_BATCH, {"user_id": uid, **ev_arrays}
                )
            await session.commit()

    async def _register(planned: list[mem0_pipeline.PlannedCandidate]) -> None:
        if not planned:
            return
        async with get_sessionmaker()() as session:
            await session.execute(_REGISTER_PENDING_BATCH, {...})
            # registry가 생긴 뒤에야 계획을 닫는다 — 한 트랜잭션이라 원자성은 동일하고,
            # 문장 순서도 registry → sources → commit 을 유지한다.
            ev_arrays = _evidence_arrays(planned)
            if ev_arrays["e_message_ids"]:
                await session.execute(
                    _MEMORY_SOURCES_BATCH, {
                        "user_id": uid, "turn_seq": turn_seq,
                        "extractor_version": extractor_version,
                        **ev_arrays,
                    }
                )
            await session.execute(_COMMIT_CANDIDATES_BATCH, {
                "user_id": uid,
                "provider_memory_ids": [p.provider_memory_id for p in planned],
            })
            await session.commit()

    try:
        outcome = await mem0_pipeline.run_ingest(
            user_id=uid, turn_seq=turn_seq, collection_version=COLLECTION_VERSION,
            budget=budget, extract=_extract, embed=_embed, upsert=_upsert,
            stage_planned=_stage, register_pending=_register,
            nickname=nickname, existing_plan=resumed or None,
            source_texts={m.id: m.content for m in messages},
            # 후보 상한을 덩어리 크기에 맞춘다 — 20턴에서 5개만 남기면 뒷부분이 조용히 잘린다.
            turns=to_seq - from_seq,
            repair_generation=generation,
        )
    except JobRetry:
        raise
    except ValueError as e:  # 임베딩 개수 불일치 등 — 계약 위반
        raise JobFatal("pipeline_contract") from e
    except Exception as e:  # noqa: BLE001  provider 장애 — backoff 재시도
        raise JobRetry("ingest_failed") from e

    if outcome.skipped_reason:
        raise JobRetry(outcome.skipped_reason.replace(":", "_"))

    async def _advance(session) -> None:
        await memory_pipeline.advance_ingest_cursor(
            session, uid, turn_seq=turn_seq, generation=generation
        )
        # 판정 잡과 다음 turn 잡을 **같은 fenced transaction**에서 만든다. lease를 잃은
        # 소비자가 후속 잡만 흘리는 일이 없다.
        # 판정 대상 유무는 **DB 상태로** 본다. 이번 실행의 outcome만 보면, 앞 시도가 남긴
        # pending을 못 보고 커서를 통과시켜 그 기억이 영원히 판정되지 않는다.
        pending = int((await session.execute(
            _PENDING_FOR_TURN, {"user_id": uid, "turn_seq": turn_seq}
        )).scalar_one() or 0)
        if pending:
            await memory_pipeline.enqueue_consolidate(
                session, uid, turn_seq=turn_seq, privacy_epoch=state.privacy_epoch
            )
        else:
            # 기억 0건인 turn은 판정할 게 없다. consolidate 잡을 만들지 않으므로 여기서
            # 커서를 직접 통과시킨다 — 안 그러면 consolidated 커서가 그 turn에 영원히 걸려,
            # 기억 판정이 끝까지 따라왔는지 보는 조건(`consolidated == ingest`, 요약 게시·전환
            # 점검이 이걸 본다)을 절대 통과할 수 없다.
            await memory_pipeline.advance_consolidated_cursor(session, uid, turn_seq=turn_seq)
        await memory_pipeline.enqueue_next_ingest(
            session, uid, cursor=turn_seq, privacy_epoch=state.privacy_epoch,
            generation=generation,
        )
        # 하루가 닫혔으면 그날의 뒷정리 잡(재판정·관계 투영·계약 추출). 매 turn이 아니라 경계에서만.
        #
        # **덩어리의 끝이 아니라 첫 턴**을 넘긴다. 판정이 "이 턴과 바로 앞 턴의 날짜가 다른가"라서
        # 끝을 주면 덩어리 안이 전부 같은 날이라 경계가 안 보인다. 덩어리는 활동일을 넘지 않게
        # 잘리므로 경계는 항상 첫 턴 앞에 하나만 있다.
        await memory_pipeline.enqueue_day_boundary_jobs(
            session, uid, turn_seq=first_turn, privacy_epoch=state.privacy_epoch
        )

    return JobResult(
        result_code="no_memory" if outcome.no_memory else "ok",
        result_detail={
            "planned": len(outcome.planned),
            "rejected": len(outcome.rejected),
        },
        apply_domain=_advance,
    )


def _adapter():
    """process singleton adapter. 프로세스마다 하나만 만든다.

    앱의 asyncpg 엔진이 아니라 **전용 동기 엔진**을 쓴다 — vecs는 동기 SQLAlchemy라
    asyncpg 엔진을 넘기면 MissingGreenlet으로 터진다.
    """
    global _ADAPTER
    if _ADAPTER is None:
        engine = mem0_adapter.build_sync_engine(settings.supabase_db_connection_string)
        client = mem0_adapter.build_client(engine)
        _ADAPTER = mem0_adapter.Mem0VectorIndexAdapter(
            client, collection_name=f"moly_memories_{COLLECTION_VERSION}"
        )
    return _ADAPTER


_ADAPTER = None

consumer.register(JOB_MEM0_INGEST, handle_mem0_ingest)


JOB_MEM0_CONSOLIDATE = "mem0_consolidate"

# 여기는 **세대로 거르지 않는다.** provider id에 이미 세대가 들어 있어서 세대별로 갈리므로
# 거를 필요가 없고, 거르면 지난 세대가 남긴 미판정 기억의 본문을 못 찾는다. registry에는 세대
# 컬럼이 없어(`load_pending`도 세대를 안 본다) 그 행은 판정 대상에서 빠지고 영원히 `pending`으로
# 남는다 — "미판정 0" 상태에 영영 도달하지 못한다.
# 공개본: 실제 SQL은 생략했다.
_CANDIDATE_TEXTS = text("[공개본에서는 SQL 본문을 생략함: 그 턴의 기억 후보 문장 조회]")


async def handle_mem0_consolidate(job: ClaimedJob) -> JobResult:
    """한 turn의 pending 기억을 판정해 registry 활성 상태를 확정한다.

    classifier는 **한 번만** 부른다. invalid graph여도 재질의하지 않고 validator가 보수적으로
    ambiguous로 닫는다 — 재질의는 비용과 비결정성만 늘린다.
    """
    payload = job.payload or {}
    try:
        turn_seq = int(payload["turn_seq"])
    except (KeyError, TypeError, ValueError) as e:
        raise JobFatal("invalid_payload") from e
    if job.user_id is None:
        raise JobFatal("missing_user")
    uid = job.user_id

    async with get_sessionmaker()() as session:
        state = await memory_pipeline.load(session, uid)
        if not state.records_v2:
            raise JobCancelled("not_v2_user")
        pending = await mem0_registry_repo.load_pending(session, uid, turn_seq=turn_seq)
        if not pending:
            # 판정할 게 없다 — 커서만 통과시킨다(정책상 기억 0건인 turn).
            async def _skip(s):
                await memory_pipeline.advance_consolidated_cursor(s, uid, turn_seq=turn_seq)

            return JobResult(result_code="no_pending", apply_domain=_skip)
        pool = await mem0_registry_repo.load_comparison_pool(
            session, uid, turn_seq=turn_seq, limit=mem0_classifier.MAX_EXISTING_CANDIDATES
        )
        texts = dict(
            (r[0], r[1])
            for r in (await session.execute(
                _CANDIDATE_TEXTS, {"user_id": uid, "turn_seq": turn_seq}
            )).all()
        )
        # 판정 프롬프트도 유저 언어로 간다. 기억 본문은 유저 언어로 저장되는데 비교 지시만
        # 한국어면, 한국어 어미 예시가 일본어·영어 기억에는 아무 도움이 안 된다.
        # 공개본: 실제 SQL은 생략했다.
        lang_row = (await session.execute(
            text("[공개본에서는 SQL 본문을 생략함: 사용자 언어 조회]"), {"u": uid}
        )).first()
        language = lang_row[0] if lang_row else None
        expected_revision = state.revision

    # 기존 기억 본문은 provider payload에서 hydrate한다(registry는 본문 미복제).
    budget = memory_consolidation_budget(total_s=settings.job_memory_timeout_s)
    existing_pairs: list[tuple[uuid.UUID, str]] = []
    if pool:
        try:
            fetched = await _adapter().get_many(
                [str(p["provider_memory_id"]) for p in pool],
                user_id=str(uid),
                timeout=budget.timeout_for("search"),
            )
        except BudgetExceeded:
            raise JobRetry("budget_search") from None
        except Exception as e:  # noqa: BLE001
            raise JobRetry("hydrate_failed") from e
        by_provider = {r.id: (r.payload or {}).get("text", "") for r in fetched}
        existing_pairs = [
            (p["id"], by_provider.get(str(p["provider_memory_id"]), ""))
            for p in pool
            if by_provider.get(str(p["provider_memory_id"]))
        ]

    new_pairs = [
        (p["id"], texts.get(p["provider_memory_id"], "")) for p in pending
    ]
    new_pairs = [(i, t) for i, t in new_pairs if t]
    if not new_pairs:
        raise JobRetry("candidate_text_missing")

    known = {i for i, _ in new_pairs} | {i for i, _ in existing_pairs}
    ledger = usage_ledger.LedgerContext(
        lane=usage_ledger.LANE_BACKGROUND, purpose="memory_consolidate",
        user_id=uid, turn_seq=turn_seq, job_id=job.id, attempt=job.attempt,
    )
    try:
        result = await llm.generate(
            mem0_classifier.build_system(language),
            [{"role": "user", "content": mem0_classifier.render_pairs(
                new_pairs, existing_pairs, language=language)}],
            model=settings.model_utility,
            max_tokens=mem0_classifier.MAX_OUTPUT_TOKENS,
            timeout=budget.timeout_for("classify"),
            ledger=ledger,
            # 유틸리티 모델은 추론 모델이다. 안 끄면 추론 토큰이 출력 상한에서 함께 빠져
            # 답이 통째로 잘린다.
            reasoning_effort="none",
        )
        edges = mem0_classifier.parse(result.text, known_ids=known)
    except BudgetExceeded:
        raise JobRetry("budget_classify") from None
    except mem0_classifier.ClassifierSchemaError as e:
        raise JobRetry("classifier_schema") from e
    except Exception as e:  # noqa: BLE001
        raise JobRetry("classify_failed") from e

    # 판정에 실제로 들어간 것만 refs에 넣는다. 본문을 못 찾아 입력에서 빠진 기억을 여기
    # 포함시키면 edge가 없다는 이유로 `active`가 된다 — "비교를 통과했다"가 아니라
    # "비교를 안 했다"인데도 살아남는다.
    judged = {i for i, _ in new_pairs} | {i for i, _ in existing_pairs}
    refs = [
        mem0_consolidation.MemoryRef(
            registry_id=p["id"], source_turn_seq=p["source_turn_seq"],
            candidate_hash=p["content_hash"], source_occurred_at=p["occurred_at"],
            is_new=is_new,
        )
        for group, is_new in ((pending, True), (pool, False))
        for p in group
        if p["id"] in judged
    ]
    # 본문이 없어 판정에서 빠진 pending은 따로 닫는다. 안 닫으면 영원히 미판정으로 남아
    # 회상에도 안 나오고 운영 전환 관문도 막는다.
    unjudged = [p["id"] for p in pending if p["id"] not in judged]
    verdict = mem0_consolidation.consolidate(refs, edges)
    if unjudged:
        _log.warning("본문을 못 찾아 판정에서 뺀 기억 %d건 — job=%s", len(unjudged), job.id)
        verdict.transitions.extend(
            mem0_consolidation.Transition(
                registry_id=rid, semantic_status=mem0_consolidation.STATUS_EXCLUDED,
                # 벡터도 정리 대상으로 표시한다. 안 하면 회상에 안 나오는 벡터가 저장소에
                # 영원히 남아 검색 상위 칸만 잡아먹는다.
                provider_delete_state=mem0_consolidation.DELETE_PENDING,
            )
            for rid in unjudged
        )
    if verdict.rejected_reasons:
        _log.warning(
            "consolidation graph 거부 %s — job=%s (보수적 ambiguous)",
            verdict.rejected_reasons, job.id,
        )

    async def _publish(session) -> None:
        await mem0_registry_repo.apply_transitions(
            session, uid, verdict.transitions,
            expected_revision=expected_revision,
            classification_version=mem0_classifier.CLASSIFIER_VERSION,
        )
        await memory_pipeline.advance_consolidated_cursor(session, uid, turn_seq=turn_seq)
        # non-active로 닫힌 게 있으면 provider 벡터 정리를 건다. 같은 fenced transaction이라
        # lease를 잃은 소비자가 삭제 잡만 흘리지 않는다.
        if any(t.provider_delete_state == "pending" for t in verdict.transitions):
            await memory_pipeline.enqueue_provider_delete(
                session, uid, turn_seq=turn_seq, privacy_epoch=state.privacy_epoch
            )

    return JobResult(
        result_code="ok",
        result_detail={
            "transitions": len(verdict.transitions),
            "ambiguous_components": verdict.ambiguous_components,
        },
        apply_domain=_publish,
    )


consumer.register(JOB_MEM0_CONSOLIDATE, handle_mem0_consolidate)


JOB_MEM0_PROVIDER_DELETE = "mem0_provider_delete"

# non-active로 확정된 뒤에야 지운다. semantic 상태가 먼저다.
# 공개본: 실제 SQL은 생략했다.
_DELETE_TARGETS = text("[공개본에서는 SQL 본문을 생략함: 벡터 저장소에서 지울 기억 조회]")

# 공개본: 실제 SQL은 생략했다.
_MARK_DELETED_BATCH = text("[공개본에서는 SQL 본문을 생략함: 벡터 저장소 삭제 완료 표시]")


async def handle_mem0_provider_delete(job: ClaimedJob) -> JobResult:
    """non-active 기억의 provider 벡터를 지운다.

    **삭제가 늦거나 실패해도 노출되지 않는다** — search adapter가 semantic 상태로 이미 거른다.
    그래서 이 잡은 정합성이 아니라 **저장 비용**을 위한 것이며, 실패는 재시도로 충분하다.

    provider `delete`는 전체 ids 1회 호출이다(행당 1회 왕복 → 1회). 성공하면 전원
    'deleted', 실패하면 **아무도 마킹하지 않고 JobRetry** — 행은 pending으로 남아 재시도가
    다시 훑는다. 실패분을 전원 failed로 마킹하면 일시 장애 한 번에 잔존물이 생긴다.
    """
    if job.user_id is None:
        raise JobFatal("missing_user")
    uid = job.user_id
    limit = int((job.payload or {}).get("limit", 50))

    async with get_sessionmaker()() as session:
        rows = (await session.execute(
            _DELETE_TARGETS, {"user_id": uid, "limit": limit}
        )).all()
    if not rows:
        return JobResult(result_code="nothing_to_delete")

    registry_ids = [registry_id for registry_id, _pid in rows]
    provider_ids = [str(provider_id) for _rid, provider_id in rows]
    try:
        await _adapter().delete(provider_ids, timeout=6.0)
    except Exception as e:  # noqa: BLE001  일시 장애 — 마킹 없이 backoff 재시도
        _log.warning("provider 삭제 실패(재시도) — user=%s %d건: %r", uid, len(rows), e)
        raise JobRetry("provider_delete_failed") from e

    async def _apply(session) -> None:
        await session.execute(
            _MARK_DELETED_BATCH, {"ids": registry_ids, "user_id": uid}
        )

    return JobResult(
        result_code="ok",
        result_detail={"deleted": len(registry_ids)},
        apply_domain=_apply,
    )


consumer.register(JOB_MEM0_PROVIDER_DELETE, handle_mem0_provider_delete)
