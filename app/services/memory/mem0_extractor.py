"""mem0 후보 추출 — 언어별 프롬프트와 **인용문 대조**.

모델은 후보와 그 근거를 낸다. 근거는 **유저 발화에서 그대로 복사한 짧은 구절**이고, 서버가 원문에서
그 구절을 찾아 좌표를 계산한다. 못 찾으면 그 후보만 버린다.

바이트 좌표를 모델에게 세게 하지 않는다. 영어는 글자 수 = 바이트 수라 우연히 맞지만
한국어·일본어는 한 글자가 3바이트라 계속 어긋나고, 좌표를 정확히 대야 한다는 부담이 후보 수도 줄인다.

거부 정책:
 · JSON이 아니거나 `candidates`가 배열이 아니면 → 전량 폐기(모델 출력을 통째로 못 믿는 경우)
 · **후보 하나의 문제는 그 후보만 버린다.** 하나만 어긋나도 전부 날리면 같은 입력으로
   재시도만 하다 잡이 죽고, 그 사람의 기억이 통째로 멈춘다.
 · 근거 구절을 원문에서 못 찾으면 그 후보만 폐기

추출 모델은 alias가 아닌 snapshot으로 고정한다 — alias가 바뀌면 같은 prompt version에
다른 모델이 조용히 섞인다.
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from dataclasses import dataclass

from app.services.common import i18n, memory
from app.services.memory.mem0_ingest import Candidate, EvidenceSpan

_log = logging.getLogger("moly-worker")

# alias가 아닌 snapshot. 변경은 shadow eval + price catalog version 변경을 거친다.
EXTRACTOR_MODEL = "gpt-4.1-mini-2025-04-14"
# v3: 언어별 프롬프트 전문 분리 · 근거를 인용문으로 · 우선순위 지시 · 부분 폐기.
# 프롬프트 규칙을 바꾸면 반드시 올린다 — 옛 규칙으로 뽑힌 기억과 구분이 안 되면
# 무엇을 재처리해야 하는지 알 수 없다.
EXTRACTOR_VERSION = "mem0-extractor-v3"
RETENTION_EXTRACTOR_VERSION = "mem0-extractor-v4"
# 출력이 여기서 잘리면 JSON이 안 닫혀 후보를 잃는다. 잘림은 `finish_reason`으로 따로 감지한다.
#
# 이 값은 **반드시 `EXTRACTOR_MODEL`로 실측해서** 정한다. 대화 모델(GPT-5 계열)로 재면
# 추론 토큰이 섞여 몇 배로 나온다 — 그 값으로 정하면 필요 없이 크게 잡는다.
#
# 실측(gpt-4.1-mini, 후보 3개쯤일 때): 20턴 734 / 최대 1,048. v3는 우선순위 지시로 후보를
# 8~15개까지 끌어올리고 근거도 인용문(좌표보다 길다)이라 출력이 늘어난다. 후보 24개 × 약 120토큰 + 여유로 잡는다.
MAX_OUTPUT_TOKENS = 4_000
# 프롬프트에 적는 후보 개수 상한. 코드 쪽 상한(`mem0_ingest.MAX_CANDIDATES_PER_CHUNK`)과 같은
# 값이어야 한다 — 모델이 더 내면 뒷부분이 조용히 잘린다.
MAX_CANDIDATES = 24

# 허용 category. 목록 밖 값이 와도 **전량 폐기하지 않는다** — 가장 가까운 값으로 흡수하거나
# 그 후보만 버린다. 값 하나 때문에 후보 전체를 날리지 않는다.
CATEGORIES: frozenset[str] = frozenset(
    {"preference", "emotion", "relationship", "event", "concern", "routine_intent"}
)
# 목록 밖 값이 왔을 때 대신 쓸 값. 버리는 것보다 낫다 — 본문은 멀쩡한데 라벨만 틀린 경우다.
FALLBACK_CATEGORY = "event"

# 역할 표시는 **언어 중립**으로 둔다. `[유저]`처럼 한국어로 쓰면 비한국어 모델이 그 단어를
# 번역해 출력에 섞는다(예: `ユuserが...`).
_ROLE_USER = "[user]"
_ROLE_ASSISTANT = "[assistant]"


class ExtractionSchemaError(ValueError):
    """모델 출력을 통째로 못 믿는다 — 후보 전량 폐기."""


class OutputTruncated(ExtractionSchemaError):
    """출력이 상한에서 잘렸다. 재시도해도 같으므로 덩어리를 쪼개거나 상한을 올려야 한다."""


@dataclass(frozen=True, slots=True)
class SourceMessage:
    """추출에 넘기는 발화 하나.

    `content`는 **살균본**이다. 모델이 보는 글과 근거를 대조하는 글이 같아야 한다 —
    다르면 전각 문자(`ＡＢＣ`·`ｱｲｳ`)나 괄호가 있는 발화에서 좌표가 통째로 어긋난다.
    만드는 쪽(`worker/mem0_jobs.py`)이 `sanitize`로 만들어 넘긴다.
    """

    id: int
    sender: str
    content: str

    @classmethod
    def sanitized(cls, *, id: int, sender: str, content: str | None) -> SourceMessage:
        """원문에서 살균본 발화를 만든다. 이 생성자만 쓰면 두 글이 어긋날 수 없다."""
        return cls(id=id, sender=sender, content=memory.sanitize_text(content or ""))

    @property
    def utf8(self) -> bytes:
        return (self.content or "").encode("utf-8")

    def hash_of(self, start: int, end: int) -> str:
        return hashlib.sha256(self.utf8[start:end]).hexdigest()

    def locate(self, quote: str) -> tuple[int, int] | None:
        """인용 구절의 UTF-8 바이트 구간. 못 찾으면 None.

        모델이 앞뒤 공백을 흘리거나 줄바꿈을 공백으로 바꾸는 일이 잦아 한 번 더 느슨하게 찾는다.
        """
        body = self.content or ""
        q = (quote or "").strip()
        if not q:
            return None
        idx = body.find(q)
        if idx < 0:
            # 공백만 다른 경우를 구제한다. 공백을 지운 사본에서 찾고 원문 좌표로 되돌린다.
            squeezed = "".join(body.split())
            target = "".join(q.split())
            if not target or target not in squeezed:
                return None
            # 원문에서 같은 글자 순서를 다시 훑어 시작·끝 글자 위치를 잡는다.
            hit = squeezed.index(target)
            seen = start_char = 0
            for i, ch in enumerate(body):
                if ch.isspace():
                    continue
                if seen == hit:
                    start_char = i
                    break
                seen += 1
            else:
                return None
            seen = 0
            end_char = start_char
            for i in range(start_char, len(body)):
                if not body[i].isspace():
                    seen += 1
                if seen == len(target):
                    end_char = i + 1
                    break
            else:
                return None
            idx, q = start_char, body[start_char:end_char]
        start = len(body[:idx].encode("utf-8"))
        return start, start + len(q.encode("utf-8"))


# ─────────────────────────────────────────────────────────────
# 언어별 프롬프트 — **전문을 각 언어로 쓴다.**
#
# 한국어 본문에 언어 지시 한 줄만 갈아 끼우면 지시문 절반이 한국어라 모델이 출력 언어를
# 한국어로 끌어당기고, `'유저가 ~한다'`라는 한국어 리터럴을 문장 주어로 쓰라고 지시하는 꼴이
# 된다(일본어 유저 기억이 `ユuserが朝ごはんを...`로 나온다).
# ─────────────────────────────────────────────────────────────
_OUTPUT_SHAPE = (
    '{"candidates":[{"text":"...","category":"...","evidence":'
    '[{"message_id":123,"quote":"..."}]}]}'
)

# 공개본: 실제 문구/목록은 생략했다.
_KO = """[공개본에서는 프롬프트 본문을 생략함: 장기 기억 추출기(ko)]

[출력]
{shape}

[category] preference | relationship | concern | emotion | routine_intent | event

- 후보는 최대 {cap}개까지만 낸다.
- 설명도 코드펜스도 붙이지 말고 JSON만 출력한다."""

# 공개본: 실제 문구/목록은 생략했다.
_EN = """[Prompt body omitted in the public copy: long-term memory extractor (en)]

[Output]
{shape}

[category] preference | relationship | concern | emotion | routine_intent | event

- Produce at most {cap} candidates.
- Output only JSON. No prose, no code fences."""

# 공개본: 실제 문구/목록은 생략했다.
_JA = """[公開版ではプロンプト本文を省略: 長期記憶の抽出器(ja)]

[出力]
{shape}

[category] preference | relationship | concern | emotion | routine_intent | event

- 候補は最大{cap}個までです。
- 説明もコードフェンスも付けず、JSONだけを出力します。"""

_PROMPTS = {"ko": _KO, "en": _EN, "ja": _JA}


def build_system(language: str | None, *, retention_enabled: bool = False) -> str:
    """추출기 system 프롬프트. 캐피 페르소나와 무관한 별도 유틸리티 프롬프트다.

    **언어별로 전문이 다르다.** 한 줄만 갈아 끼우면 나머지 지시가 한국어라 출력이 한국어로 끌린다.
    """
    template = _PROMPTS.get(i18n.resolve(language), _PROMPTS[i18n.FALLBACK])
    system = template.format(shape=_OUTPUT_SHAPE, cap=MAX_CANDIDATES)
    if retention_enabled:
        # 공개본: 실제 문구/목록은 생략했다.
        system += (
            "\nEach candidate also has context_priority (required|related) and priority_reason "
            "(explicit_preserve|durable_constraint|direct_reference|related). "
            "[공개본에서는 프롬프트 본문을 생략함: 보존 모드 우선순위 규칙]"
        )
    return system


def render_conversation(messages: list[SourceMessage]) -> str:
    """`#id [역할] 본문`. 본문은 이미 살균본이다(`SourceMessage.sanitized`).

    역할 표시는 언어 중립으로 둔다 — 한국어로 쓰면 비한국어 모델이 그 단어를 번역해 출력에 섞는다.
    """
    return "\n".join(
        f"#{m.id} {_ROLE_USER if m.sender == 'user' else _ROLE_ASSISTANT} {m.content}"
        for m in sorted(messages, key=lambda x: x.id)
    )


def _payload(text: str) -> dict:
    raw = (text or "").strip()
    if raw.startswith("```"):  # 코드펜스는 금지지만 오면 벗긴다
        raw = raw.strip("`")
        raw = raw.split("\n", 1)[1] if "\n" in raw else raw
    try:
        obj = json.loads(raw)
    except ValueError as e:
        raise ExtractionSchemaError(f"JSON 파싱 실패: {e}") from e
    if not isinstance(obj, dict):
        raise ExtractionSchemaError("최상위가 객체가 아니다")
    return obj


# 사실 안에 들어가면 안 되는 시점 표현.
#
# 프롬프트로 금지해도 모델이 **일부(실측 약 3.5%) 흘린다**.
# 그래서 코드에서 한 번 더 막는다. 걸리면 그 후보를 버린다 — 빠진 기억은 다시 뽑으면
# 되지만, 틀린 날짜가 박힌 기억은 캐피가 그대로 말한다.
#
# 기준일이 사라지면 뜻이 어긋나는 말만 넣는다. '아침'·'저녁'처럼 하루 안의 때는 언제
# 읽어도 뜻이 같으니 넣지 않는다.
_RELATIVE_TIME = re.compile(
    r"어제|오늘|내일|모레|그저께|엊그제|지난\s*(?:주|달|해|밤)|이번\s*(?:주|달|해)"
    r"|다음\s*(?:주|달|해)|요즘|최근|근래|아까|방금|올해|작년|내년|며칠\s*전"
    r"|昨日|今日|明日|あさって|おととい|先週|先月|今週|今月|来週|来月"
    r"|最近|さっき|今年|去年|来年|数日前"
    r"|\byesterday\b|\btoday\b|\btomorrow\b|\bjust now\b|\brecently\b|\blately\b"
    r"|\b(?:last|this|next)\s+(?:week|month|year|night)\b"
    r"|\bdays ago\b|\bthe other day\b",
    re.IGNORECASE,
)


def parse(
    text: str, *, messages: list[SourceMessage], finish_reason: str | None = None
) -> tuple[list[Candidate], list[tuple[str, str]]]:
    """모델 출력 → (검증된 후보, [(본문, 폐기사유)]).

    **전량 폐기는 출력을 통째로 못 믿을 때만** 한다 — JSON이 아니거나 `candidates`가 배열이 아닐 때.
    후보 하나의 문제는 그 후보만 버린다. 하나만 어긋나도 전부 날리면 같은 입력으로
    재시도만 하다 잡이 죽고, 그 사람의 기억이 통째로 멈춘다.

    `finish_reason`이 `length`면 출력이 상한에서 잘린 것이다. 재시도해도 같으므로 따로 구분한다.
    """
    if finish_reason == "length":
        raise OutputTruncated("출력이 상한에서 잘렸다 — 덩어리를 쪼개거나 상한을 올려야 한다")
    obj = _payload(text)
    items = obj.get("candidates")
    if not isinstance(items, list):
        raise ExtractionSchemaError("candidates가 배열이 아니다")

    by_id = {m.id: m for m in messages}
    out: list[Candidate] = []
    dropped: list[tuple[str, str]] = []

    for item in items:
        if not isinstance(item, dict):
            dropped.append((str(item)[:80], "not_an_object"))
            continue
        body = item.get("text")
        category = item.get("category")
        spans = item.get("evidence")
        if not isinstance(body, str) or not body.strip():
            dropped.append((str(body)[:80], "empty_text"))
            continue
        # 라벨만 틀린 경우까지 버리지 않는다 — 본문은 멀쩡하다.
        if category not in CATEGORIES:
            category = FALLBACK_CATEGORY
        if not isinstance(spans, list) or not spans:
            dropped.append((body, "no_evidence"))
            continue

        # 근거 하나가 어긋나도 **그 근거만 버리고 후보는 살린다.** 유저 발화 근거가 하나라도
        # 남으면 그 후보는 유효하다. 첫 문제에서 멈춰 후보 전체를 버리면, 모델이 유저 발화와
        # 캐피 발화를 함께 대는 일이 잦아 멀쩡한 기억이 통째로 사라진다.
        verified: list[EvidenceSpan] = []
        problem: str | None = None
        for sp in spans:
            if not isinstance(sp, dict):
                problem = problem or "bad_evidence_shape"
                continue
            mid, quote = sp.get("message_id"), sp.get("quote")
            if not isinstance(mid, int) or not isinstance(quote, str):
                problem = problem or "bad_evidence_shape"
                continue
            src = by_id.get(mid)
            if src is None:
                problem = problem or "unknown_message_id"
                continue
            if src.sender != "user":
                # 상대 발화는 대명사 해석용일 뿐 단독 근거가 아니다 — 이 근거만 뺀다.
                problem = problem or "assistant_evidence"
                continue
            found = src.locate(quote)
            if found is None:
                problem = problem or "quote_not_found"
                continue
            start, end = found
            verified.append(
                EvidenceSpan(
                    message_id=mid, sender=src.sender, start_utf8=start, end_utf8=end,
                    content_hash=src.hash_of(start, end),
                )
            )
        if not verified:
            dropped.append((body, problem or "no_evidence"))
            continue
        # 근거를 다 갖췄어도 본문에 시점 표현이 남아 있으면 버린다. 언제였는지는 따로
        # 붙으므로, 본문에 박힌 '어제'는 나중에 읽을 때 반드시 틀린 날이 된다.
        if _RELATIVE_TIME.search(body):
            dropped.append((body, "relative_time"))
            continue
        priority = item.get("context_priority", "related")
        reason = item.get("priority_reason", "related")
        if priority not in {"related", "required"} or reason not in {
            "related", "explicit_preserve", "durable_constraint", "direct_reference",
        }:
            dropped.append((body, "invalid_context_priority"))
            continue
        if priority == "required" and reason not in {"explicit_preserve", "durable_constraint"}:
            priority = "related"
        out.append(Candidate(text=body, evidence=tuple(verified), category=category,
                             context_priority=priority))

    return out, dropped
