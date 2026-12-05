"""일본어 정식 지원 — LLM 언어규칙 표면.

프롬프트 언어규칙의 ja 분기를 검증한다. 핵심: ja는 한자·가나 허용, 한글만 배제.
"""
from app.services.journal import diary_prompts
from app.services.conversation import prompts


def test_chat_system_prompt_ja_allows_kanji_forbids_hangul():
    sp = prompts.system_prompt("ja")
    assert "Chinese characters" not in sp   # ja는 한자 금지 안 함(정상 일본어 보존)
    assert "ハングル" in sp                   # 한글 혼입만 금지
    assert "Requested quotations follow the same script limits" in prompts.system_prompt("en")
    assert "Preserve the supplied user nickname" in prompts.system_prompt("en")
    assert "한국어" in prompts.system_prompt("ko")               # ko는 그대로


def test_diary_prompt_ja_allows_kanji_keeps_weather_header():
    dp = diary_prompts.diary_prompt("ja", "Ken")
    assert "Chinese characters" not in dp
    assert "ハングル" in dp
    assert "Weather:" in dp  # parse()가 값(enum) 기준으로 인식하도록 영어 날씨 헤더 유지
    assert "Chinese characters" in diary_prompts.diary_prompt("en", "Sam")  # en은 그대로


# --- 캐릭터 이름의 라틴 표기 ---
#
# 영어(와 지원 밖 언어)는 한국어 페르소나를 그대로 쓰므로, 이름이 '캐피'로만 적혀 있으면
# 모델이 라틴 표기를 지어낸다(예: "My name is Capi."). 푸시 알림은 'Cappy'로 나가므로
# (notify.py) 유저는 Cappy에게 알림을 받고 들어와 Capi와 대화하게 된다.
def test_latin_name_is_pinned_for_non_ko_ja():
    for lang in ("en", "en-US", "zh-Hant-TW", "es"):
        sp = prompts.system_prompt(lang)
        assert "Cappy" in sp, f"{lang}: 라틴 이름이 프롬프트에 없다 — 모델이 지어낸다"


def test_ko_and_ja_keep_their_own_names():
    """라틴 이름을 못 박은 게 ko·ja로 새면 안 된다."""
    assert "Cappy" not in prompts.system_prompt("ko")
    assert "Cappy" not in prompts.system_prompt("ja")
    assert "\u30ad\u30e3\u30d4\u30fc" in prompts.system_prompt("ja")


# --- 콘텐츠 언어는 ko·en·ja 셋뿐 ---
#
# LLM 지시에 원본 언어 태그를 그대로 넣으면 중국어 유저는 중국어로, 태국어 유저는 태국어로
# 답을 받는데, 푸시와 서버 문구는 i18n.resolve 폴백으로 영어라 한 유저가 화면마다 다른 언어를
# 본다. 페르소나·말투·검수 프롬프트도 셋만 준비돼 있어 나머지는 품질을 보장할 수 없다.
# 그래서 ko·ja가 아니면 전부 영어다.
_UNSUPPORTED = ("zh-Hant-TW", "es-ES", "th", "fr", "vi")


def test_chat_falls_back_to_english_outside_ko_ja():
    for lang in _UNSUPPORTED:
        sp = prompts.system_prompt(lang)
        assert "reply only in English." in sp, f"{lang}: 영어로 안 떨어진다"
        # 태그 조각이 영어 단어에 우연히 들어갈 수 있어(th -> the) 지시문 형태로 정확히 본다.
        assert f"in {lang}." not in sp, f"{lang}: 원본 언어 태그가 프롬프트에 새어 들어갔다"


def test_diary_falls_back_to_english_outside_ko_ja():
    for lang in _UNSUPPORTED:
        dp = diary_prompts.diary_prompt(lang, "Kim")
        assert "naturally in English." in dp, f"{lang}: 일기가 영어로 안 떨어진다"
        assert f"in {lang}." not in dp, f"{lang}: 원본 언어 태그가 일기 프롬프트에 새어 들어갔다"


def test_supported_languages_are_unchanged():
    """ko·ja는 그대로여야 한다. 지역 태그가 붙어도 같은 버킷으로 간다."""
    assert "반드시 한국어" in prompts.system_prompt("ko-KR")
    assert "日本語" in prompts.system_prompt("ja-JP")
    assert "reply only in English." in prompts.system_prompt("en-US")


# --- 영어 네이티브 페르소나 ---
#
# 영어 유저에게 한국어로 쓰인 페르소나를 주면 말투 규칙이 영어에 맞지 않고, 응답이 축약형을
# 안 써서(It is / do not) 딱딱해진다. 일본어와 같은 방식으로 영어 원본을 따로 둔다.
def test_english_persona_has_no_korean_or_kana():
    import re

    sp = prompts.system_prompt("en")
    assert not re.search(r"[가-힣]", sp), "영어 프롬프트에 한글이 남아 있다"
    assert not re.search(r"[぀-ヿ]", sp), "영어 프롬프트에 가나가 남아 있다"


def test_english_persona_is_used_for_unsupported_languages():
    """미지원 언어도 영어 갈래로 온다 — 한국어 페르소나로 떨어지면 안 된다."""
    for lang in ("zh-Hant-TW", "th", "es-ES"):
        assert prompts.system_prompt(lang) == prompts.system_prompt("en")


# --- 일기 프롬프트도 언어별 원본 ---
#
# 대화만 고치고 일기를 두면 반쪽이다. 일기는 이 제품의 핵심이고 유저가 매일 읽는 글이다.
# 한국어 페르소나에 언어 규칙만 덧붙이면 머리말을 "날씨:"로 쓰라는 지시와
# "Weather:"로 쓰라는 지시가 한 프롬프트 안에서 부딪힌다.
def test_diary_persona_has_no_other_language():
    import re

    for lang, forbidden in [("en", r"[가-힣぀-ヿ]"), ("ja", r"[가-힣]")]:
        dp = diary_prompts.diary_prompt(lang, "Alex")
        assert not re.search(forbidden, dp), f"{lang} 일기 프롬프트에 다른 언어 글자가 있다"


def test_diary_weather_header_is_not_contradictory():
    """머리말을 두 가지로 지시하면 안 된다. parse()는 값으로 인식하지만 지시는 하나여야 한다."""
    for lang in ("en", "ja", "zh-Hant-TW"):
        dp = diary_prompts.diary_prompt(lang, "Alex")
        assert "Weather:" in dp
        assert "날씨:" not in dp, f"{lang} 일기 프롬프트가 머리말을 두 가지로 지시한다"
    ko = diary_prompts.diary_prompt("ko", "서준")
    assert "날씨:" in ko and "Weather:" not in ko


def test_diary_never_calls_the_person_user():
    """'사용자'가 일기에 나오면 몰입이 깨진다. 세 언어 모두 금지 문구가 있어야 한다."""
    assert "'사용자'라는 말은 절대 쓰지 마." in diary_prompts.diary_prompt("ko", "서준")
    assert 'Never use the word "user".' in diary_prompts.diary_prompt("en", "Alex")
    assert "\u30e6\u30fc\u30b6\u30fc" in diary_prompts.diary_prompt("ja", "Alex")


def test_no_hotline_guidance_in_any_language():
    """기관 안내 금지가 규칙인데 페르소나가 거꾸로 번호를 예시로 들면 안 된다."""
    import re

    for lang in ("ko", "ja", "en"):
        sp = prompts.system_prompt(lang)
        assert not re.search(r"\b1(09|39|577)[-\s]?\d{3,4}\b", sp), (
            f"{lang} 페르소나에 상담전화 번호가 들어 있다"
        )
