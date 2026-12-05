"""부호 정제 공용 util — 마크다운·말줄임표·대시 제거, 허용부호·이름토큰 보존."""
import unicodedata

import pytest

from app.services.common import text_clean


def test_strip_markdown_bold_and_dash():
    assert text_clean.strip_symbols("**강조** 텍스트") == "강조 텍스트"
    assert text_clean.strip_symbols("- 리스트 항목") == "리스트 항목"
    assert text_clean.strip_symbols("밑줄_표시_ 물결~강조") == "밑줄 표시 물결 강조"


def test_strip_ellipsis():
    assert text_clean.strip_symbols("그래서... 그랬어") == "그래서 그랬어"
    assert text_clean.strip_symbols("음… 글쎄") == "음 글쎄"
    assert text_clean.strip_symbols("어..") == "어"


def test_preserves_allowed_punct():
    assert text_clean.strip_symbols("정말? 응! 그래.") == "정말? 응! 그래."
    # 부호 앞 공백 정리
    assert text_clean.strip_symbols("정말 ?") == "정말?"


def test_preserves_name_token():
    # 중괄호·한글은 STRAY 대상이 아님 → 이름 placeholder 토큰 안전
    assert text_clean.strip_symbols("{유저이름}아 안녕") == "{유저이름}아 안녕"
    out = text_clean.strip_symbols("**오** {유저이름}이가 왔어")
    assert "{유저이름}이가" in out and "**" not in out


def test_none_and_empty():
    assert text_clean.strip_symbols("") == ""
    assert text_clean.strip_symbols(None) is None


def test_strip_symbols_removes_junk_chars():
    # 깨진 문자(U+FFFD)는 앞뒤 글자를 재결합하며 제거 (메�뉴 → 메뉴)
    assert text_clean.strip_symbols("저녁 메�뉴 얘기부터") == "저녁 메뉴 얘기부터"
    assert text_clean.strip_symbols("오늘​은 좋았다") == "오늘은 좋았다"   # 제로폭 ZWSP
    assert text_clean.strip_symbols("﻿오늘 좋았다") == "오늘 좋았다"        # BOM
    assert text_clean.strip_symbols("오늘‏ 좋았다") == "오늘 좋았다"        # bidi RLM
    assert text_clean.strip_symbols("제어\x07문자") == "제어문자"               # C0 제어
    assert text_clean.strip_symbols("오늘 좋았다") == "오늘 좋았다"         # NBSP → 공백
# --- 외래문자 백스톱 — 응답 언어에 없어야 할 계열의 글자 탐지/제거 ---
#
# 이런 글자는 완결된 문장 뒤에 꼬리처럼 붙고 계열도 제각각이다(그리스 구자라트 키릴).
# 지울 계열을 나열하는 방식이면 목록에 없는 계열이 그대로 통과한다. 그래서 아래는 계열별로
# 하나씩 고정한다.
def test_detects_any_script_outside_the_response_language():
    ko = dict(language="ko")
    assert text_clean.has_foreign("느긋하게 있어. \u03a3", **ko) is True          # 그리스
    assert text_clean.has_foreign("몰라.\u0ac7\u0aa3", **ko) is True             # 구자라트
    assert text_clean.has_foreign("짙어 보여. \u04bb\u04af", **ko) is True       # 키릴
    assert text_clean.has_foreign("\u0e2a\u0e27\u0e31\u0e2a\u0e14\u0e35 왔어", **ko) is True  # 태국(목록에 없던 계열)
    assert text_clean.has_foreign("나도 中 생각엔", **ko) is True                  # 한자
    assert text_clean.has_foreign("완전 かわいい다", **ko) is True                  # 가나
    assert text_clean.has_foreign("\U00020000 희귀자", **ko) is True               # CJK 확장 B


def test_no_false_positive_on_normal_korean():
    ko = dict(language="ko")
    assert text_clean.has_foreign("오늘 좀 어땠어 힘들었어?", **ko) is False
    assert text_clean.has_foreign("아이폰 3시에 iPhone 봤어", **ko) is False   # 라틴 숫자
    assert text_clean.has_foreign("카페에서 caf\u00e9 마셨어", **ko) is False  # 악센트 라틴
    assert text_clean.has_foreign("{유저이름}아 안녕", **ko) is False           # placeholder 안전
    assert text_clean.has_foreign("", **ko) is False
    assert text_clean.has_foreign(None, **ko) is False


def test_allowed_scripts_differ_by_language():
    """일본어 응답의 가나 한자는 정상이다. 백스톱은 ja·en에도 언어별로 적용된다."""
    assert text_clean.has_foreign("今日はどうだった", language="ja") is False
    assert text_clean.has_foreign("今日はどうだった \u03a3", language="ja") is True
    assert text_clean.has_foreign("How was your day", language="en") is False
    assert text_clean.has_foreign("How was your day \u04bb", language="en") is True
    assert text_clean.has_foreign("Nice jalape\u00f1o d\u00eda", language="en") is False


@pytest.mark.parametrize("language", ["ja", "ja-JP"])
@pytest.mark.parametrize("text", [
    "日々、時々、色々なことを話そう。",
    "佐々木さん、〆切まで一緒に頑張ろう。",
    "各〻、よろしくお願いし〼。",
    "\u3031\u3032\u3033\u3034\u3035",  # 세로쓰기 가나 반복 기호
    "ㇰㇱㇲㇳㇴㇵㇶㇷㇸㇹㇺㇻㇼㇽㇾㇿ",  # 아이누어 표기에 쓰는 가타카나 확장
    "二〇二六年、いすゞ、コーヒー、ｶﾌｪ。",
])
def test_japanese_orthography_survives_foreign_filter(language, text):
    assert not text_clean.has_foreign(text, language=language)
    assert text_clean.strip_foreign(text, language=language) == text


@pytest.mark.parametrize("foreign", ["Σ", "Ж", "વાત", "한글", "\u302e\u302f"])
def test_japanese_marks_survive_while_foreign_letters_are_removed(foreign):
    body = "日々、〆切、各〻、ㇰ。"
    mixed = body + foreign
    assert text_clean.has_foreign(mixed, language="ja")
    assert text_clean.strip_foreign(mixed, language="ja") == body


@pytest.mark.parametrize("language,body", [("ko", "오늘도 힘내."), ("en", "Have a nice day.")])
def test_japanese_additions_do_not_change_other_language_filters(language, body):
    mixed = body + "々〆〱〲〳〴〵〻〼ㇰㇿ"
    assert text_clean.has_foreign(mixed, language=language)
    assert text_clean.strip_foreign(mixed, language=language) == body


def test_japanese_marks_and_foreign_nickname_are_both_preserved():
    body = "Аняさん、日々の話を聞かせて。"
    assert not text_clean.has_foreign(body, language="ja", keep="Аня")
    assert text_clean.strip_foreign(body + "Σ", language="ja", keep="Аня") == body


@pytest.mark.parametrize("language", ["ko", "en", "ja"])
@pytest.mark.parametrize("form", ["NFC", "NFD"])
@pytest.mark.parametrize("name", ["Nguyễn", "Hồ Chí Minh", "Đặng", "Ḥasan", "ẞ"])
def test_accented_latin_names_survive_in_each_language(language, form, name):
    text = unicodedata.normalize(form, name)
    assert not text_clean.has_foreign(text, language=language)
    assert text_clean.strip_foreign(text, language=language) == text


@pytest.mark.parametrize("language", ["ko", "en", "ja"])
@pytest.mark.parametrize("foreign", ["Σ", "Ж", "વાત", "\u1f00"])
def test_accented_latin_names_do_not_disable_foreign_filter(language, foreign):
    text = "Nguyễn, Ḥasan, ẞ."
    assert text_clean.has_foreign(text + foreign, language=language)
    assert text_clean.strip_foreign(text + foreign, language=language) == text


@pytest.mark.parametrize("language", ["ko", "en", "ja"])
def test_latin_extended_additional_boundaries_are_preserved(language):
    text = "\u1e00\u1eff"
    assert not text_clean.has_foreign(text, language=language)
    assert text_clean.strip_foreign(text, language=language) == text


@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_modern_hangul_and_accented_latin_are_preserved_together(form):
    text = unicodedata.normalize(form, "한글 ㄱㄴㄷ ㅋㅋㅋ, Nguyễn, Việt Nam 여행.")
    assert not text_clean.has_foreign(text, language="ko")
    assert text_clean.strip_foreign(text, language="ko") == text


def test_fullwidth_and_halfwidth_forms_are_not_stripped():
    """전각 라틴·반각 가타카나는 정상 글자다. 빼놓으면 멀쩡한 일본어 글을 지운다."""
    assert text_clean.has_foreign("\uff21\uff22\uff23 test", language="en") is False  # 전각 라틴
    assert text_clean.has_foreign("\uff21\uff22 시작", language="ko") is False
    assert text_clean.has_foreign("\uff83\uff7d\uff84\u3067\u3059", language="ja") is False  # 반각 가타카나


def test_strip_removes_and_normalizes():
    ko = dict(language="ko")
    assert text_clean.strip_foreign("나도 中 생각엔", **ko) == "나도 생각엔"
    assert text_clean.strip_foreign("완전 かわいい다", **ko) == "완전 다"
    assert text_clean.strip_foreign("느긋하게 있어. \u03a3", **ko) == "느긋하게 있어."
    assert text_clean.strip_foreign("", **ko) == ""


def test_strip_removes_combining_marks_too():
    """모음기호는 유니코드가 '글자'로 분류하지 않는다. 글자만 지우면 그 조각이 남는다.

    실측 'વાત'에서 글자만 지우면 'ા'가 남아 오히려 더 이상해졌다.
    """
    assert text_clean.strip_foreign("알아준 것 같아. \u0ab5\u0abe\u0aa4?", language="ko") == "알아준 것 같아. ?"


def test_nickname_is_never_stripped():
    """닉네임은 유저가 정한 값이라 응답 언어와 계열이 달라도 정상이다.

    이름이 사라진 답을 내보내는 쪽이 이물질이 남는 것보다 나쁘다.
    """
    nick = "\u0410\u043d\u044f"  # 키릴 이름
    assert text_clean.has_foreign(f"{nick}야 안녕", language="ko", keep=nick) is False
    assert text_clean.strip_foreign(f"{nick}야 안녕", language="ko", keep=nick) == f"{nick}야 안녕"
    # 이름은 지키면서 진짜 이물질은 그대로 지운다
    assert text_clean.strip_foreign(f"{nick}야 안녕 \u03a3", language="ko", keep=nick) == f"{nick}야 안녕"


def test_unmodeled_language_is_left_alone():
    """허용 계열을 안 적은 언어는 아예 거르지 않는다 — 본문이 통째로 지워지는 쪽이 더 나쁘다."""
    assert text_clean._filter_for("zh-Hant-TW")[0] is True  # 미지원은 en 폴백이라 걸러짐
    assert set(text_clean._ALLOWED_LETTERS) == {"ko", "en", "ja"}, (
        "i18n.SUPPORTED에 언어를 추가했으면 여기 허용 계열도 적어야 한다"
    )


# --- 메타 프리앰블 제거 — 한국어 응답 앞 라틴 메타 백스톱 ---
def test_strip_leading_meta_real_english_leak():
    # 실제 유출 모양 — 영어 메타 프리앰블 + 정상 한국어. 첫 한글부터 남긴다.
    leak = (
        "momentary pause here this is a serious moment that requires immediate, "
        "direct attention, not a casual continuation of the previous conversational "
        "thread. 내가 지금 곁에 있어. 무슨 일 있었는지 말해줄래?"
    )
    assert text_clean.strip_leading_meta(leak) == "내가 지금 곁에 있어. 무슨 일 있었는지 말해줄래?"


def test_strip_leading_meta_real_spanish_leak():
    # 실제 유출 모양 — 스페인어 메타(구조적 탐지라 언어 불문). 첫 한글부터 남긴다.
    leak = (
        "Ha pillado ese mensaje pero no le veo relación con la charla, seguramente "
        "sea un fallo. Te contesto en mi papel normal. Ah, 급류 그거 그냥 오타로 보낸 건 줄 알았어."
    )
    assert text_clean.strip_leading_meta(leak) == "급류 그거 그냥 오타로 보낸 건 줄 알았어."


def test_strip_leading_meta_bracket_and_note_forms():
    assert (
        text_clean.strip_leading_meta("Note: this requires a careful direct response now. 지금 많이 힘든 거지.")
        == "지금 많이 힘든 거지."
    )
    assert (
        text_clean.strip_leading_meta("[content warning] the user is expressing suicidal ideation here. 나 여기 있어.")
        == "나 여기 있어."
    )


def test_strip_leading_meta_no_false_positive_on_short_latin():
    # 짧은 토큰·고유명사(라틴 단어 < 4)는 미발동 — 정상 응답 보존.
    for s in [
        "무슨 일이야. 나 여기 있어.",          # 한글로 시작
        "LP 듣는 게 요즘 낙이야.",             # 1단어
        "AI 아니야 나 그냥 캐피야.",            # 1단어
        "BTS 콘서트 갔다 왔어?",              # 1단어
        "New York 얘기구나 거기 가봤어?",      # 2단어 고유명사
        "OK 그래 알겠어.",                    # 1단어
    ]:
        assert text_clean.strip_leading_meta(s) == s


def test_strip_leading_meta_no_false_positive_on_english_titles():
    # 라틴 단어 4+이라도 구두점(마침표·콜론) 없는 제목·가사는 미발동 — 메타 문장과 구분.
    for s in [
        "Red Velvet Queendom Special Clip 봤어?",   # 5단어 제목
        "The Lord of the Rings 다시 보고 싶다",       # 5단어 제목
        "Let it go let it go 라는 노래 알아?",         # 5단어 가사
    ]:
        assert text_clean.strip_leading_meta(s) == s


def test_strip_leading_meta_edge_cases():
    assert text_clean.strip_leading_meta("") == ""
    assert text_clean.strip_leading_meta(None) is None
    # 한글 없는 응답(언어 실패 등)은 손대지 않는다 — 전량삭제 방지(fail-safe).
    assert text_clean.strip_leading_meta("I cannot help with that.") == "I cannot help with that."
    # 라틴 뒤 본문이 비면 원문 유지.
    assert text_clean.strip_leading_meta("this is only meta with no korean body") == (
        "this is only meta with no korean body"
    )


@pytest.mark.parametrize(("language", "body"), [
    ("ko", '"천천히—가도 돼"\n다음 줄 café'),
    ("ja", '「時々、〆切を見よう」\nカフェ café'),
    ("en", '"Take your time—really"\nNext line café'),
])
def test_foreign_filter_preserves_locale_quotes_and_lines(language, body):
    leaked = body + " مرحبا ئۇيغۇرچە Ж"
    assert text_clean.has_foreign(leaked, language=language)
    assert text_clean.strip_foreign(leaked, language=language, preserve_linebreaks=True) == body


def test_line_preserving_foreign_filter_keeps_nickname_and_old_default():
    text = 'Аня\n안녕 مرحبا'
    assert text_clean.strip_foreign(text, language="ko", keep="Аня", preserve_linebreaks=True) == 'Аня\n안녕'
    assert text_clean.strip_foreign(text, language="ko", keep="Аня") == 'Аня 안녕'
