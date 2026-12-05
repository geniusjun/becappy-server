"""공통 에러 규약 — 응답 envelope 형식과 비즈니스 에러 코드.

응답 형식: {"error": {"code", "message", "details"}}
HTTP: 400 형식 / 401 미인증 / 402 건초부족 / 403 플랜게이트 / 404 없음 /
      409 상태충돌 / 422 검증실패 / 429 횟수상한 / 5xx 서버.
"""
from __future__ import annotations

import logging
from typing import Any

from fastapi import FastAPI, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.services.messaging import alerts

_log = logging.getLogger("moly-backend")

# HTTPException(status) → 표준 에러 코드. 목록 밖은 HTTP_<status>.
_STATUS_TO_CODE = {
    400: "BAD_REQUEST",
    401: "UNAUTHORIZED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    422: "VALIDATION",
    429: "RATE_LIMITED",
}


class AppError(Exception):
    """비즈니스 에러 — 핸들러가 공통 envelope 형식으로 직렬화."""

    def __init__(
        self,
        code: str,
        http_status: int,
        message: str,
        details: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        self.code = code
        self.http_status = http_status
        self.message = message
        self.details = details or {}
        self.headers = headers
        super().__init__(message)


def _body(code: str, message: str, details: dict[str, Any]) -> dict[str, Any]:
    return {"error": {"code": code, "message": message, "details": details}}


async def _app_error_handler(request: Request, exc: AppError) -> JSONResponse:
    return JSONResponse(
        status_code=exc.http_status,
        content=jsonable_encoder(_body(exc.code, exc.message, exc.details)),
        headers=exc.headers,
    )


async def _validation_error_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # 제출값(input)·ctx는 응답에 반향하지 않음 — loc/type/msg만(민감입력 유출·반향 방지).
    safe = [
        {"loc": e.get("loc"), "type": e.get("type"), "msg": e.get("msg")}
        for e in exc.errors()
    ]
    return JSONResponse(
        status_code=422,
        content=jsonable_encoder(
            _body("VALIDATION", "요청 형식이 올바르지 않습니다.", {"errors": safe})
        ),
    )


async def _http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """FastAPI/Starlette가 던지는 HTTPException(401·404 등)도 표준 형식으로 통일."""
    code = _STATUS_TO_CODE.get(exc.status_code, f"HTTP_{exc.status_code}")
    message = exc.detail if isinstance(exc.detail, str) else "요청을 처리할 수 없어요."
    return JSONResponse(
        status_code=exc.status_code,
        content=jsonable_encoder(_body(code, message, {})),
    )


async def _unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    """미처리 예외 → 500 INTERNAL(내부 상세 미노출). 서버 로그엔 스택 남김, 경보 채널엔 종류만."""
    _log.exception("unhandled error: %r", exc)
    alerts.unhandled(request, exc)
    return JSONResponse(
        status_code=500,
        content=_body("INTERNAL", "일시적인 오류가 발생했어요. 잠시 후 다시 시도해 주세요.", {}),
    )


async def _content_crypto_error_handler(request: Request, exc) -> JSONResponse:
    # Decryption failures must not echo data or trigger plaintext/cursor fallbacks.
    _log.error("conversation storage unavailable code=%s", exc.code)
    return JSONResponse(status_code=503, content=_body(
        "CHAT_STORAGE_UNAVAILABLE", "대화 기록을 잠시 불러올 수 없어요. 잠시 후 다시 시도해 주세요.", {}))


def register_error_handlers(app: FastAPI) -> None:
    from app.core.content_crypto import ContentCryptoError
    app.add_exception_handler(ContentCryptoError, _content_crypto_error_handler)
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_exception_handler)
    app.add_exception_handler(Exception, _unhandled_exception_handler)


# --- 비즈니스 에러 팩토리 (모듈에서 raise 해서 사용) ---
def unauthorized(message: str = "다시 로그인해 주세요.") -> AppError:
    return AppError("UNAUTHORIZED", 401, message)


def auth_unavailable() -> AppError:
    """인증 키 묶음을 지금 확인할 수 없음. 토큰이 틀렸다는 뜻이 아니라 앱은 같은 토큰으로 다시 보낸다."""
    return AppError(
        "AUTH_UNAVAILABLE", 503, "로그인 확인이 잠깐 어려워요. 잠시 후 다시 시도해 주세요.",
        {"retryable": True},
    )


def forbidden(message: str = "접근 권한이 없어요.") -> AppError:
    return AppError("FORBIDDEN", 403, message)


def daily_limit_reached() -> AppError:
    return AppError("DAILY_LIMIT_REACHED", 403, "오늘의 대화 한도를 모두 사용했어요.")


def insufficient_hay(required: int, balance: int) -> AppError:
    return AppError(
        "INSUFFICIENT_HAY", 402, "건초가 부족합니다.", {"required": required, "balance": balance}
    )


def already_claimed() -> AppError:
    return AppError("ALREADY_CLAIMED", 409, "이미 수령했어요.")


def already_owned() -> AppError:
    return AppError("ALREADY_OWNED", 409, "이미 보유 중이에요.")


def routine_goal_not_met() -> AppError:
    return AppError("ROUTINE_GOAL_NOT_MET", 422, "루틴 2개를 아직 다 완료하지 않았어요.")


def mood_not_recorded() -> AppError:
    return AppError("MOOD_NOT_RECORDED", 422, "오늘의 감정을 아직 기록하지 않았어요.")


def ad_limit_reached() -> AppError:
    return AppError("AD_LIMIT_REACHED", 429, "오늘 광고 시청 한도에 도달했어요.")


def ad_verify_failed() -> AppError:
    return AppError("AD_VERIFY_FAILED", 422, "광고 시청 확인에 실패했어요.")


def not_owned() -> AppError:
    return AppError("NOT_OWNED", 422, "보유하지 않은 아이템이에요.")


def ai_unavailable() -> AppError:
    """대화 LLM이 마감 안에 답하지 못함(timeout·연결·429·5xx). 저장된 게 없어 그대로 다시 보내면 된다.

    500 INTERNAL과 구분한다 — 500은 우리 버그, 이건 제공자 쪽 일시 장애라 앱이 재전송을 안내할 수 있다.
    """
    return AppError(
        "AI_UNAVAILABLE", 503, "캐피가 잠깐 대답하기 어려워요. 조금 뒤에 다시 보내 주세요.",
        {"retryable": True},
    )


def rate_limited(retry_after_s: int) -> AppError:
    """Retry-After 헤더에 다음 요청을 보낼 수 있을 때까지의 초(정수, 최소 1)를 싣는다."""
    return AppError(
        "RATE_LIMITED", 429, "요청이 너무 잦아요. 잠시 뒤에 다시 시도해 주세요.",
        headers={"Retry-After": str(max(1, retry_after_s))},
    )


def validation(message: str = "요청 형식이 올바르지 않습니다.", details: dict[str, Any] | None = None) -> AppError:
    return AppError("VALIDATION", 422, message, details)
