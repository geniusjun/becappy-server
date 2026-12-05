"""일기 생성 프롬프트 — 코드가 단일 소스."""
from __future__ import annotations

from app.services.common import i18n
from app.services.conversation.greetings import copula

_WEATHERS = ("sunny", "cloudy", "rainy", "windy")

# 공개본: 실제 문구/목록은 생략했다.
_DIARY_PERSONA = """[공개본에서는 프롬프트 본문을 생략함: 일기 작성 페르소나(ko)]

출력 형식(반드시 지켜):
첫 줄: `날씨: <sunny|cloudy|rainy|windy 중 하나>`
둘째 줄부터: 일기 본문."""


# 영어 일기 페르소나 — 한국어를 번역하지 않고 영어로 쓴다(대화 페르소나와 같은 방식).
# 날씨 머리말은 영어 그대로 둔다. `parse()`가 값(enum)으로 인식하고, 한국어 페르소나를
# 같이 쓰면 "날씨:"와 "Weather:"를 동시에 지시해 서로 모순된다.
# 공개본: 실제 문구/목록은 생략했다.
_DIARY_PERSONA_EN = """[Prompt body omitted in the public copy: diary persona (en)]

Output format (follow exactly):
First line: `Weather: <one of sunny|cloudy|rainy|windy>`
From the second line: the diary body."""


# 일본어 일기 페르소나 — 대화 페르소나(CAPI_PERSONA_JA)와 같이 네이티브로 쓴다.
# 날씨 머리말만 영어 그대로다(parse가 값으로 인식).
# 공개본: 실제 문구/목록은 생략했다.
_DIARY_PERSONA_JA = """[公開版ではプロンプト本文を省略: 日記のペルソナ(ja)]

出力形式(必ず守る):
一行目: `Weather: <sunny|cloudy|rainy|windy のひとつ>`
二行目から: 日記の本文。"""


def diary_prompt(language: str, nickname: str | None = None) -> str:
    """페르소나 + 상대 호칭 + 언어 고정.

    닉네임을 안 넘기면 일기가 상대를 '사용자'라고 부른다(대화록 화자 라벨이 그대로 새어 나옴).
    친구가 쓰는 일기에 '사용자'가 등장하면 몰입이 깨지므로 호칭을 명시한다.
    """
    # 콘텐츠 언어는 ko·en·ja뿐 — 그 밖은 영어([[prompts.system_prompt]]와 같은 규칙).
    # 페르소나·호칭·언어 규칙을 **한 언어로 묶어서** 고른다. 한국어 페르소나에 언어 규칙만
    # 영어로 덧붙이면 머리말을 "날씨:"로 쓰라는 지시와 "Weather:"로 쓰라는 지시가 한
    # 프롬프트 안에서 부딪힌다.
    lang = i18n.resolve(language)
    if lang == "ja":
        persona = _DIARY_PERSONA_JA
        who = (
            f"[相手]\n日記に書くその人の名前は{nickname}。日記でも名前で呼ぶ。"
            if nickname
            else "[相手]\nまだ名前を知らない。「あの人」みたいに自然に呼ぶ。"
        )
        no_user = "「ユーザー」という言葉は絶対に使わない。"
        lang_rule = (
            "日記はすべて自然な日本語で書く。漢字・ひらがな・カタカナを使い、"
            "ハングルや他の言語の文字は混ぜない。"
        )
    elif lang == "en":
        persona = _DIARY_PERSONA_EN
        who = (
            f"[The person]\nThe person you're writing about is {nickname}. "
            "Call them by name in the diary too."
            if nickname
            else "[The person]\nYou don't know their name yet. "
            "Call them something natural like them or that person."
        )
        no_user = 'Never use the word "user".'
        lang_rule = (
            "Write the diary entirely and naturally in English. "
            "Don't mix in Korean or Japanese or Chinese characters or any other script."
        )
    else:
        persona = _DIARY_PERSONA
        who = (
            f"[상대]\n일기에 쓰는 그 사람 이름은 {copula(nickname)}. 일기에서도 이름으로 불러."
            if nickname
            else "[상대]\n아직 이름을 몰라. '걔'나 '그 사람'처럼 자연스럽게 불러."
        )
        no_user = "'사용자'라는 말은 절대 쓰지 마."
        lang_rule = "반드시 한국어로 써. 한자나 다른 나라 문자를 한 글자도 섞지 마."
    return f"{persona}\n\n{who}\n{no_user}\n\n{lang_rule}"


def parse(text: str) -> tuple[str, str]:
    """'날씨: x' 헤더 + 본문 파싱. 실패 시 (cloudy, 원문).

    라벨은 언어별로 달라질 수 있어(ko '날씨:' / en 'Weather:' / 모델이 현지화한 '天気:' 등)
    값 기준으로 판정한다 — 첫 줄 값이 날씨 enum이면 라벨 언어 불문 헤더로 보고 본문에서 제거.
    알려진 라벨(날씨/weather)이면 값이 이상해도 헤더 줄은 제거해 본문 오염을 막는다.
    """
    weather = "cloudy"
    body = text.strip()
    lines = body.splitlines()
    if lines and ":" in lines[0]:
        label, value = lines[0].split(":", 1)
        v = value.strip().lower()
        if v in _WEATHERS:  # 값이 날씨 enum → 현지화 라벨이어도 헤더로 인식
            weather = v
            body = "\n".join(lines[1:]).strip()
        elif label.strip().lower() in ("날씨", "weather"):  # 알려진 라벨 → 헤더 줄 제거(cloudy 유지)
            body = "\n".join(lines[1:]).strip()
    return weather, body


# 검사 입력에 붙는 라벨. 검사 대상 글과 같은 언어여야 모델이 구획을 제대로 읽는다.
SELF_CHECK_LABELS = {
    "ko": ("[대화]", "[일기]"),
    "en": ("[Conversation]", "[Diary]"),
    "ja": ("[会話]", "[日記]"),
}


def self_check_labels(language: str | None) -> tuple[str, str]:
    return SELF_CHECK_LABELS[i18n.resolve(language)]


# 공개본: 실제 문구/목록은 생략했다.
_SELF_CHECK_EN = (
    "[Prompt body omitted in the public copy: diary fact check (en)]\n"
    "\n"
    "Write only OK or NO on the first line. Do not explain."
)

# 공개본: 실제 문구/목록은 생략했다.
_SELF_CHECK_JA = (
    "[公開版ではプロンプト本文を省略: 日記の事実確認(ja)]\n"
    "\n"
    "一行目にOKかNOだけ書く。説明はしない。"
)


def self_check_prompt(language: str | None = None) -> str:
    """환각 검사(utility 모델) — '지어낸 사실'을 좁게 정의한다.

    일기는 캐피의 주관적 감상이라, 문자 그대로 대조하면 감상·해석까지 환각으로 잡힌다.
    그래서 검증 대상을 '검증 가능한 구체적 사실'로 한정한다.

    검사 지시도 검사 대상과 같은 언어로 쓴다. 영어 일기를 한국어 지시로 검사하면 판정이
    흔들린다. 언어를 안 넘기면 한국어다(기존 호출자 보호).
    """
    lang = i18n.resolve(language) if language is not None else "ko"
    if lang == "en":
        return _SELF_CHECK_EN
    if lang == "ja":
        return _SELF_CHECK_JA
    # 공개본: 실제 문구/목록은 생략했다.
    return (
        "[공개본에서는 프롬프트 본문을 생략함: 일기 사실 검증(ko)]\n"
        "\n"
        "첫 줄에 OK 또는 NO만 써. 설명하지 마."
    )
