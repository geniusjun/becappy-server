"""v2 회상 — 폐기된 기억이 프롬프트로 돌아오지 않는다.

mem0는 candidate-add-only라 과거와 현재의 상반된 기억이 벡터 저장소에 함께 남는다.
벡터 검색만 믿으면 사용자가 "이제 회사 안 다녀"라고 말한 뒤에도 캐피가 예전 직장을 꺼낸다.
그래서 여기 테스트의 핵심은 **무엇이 안 나오는가**다.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

import pytest

from app.services.memory import mem0_recall as mr

UID = uuid.uuid4()


@dataclass
class _Hit:
    id: str
    distance: float
    payload: dict


class _Adapter:
    def __init__(self, hits, boom=False):
        self._hits, self._boom = hits, boom
        self.calls = 0

    async def search(self, vector, *, user_id, limit, timeout):
        self.calls += 1
        if self._boom:
            raise RuntimeError("provider down")
        return self._hits


class _Session:
    """registry 조회를 흉내낸다. `rows`는 (pid, status, occurred_at, group) 튜플."""

    def __init__(self, rows, boom=False):
        self._rows, self._boom = rows, boom
        self.params = None

    async def execute(self, stmt, params=None):
        if self._boom:
            raise RuntimeError("db down")
        self.params = params
        return _Result(self._rows)


class _Result:
    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


async def _embed(q, **_):
    return [0.1] * 8


def _hit(pid, distance=0.5, text="회사에 다닌다"):
    return _Hit(id=pid, distance=distance, payload={"text": text, "user_id": str(UID)})


async def test_active_memory_is_returned():
    a = _Adapter([_hit("p1")])
    s = _Session([("p1", "active", None, None)])
    got = await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed)
    assert [g.text for g in got] == ["회사에 다닌다"]


@pytest.mark.parametrize("status", ["superseded", "duplicate", "pending", "excluded",
                                    "rejected_policy"])
async def test_non_visible_statuses_never_surface(status):
    """registry가 걸러야 할 상태가 하나라도 새면 옛 사실이 되살아난다.

    실제 필터는 SQL의 `semantic_status = ANY(:statuses)`가 한다. 여기서는 그 목록에
    이 상태들이 들어 있지 않다는 계약을 고정한다.
    """
    assert status not in mr.VISIBLE_STATUSES


def test_visible_statuses_are_exactly_active_and_ambiguous():
    """목록이 넓어지면 폐기된 기억이 조용히 돌아온다."""
    assert set(mr.VISIBLE_STATUSES) == {"active", "ambiguous"}


async def test_query_filter_asks_only_for_visible_statuses():
    """SQL에 넘기는 상태 목록이 VISIBLE_STATUSES와 같아야 한다."""
    a = _Adapter([_hit("p1")])
    s = _Session([("p1", "active", None, None)])
    await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed)
    assert s.params["statuses"] == list(mr.VISIBLE_STATUSES)
    assert s.params["user_id"] == UID


async def test_hit_without_registry_row_is_dropped():
    """registry에 없는 벡터는 판정되지 않은 것이다 — 보여주면 안 된다."""
    a = _Adapter([_hit("orphan")])
    s = _Session([])          # registry에 아무것도 없다
    assert await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed) == []


async def test_registry_row_without_a_hit_is_ignored():
    """검색에 안 걸린 기억을 registry만 보고 끌어오지 않는다."""
    a = _Adapter([_hit("p1")])
    s = _Session([("p1", "active", None, None), ("p2", "active", None, None)])
    got = await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed)
    assert len(got) == 1


async def test_hit_without_text_payload_is_dropped():
    a = _Adapter([_Hit(id="p1", distance=0.5, payload={"user_id": str(UID)})])
    s = _Session([("p1", "active", None, None)])
    assert await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed) == []


# ── 실패해도 대화는 살아야 한다 ─────────────────────────────

async def test_provider_failure_returns_empty_not_raise():
    """회상은 대화의 보조지 전제가 아니다. provider가 죽었다고 대화가 죽으면 안 된다."""
    a = _Adapter([], boom=True)
    s = _Session([])
    assert await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed) == []


async def test_registry_failure_returns_empty_not_raise():
    a = _Adapter([_hit("p1")])
    s = _Session([], boom=True)
    assert await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed) == []


async def test_embedding_failure_returns_empty_not_raise():
    async def _boom(q, **_):
        raise RuntimeError("embed down")

    a = _Adapter([_hit("p1")])
    assert await mr.recall(_Session([]), UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_boom) == []


async def test_empty_query_skips_the_provider_entirely():
    """빈 질의로 검색을 부르면 돈만 쓰고 결과는 무의미하다."""
    a = _Adapter([_hit("p1")])
    assert await mr.recall(_Session([]), UID, query="  ", adapter=a, embed_query=_embed) == []
    assert a.calls == 0


# ── ambiguous 처리 ────────────────────────────────────────

async def test_ambiguous_is_kept_not_discarded():
    """판정 못 한 건 '모른다'이지 '없다'가 아니다."""
    a = _Adapter([_hit("p1", text="회사에 다닌다"), _hit("p2", text="회사를 그만뒀다")])
    g = uuid.uuid4()
    s = _Session([("p1", "ambiguous", None, g), ("p2", "ambiguous", None, g)])
    got = await mr.recall(s, UID, query="회사 얘기 뭐였지?", adapter=a, embed_query=_embed)
    assert len(got) == 2 and all(x.uncertain for x in got)


def test_render_tells_capi_not_to_assert_when_uncertain():
    """캐피가 단정하면 틀렸을 때 사용자가 정정해야 한다. 확실하지 않으면 단정하지 않게 안내한다."""
    items = [
        mr.Recalled("회사를 그만뒀다", "ambiguous", 0.5,
                    datetime(2026, 8, 1, tzinfo=timezone.utc), uuid.uuid4()),
    ]
    out = mr.render_block(items, today=date(2026, 8, 8), tz_name="Asia/Seoul")
    assert "단정하지" in out
    # 시점은 보이되 **절대 날짜가 아니라 상대 표현**이다. 페르소나가 날짜를 숫자로
    # 말하지 말라고 못 박아서, 프롬프트에 '2026-08-01'을 넣으면 그대로 말할 여지를 준다.
    assert "지난주" in out
    assert "2026-08-01" not in out


def test_render_puts_time_on_certain_memories_too():
    """확실한 기억에 시점이 없으면 옛일이 지금 일로 말해진다.

    예: 반년 전 얘기를 캐피가 "지금 하고 있지"로 답한다. 확실한 기억이 대부분이므로
    시점을 모든 항목에 붙인다.
    """
    items = [
        mr.Recalled("월드컵을 보고 있다", "active", 0.3,
                    datetime(2026, 2, 8, tzinfo=timezone.utc), None),
        mr.Recalled("오늘 개발을 했다", "active", 0.3,
                    datetime(2026, 8, 8, 3, tzinfo=timezone.utc), None),
    ]
    out = mr.render_block(items, today=date(2026, 8, 8), tz_name="Asia/Seoul")
    assert "달 전) 월드컵을 보고 있다" in out
    assert "(오늘) 오늘 개발을 했다" in out


def test_render_time_labels_follow_language():
    """시점 표기가 한국어로 새어 나가면 모델이 그 언어로 답한다."""
    items = [mr.Recalled("강남에서 미팅했다", "active", 0.3,
                         datetime(2026, 8, 7, tzinfo=timezone.utc), None)]
    assert "(yesterday)" in mr.render_block(
        items, language="en", today=date(2026, 8, 8), tz_name="Asia/Seoul")
    assert "(きのう)" in mr.render_block(
        items, language="ja", today=date(2026, 8, 8), tz_name="Asia/Seoul")


def test_render_falls_back_when_timezone_is_broken():
    """저장된 시간대가 깨져도 Asia/Seoul로 폴백해 **정상 라벨**이 나온다.

    예외 처리 경로에는 닿지 않는다 — `safe_zone`이 먼저 폴백하기 때문이다. 라벨까지 단언해 폴백이 엉뚱한 날짜를 내면 잡는다.
    """
    items = [mr.Recalled("고양이를 키운다", "active", 0.3,
                         datetime(2026, 8, 1, tzinfo=timezone.utc), None)]
    out = mr.render_block(items, today=date(2026, 8, 8), tz_name="Not/AZone")
    assert "(지난주) 고양이를 키운다" in out


def test_render_marks_time_unknown_when_value_is_not_a_datetime():
    """시각 값이 깨져도 대화는 계속된다 — 예외를 밖으로 흘리지 않는다."""
    items = [mr.Recalled("고양이를 키운다", "active", 0.3, "2026-08-01", None)]  # type: ignore[arg-type]
    out = mr.render_block(items, today=date(2026, 8, 8), tz_name="Asia/Seoul")
    assert "시점 모름" in out
    assert "고양이를 키운다" in out


@pytest.mark.parametrize(
    "days,expected",
    [(0, "오늘"), (1, "어제"), (6, "6일 전"), (7, "지난주"), (13, "지난주"),
     (14, "2주 전"), (29, "4주 전"), (30, "지난달"), (59, "지난달"),
     (60, "2달 전"), (299, "9달 전"), (300, "오래전"), (900, "오래전")],
)
def test_when_label_boundaries(days, expected):
    """구간 경계 고정. `d < 7`을 `d <= 7`로 바꾸는 식의 변경을 여기서 잡는다."""
    base = date(2026, 8, 8)
    occurred = datetime(2026, 8, 8, 12, tzinfo=timezone.utc) - timedelta(days=days)
    assert mr._when_label(occurred, base, "Asia/Seoul", "ko") == expected


@pytest.mark.parametrize("now_text,event_text,zone,language,expected", [
    ("2026-10-15T00:01:00+09:00", "2026-10-15T00:00:00+09:00", "Asia/Seoul", "ko", "오늘"),
    ("2026-10-15T04:01:00+09:00", "2026-10-15T03:59:00+09:00", "Asia/Seoul", "ko", "오늘"),
    ("2026-10-15T00:01:00+09:00", "2026-10-14T23:59:00+09:00", "Asia/Seoul", "ko", "어제"),
    ("2026-10-15T00:01:00-04:00", "2026-10-15T00:00:00-04:00", "America/New_York", "en", "today"),
    ("2026-10-15T00:01:00-04:00", "2026-10-14T23:59:00-04:00", "America/New_York", "en", "yesterday"),
])
def test_when_label_uses_local_calendar_on_both_sides(now_text, event_text, zone, language, expected):
    from app.core.time_utils import reward_date_for

    now, event = datetime.fromisoformat(now_text), datetime.fromisoformat(event_text)
    assert mr._when_label(event, reward_date_for(now, zone), zone, language) == expected


def test_when_label_without_explicit_today_uses_the_same_calendar(monkeypatch):
    now = datetime.fromisoformat("2026-10-15T00:01:00+09:00")

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return now.astimezone(tz)

    monkeypatch.setattr(mr, "datetime", FrozenDatetime)
    event = datetime.fromisoformat("2026-10-14T23:59:00+09:00")
    assert mr._when_label(event, None, "Asia/Seoul", "ko") == "어제"


def test_when_label_keeps_explicit_reference_unknown_and_future_semantics():
    event = datetime.fromisoformat("2026-10-15T00:00:00+09:00")
    assert mr._when_label(event, date(2026, 10, 16), "Asia/Seoul", "ko") == "어제"
    assert mr._when_label(None, date(2026, 10, 16), "Asia/Seoul", "ko") == "시점 모름"
    # Preserve the existing future behavior; this fix only aligns the calendar basis.
    assert mr._when_label(event, date(2026, 10, 14), "Asia/Seoul", "ko") == "오늘"


def test_unsupported_language_falls_back_to_english_not_korean():
    """지원 밖 언어에 한국어 라벨이 가면 모델이 한국어로 답한다."""
    occurred = datetime(2026, 8, 7, 12, tzinfo=timezone.utc)
    assert mr._when_label(occurred, date(2026, 8, 8), "Asia/Seoul", "fr") == "yesterday"


def test_render_is_empty_when_nothing_recalled():
    """빈 블록을 넣으면 프리픽스만 늘고 의미가 없다."""
    assert mr.render_block([]) == ""


def test_render_separates_sure_from_unsure():
    items = [
        mr.Recalled("고양이를 키운다", "active", 0.3, None, None),
        mr.Recalled("회사를 그만뒀다", "ambiguous", 0.4, None, uuid.uuid4()),
    ]
    out = mr.render_block(items)
    assert out.index("고양이를 키운다") < out.index("단정하지")


async def test_results_are_capped_by_limit():
    hits = [_hit(f"p{i}", distance=0.1 + i / 100) for i in range(20)]
    rows = [(f"p{i}", "active", None, None) for i in range(20)]
    got = await mr.recall(_Session(rows), UID, query="그때 무슨 얘기했지?",
                          adapter=_Adapter(hits), embed_query=_embed, limit=5)
    assert len(got) == 5


async def test_closer_distance_comes_first():
    """vecs는 **거리**를 준다 — 낮을수록 관련 있다. 내림차순으로 정렬하면 가장 관련 없는
    기억이 프롬프트에 실린다(예: '여자친구' 질의에 '물 마시기 루틴'이 1등이 된다).
    """
    a = _Adapter([_hit("p1", distance=0.80, text="덜 관련"),
                  _hit("p2", distance=0.20, text="더 관련")])
    s = _Session([("p1", "active", None, None), ("p2", "active", None, None)])
    got = await mr.recall(s, UID, query="그때 무슨 얘기했지?", adapter=a, embed_query=_embed)
    assert got[0].text == "더 관련"


async def test_absolute_cap_still_applies():
    """상대 컷을 써도 터무니없이 먼 것은 막는다."""
    a = _Adapter([_hit("p1", distance=0.99, text="무관")])
    s = _Session([("p1", "active", None, None)])
    assert await mr.recall(s, UID, query="그때 무슨 얘기했지?", adapter=a, embed_query=_embed) == []


async def test_cut_is_relative_once_there_are_enough_results():
    """상대 거리로 꼬리를 자른다. 단 **최소 개수는 채운다**.

    margin만 쓰면 같은 주제 기억이 여럿일 때 정작 찾는 게 밀려난다 — 실측에서
    "여자친구 이름 기억나?"에 여자친구 관련 3건이 앞을 채우고 이름이 있는 기억이 잘려
    캐피가 "이름은 들은 적 없어"라고 답했다.
    """
    hits = [_hit(f"n{i}", distance=0.30 + i * 0.001, text=f"가깝다{i}") for i in range(6)]
    hits.append(_hit("far", distance=0.60, text="멀다"))
    rows = [(h.id, "active", None, None) for h in hits]
    got = await mr.recall(_Session(rows), UID, query="그때 무슨 얘기했지?",
                          adapter=_Adapter(hits), embed_query=_embed)
    # 6건이 margin 안에 있으므로 최소 개수를 이미 넘겼다 → 먼 것은 잘린다.
    assert "멀다" not in [g.text for g in got]


async def test_minimum_is_filled_when_the_margin_cuts_too_much():
    """꼬리를 너무 자르면 찾는 기억이 빠진다. 절대 상한 안쪽에서 최소한은 채운다.

    인사에 기억이 딸려오는 문제는 `needs_recall`이 따로 막으므로, margin을 느슨하게 해도
    그 방어는 그대로다.
    """
    hits = [_hit(f"p{i}", distance=0.70 + i * 0.03) for i in range(8)]
    rows = [(f"p{i}", "active", None, None) for i in range(8)]
    got = await mr.recall(_Session(rows), UID, query="그때 무슨 얘기했지?",
                          adapter=_Adapter(hits), embed_query=_embed)
    assert len(got) == mr.MIN_KEEP


async def test_minimum_never_overrides_the_absolute_cap():
    """최소 개수를 채우려고 터무니없이 먼 것까지 끌어오면 안 된다."""
    hits = [_hit("near", distance=0.30), _hit("far", distance=0.99, text="무관")]
    rows = [("near", "active", None, None), ("far", "active", None, None)]
    got = await mr.recall(_Session(rows), UID, query="그때 무슨 얘기했지?",
                          adapter=_Adapter(hits), embed_query=_embed)
    assert [g.text for g in got] == ["회사에 다닌다"]


# ── 회상할 발화인지 판단 ─────────────────────────────────────

@pytest.mark.parametrize("q", ["안녕", "ㅇㅇ", "그렇구나", "ㅋㅋㅋ", "응", "고마워", "ㅎㅎ"])
def test_greetings_and_backchannel_do_not_recall(q):
    """'안녕' 한마디에 '사이가 안 좋다'가 딸려오면 캐피가 뜬금없이 그 얘기를 꺼낸다(실측)."""
    assert not mr.needs_recall(q)


@pytest.mark.parametrize("q", [
    "내 여자친구 이름 뭐였지?",
    "내 루틴 뭐있었지?",
    "어제 무슨 얘기했지?",
    "오늘 진짜 힘들었어",
    "서윤이?",                 # 4글자지만 되짚는 표지가 있다
    "전에 말한 그거",
])
def test_lookback_turns_do_recall(q):
    """방어가 정상 질문까지 막으면 캐피가 아무것도 기억 못 하게 된다."""
    assert mr.needs_recall(q)


def test_short_turn_with_question_mark_still_recalls():
    """짧다고 무조건 넘기면 '서윤이?' 같은 되묻기를 놓친다."""
    assert mr.needs_recall("서윤이?")
    assert not mr.needs_recall("서윤이")


async def test_skipped_turn_does_not_call_the_provider():
    """넘길 발화에 임베딩을 부르면 돈과 지연만 쓴다."""
    a = _Adapter([_hit("p1")])
    assert await mr.recall(_Session([]), UID, query="안녕", adapter=a, embed_query=_embed) == []
    assert a.calls == 0


# ── 단계별 계측 — 결과는 그대로, 어디서 느렸는지만 남긴다 ─────────────

_Q = "회사 얘기 뭐였지?"


def _slow_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "v2 회상 느림" in r.getMessage()]


async def test_trace_marks_each_finished_stage_in_order():
    """경계에서 끊긴 뒤에도 어디까지 왔는지 남아야 임베딩·검색·registry 중 원인을 가른다."""
    trace: dict[str, float] = {}
    s = _Session([("p1", "active", None, None)])
    got = await mr.recall(s, UID, query=_Q, adapter=_Adapter([_hit("p1")]), embed_query=_embed, trace=trace)
    assert len(got) == 1
    assert list(trace) == ["embed_s", "search_s", "registry_s"]
    assert 0 <= trace["embed_s"] <= trace["search_s"] <= trace["registry_s"]


async def test_trace_shows_which_stage_failed():
    async def _boom(q, **_):
        raise RuntimeError("embed down")

    trace: dict[str, float] = {}
    await mr.recall(_Session([]), UID, query=_Q, adapter=_Adapter([_hit("p1")]), embed_query=_boom, trace=trace)
    assert list(trace) == ["failed_s"]

    trace = {}
    await mr.recall(_Session([], boom=True), UID, query=_Q, adapter=_Adapter([_hit("p1")]),
                    embed_query=_embed, trace=trace)
    assert list(trace) == ["embed_s", "search_s", "registry_failed_s"]


async def test_skipped_turn_leaves_the_trace_empty():
    trace: dict[str, float] = {}
    await mr.recall(_Session([]), UID, query="안녕", adapter=_Adapter([_hit("p1")]), embed_query=_embed, trace=trace)
    assert trace == {}


async def test_slow_recall_is_logged_even_when_it_succeeds(monkeypatch, caplog):
    """느린 회상은 성공해도 WARNING으로 남는다 — 실패·타임아웃 줄과 같은 수준에서 보여야 한다."""
    monkeypatch.setattr(mr, "SLOW_RECALL_WARN_S", 0.0)
    s = _Session([("p1", "active", None, None)])
    with caplog.at_level(logging.WARNING, logger="moly"):
        got = await mr.recall(s, UID, query=_Q, adapter=_Adapter([_hit("p1")]), embed_query=_embed)
    assert [r.text for r in got] == ["회사에 다닌다"]
    lines = _slow_lines(caplog)
    assert len(lines) == 1 and "registry_s" in lines[0] and "hits=1" in lines[0]


async def test_slow_recall_without_hits_is_logged_too(monkeypatch, caplog):
    """기억이 없는 사용자도 임베딩·검색은 똑같이 거친다. 느렸다면 그쪽도 보여야 한다."""
    monkeypatch.setattr(mr, "SLOW_RECALL_WARN_S", 0.0)
    with caplog.at_level(logging.WARNING, logger="moly"):
        assert await mr.recall(_Session([]), UID, query=_Q, adapter=_Adapter([]), embed_query=_embed) == []
    lines = _slow_lines(caplog)
    assert len(lines) == 1 and "search_s" in lines[0] and "hits=0" in lines[0]


async def test_fast_recall_logs_nothing(caplog):
    s = _Session([("p1", "active", None, None)])
    with caplog.at_level(logging.WARNING, logger="moly"):
        await mr.recall(s, UID, query=_Q, adapter=_Adapter([_hit("p1")]), embed_query=_embed)
    assert _slow_lines(caplog) == []
