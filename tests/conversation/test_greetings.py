"""선발화 프리셋 — 시간대 버킷·풀 무결성·조사 처리."""
from app.services.conversation import greetings as g


def test_time_bucket_covers_all_24_hours():
    buckets = {h: g.time_bucket(h) for h in range(24)}
    assert buckets[4] == "dawn" and buckets[6] == "dawn"
    assert buckets[7] == "morning" and buckets[10] == "morning"
    assert buckets[11] == "day" and buckets[16] == "day"
    assert buckets[17] == "evening" and buckets[20] == "evening"
    # 21~03 = 밤(하루 경계 04:00 직전까지)
    assert all(buckets[h] == "night" for h in (21, 22, 23, 0, 1, 2, 3))
    assert set(buckets.values()) == set(g._HOME_BY_TIME)  # 빈 풀을 가리키는 버킷 없음


def _expected(pool, nickname):
    """이름 자리가 있는 문구는 치환된 형태로 비교(원문 풀엔 '{subj}'로 들어있음)."""
    return {g._personalize(t, nickname) if "{" in t else t for t in pool}


def test_home_enter_picks_from_the_hour_bucket():
    for hour, bucket in ((5, "dawn"), (9, "morning"), (14, "day"), (18, "evening"), (23, "night")):
        picked = {g.pick("home_enter", "지훈", hour, "ko") for _ in range(60)}
        assert picked <= _expected(g._HOME_BY_TIME[bucket], "지훈")  # 다른 시간대 인사 안 샘


def test_home_enter_without_hour_falls_back_to_day():
    assert g.pick("home_enter", "지훈", language="ko") in _expected(g._HOME_BY_TIME["day"], "지훈")


def test_every_context_has_a_pool():
    for ctx in g.CONTEXTS:
        assert g.pick(ctx, "지훈", 12, "ko")  # KeyError·빈 풀 없이 문구가 나온다


def test_pools_nonempty_and_no_internal_dupes():
    for pool in (*g._HOME_BY_TIME.values(), *g._POOLS.values()):
        assert pool                                  # 빈 풀 없음
        assert len(set(pool)) == len(pool)           # 풀 내부 중복 없음


def test_with_wa_and_subject_josa():
    assert g.with_wa("서준") == "서준과" and g.with_wa("지호") == "지호와"
    assert g.subject("서준") == "서준이" and g.subject("지호") == "지호가"


def test_non_korean_name_no_josa():
    # 비한글 이름엔 한국어 조사를 붙이지 않는다 — 'Alex야' 방지.
    assert g.copula("Alex") == "Alex"
    assert g.quote_ira("Alex") == "Alex"
    assert g.with_wa("Alex") == "Alex"
    assert g.vocative("Alex") == "Alex" and g.subject("Alex") == "Alex"
    # 한글 이름은 조사 유지.
    assert g.copula("지훈") == "지훈이야" and g.copula("지호") == "지호야"


def test_ja_pools_integrity():
    # ja 풀이 ko/en과 같은 버킷·컨텍스트를 모두 덮는다(KeyError 방지).
    assert set(g._HOME_BY_TIME_JA) == set(g._HOME_BY_TIME)
    assert set(g._POOLS_JA) == set(g._POOLS)
    for pool in (*g._HOME_BY_TIME_JA.values(), *g._POOLS_JA.values(), g._ONBOARDING_JA):
        assert pool and len(set(pool)) == len(pool)  # 빈 풀·내부 중복 없음


def test_ja_every_context_has_a_pool():
    for ctx in g.CONTEXTS:
        assert g.pick(ctx, "Ken", 12, language="ja")  # KeyError·빈 풀 없이 문구가 나온다


def test_unsupported_language_falls_back_to_english_pool():
    # zh 등 미지원 → en 버킷 폴백(한국어·일본어로 새지 않음).
    picks = {g.pick("evening", "Sam", language="zh") for _ in range(40)}
    assert picks <= set(g._POOLS_EN["evening"])
