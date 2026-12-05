"""캐피 페르소나 — 코드가 단일 소스(외부 오버라이드 금지: 페르소나가 오염되는 경로를 막는다)."""
from __future__ import annotations

from app.services.common import i18n

# Stable locale personas. Mutable user information is appended by chat._build_system.
# 공개본: 실제 문구/목록은 생략했다.
# 위기 대응 문단 자리. crisis_guard_enabled=True면 system_prompt가 이 자리를 역할 규칙으로 바꾼다.
_CRISIS_SLOT = {
    "ko": "[공개본에서는 프롬프트 본문을 생략함: 위기 대응 문단(ko)]",
    "ja": "[公開版ではプロンプト本文を省略: 危機対応の段落(ja)]",
    "en": "[Prompt body omitted in the public copy: crisis paragraph (en)]",
}

CAPI_PERSONA = "[공개본에서는 프롬프트 본문을 생략함: 캐피 페르소나(ko)]\n" + _CRISIS_SLOT["ko"]


# 일본어 네이티브 페르소나 — 한국어를 번역하지 않고 네이티브로 작성.
# 이름 = キャピー, 1인칭 = ぼく, タメ口(반말). 일본어는 か/の 조사로 의문이 문법 표시돼
# 한국어의 물음표 강제([물음표] 섹션·코드 백스톱)는 두지 않는다. 부호는 이모지·한글만 배제,
# 일본어 자연 문장부호(。？！、)는 허용. 사진·음성 등 없는 기능 언급 금지도 포함.
# 공개본: 실제 문구/목록은 생략했다.
CAPI_PERSONA_JA = "[公開版ではプロンプト本文を省略: キャピーのペルソナ(ja)]\n" + _CRISIS_SLOT["ja"]


# English persona and native conversational examples.
# 공개본: 실제 문구/목록은 생략했다.
CAPI_PERSONA_EN = "[Prompt body omitted in the public copy: Cappy persona (en)]\n" + _CRISIS_SLOT["en"]


# 공개본: 실제 문구/목록은 생략했다.
_OUTPUT_CHECK = '[말하기 직전 확인] [공개본에서는 프롬프트 본문을 생략함: 출력 확인(ko)]'


# 비한국어(en 등) 유저용 출력 체크 — 응답 언어 외 문자·메타 유출·대화닫기 방지(한국어 체크와 분리).
# 공개본: 실제 문구/목록은 생략했다.
_OUTPUT_CHECK_OTHER = '[Before speaking] [Prompt body omitted in the public copy: output check (other)] Language: {lang}.'


# 일본어 유저용 출력 체크 — 한자·가나는 정상 일본어라 허용, 한글·타 스크립트·메타 유출만 차단.
# 공개본: 실제 문구/목록은 생략했다.
_OUTPUT_CHECK_JA = '[話す前の確認] [公開版ではプロンプト本文を省略: 出力の確認(ja)]'


def system_prompt(language: str, *, crisis_guard_enabled: bool = False) -> str:
    """페르소나 + 응답 언어 고정(profile.language로 생성). 언어별로 문자 규칙·출력 체크를 분기한다.

    ko = 한글 강제 + 한국어 출력 체크. ja = 한자·가나·라틴 허용(다른 문자 계열 배제). 그 외(en 등) = 해당
    언어로 쓰되 한글·한자·타 스크립트 배제. 페르소나와 출력 확인을 각 언어로 제공한다.
    """
    # 콘텐츠 언어는 ko·en·ja 셋뿐이다. 그 밖(zh·es·th…)은 전부 영어 갈래로 간다.
    # 원본 언어 태그를 그대로 넣으면 중국어 유저에게 중국어로 답하는데, 푸시와 서버 문구는
    # 영어로 나가므로(i18n.resolve 폴백) 한 유저가 화면마다 다른 언어를 보게 된다.
    # 페르소나·말투·검수 프롬프트도 셋만 준비돼 있어 나머지 언어는 품질을 보장할 수 없다.
    persona = CAPI_PERSONA  # 기본 = 한국어 페르소나
    if i18n.is_korean(language):
        lang_rule = (
            "[언어] 무슨 언어로 물어보든 반드시 한국어로만 답한다. "
            "한국어와 라틴 문자(악센트 포함)를 쓰고 다른 언어 문자는 섞지 마. "
            "제공된 사용자 닉네임만 원래 표기를 유지해. 인용도 이 문자 범위를 따라."
        )
        check = _OUTPUT_CHECK
    elif i18n.resolve(language) == "ja":
        # 일본어는 네이티브 페르소나(이름 キャピー·1인칭 ぼく·タメ口). 한자 필수라
        # CJK는 막지 않고 한글 등 다른 문자 계열을 배제. 물음표 강제는 두지 않음(か/の가 처리).
        persona = CAPI_PERSONA_JA
        lang_rule = (
            "[言語] どの言語で聞かれても、必ず日本語だけで答える。"
            "自然な日本語で書く。漢字・かな・ラテン文字（アクセントを含む）を使い、"
            "ハングルやそれ以外の文字体系を混ぜない。提供された相手のニックネームだけは元の表記を保つ。"
            "引用もこの文字範囲に従う。"
        )
        check = _OUTPUT_CHECK_JA
    else:
        # 영어 네이티브 페르소나. resolve를 거치므로 이 갈래의 lang은 언제나 "en"이다
        # (미지원 언어도 영어로 떨어진다). 이름은 페르소나 안에 Cappy로 박혀 있다 —
        # 한국어 페르소나를 그대로 쓰면 이름이 '캐피'로만 있어 모델이 라틴 표기를 지어낸다
        # (예: "My name is Capi."). 푸시도 Cappy로 나간다.
        persona = CAPI_PERSONA_EN
        lang_rule = (
            "[Language] No matter what language they write in, reply only in English. "
            "Use Latin letters, including accents, and avoid other scripts, including Hangul and Chinese characters. "
            "Preserve the supplied user nickname. Requested quotations follow the same script limits."
        )
        check = _OUTPUT_CHECK_OTHER.format(lang="English")
    if crisis_guard_enabled:
        from app.services.crisis.crisis_guard import base_role_rule

        slot = _CRISIS_SLOT.get(i18n.resolve(language), "")
        if slot and slot in persona:
            persona = persona.replace(slot, base_role_rule(language))
        else:
            persona = persona + "\n" + base_role_rule(language)
    return f"{persona}\n\n{lang_rule}\n\n{check}"
