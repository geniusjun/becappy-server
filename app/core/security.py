"""Supabase JWT 검증 — 로컬 JWKS(비대칭 서명) 검증.

요청당 네트워크 호출 없이 JWKS 공개키로 서명을 로컬 검증한다.
키는 최초 1회 페치 후 캐시(PyJWKClient). 모르는 kid의 재조회는 최소 간격과 락 하나로 묶는다.
사용자 API는 Bearer 필요(헬스체크·웹훅 제외). 서명·만료·형식 오류 = 401.
키 묶음을 지금 확인할 수 없는 경우(JWKS 조회 실패, 받아 둔 키 묶음 없음) = 503(재시도 가능).
마지막 조회가 성공해 키 묶음이 있으면 재조회 간격 안의 모르는 kid는 401이다.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from typing import Any

import jwt
from fastapi import Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jwt import PyJWKClient
from jwt.exceptions import PyJWKClientConnectionError, PyJWKClientError

from app.config import settings
from app.core.errors import auth_unavailable, unauthorized

_log = logging.getLogger("moly-backend")

# Swagger UI "Authorize" 버튼용 Bearer 스킴. auto_error=False → 미/오류 토큰은
# 우리 표준 401 봉투(unauthorized)로 처리(프론트 계약 유지, 403 기본동작 회피).
_bearer_scheme = HTTPBearer(auto_error=False, description="Supabase access token (Bearer)")

# Supabase JWT: aud="authenticated", 비대칭 알고리즘(ES256/RS256).
_ALGORITHMS = ["ES256", "RS256"]
_AUDIENCE = "authenticated"
# 클럭 스큐 허용(초) — 서버-클라 시계 차로 갓 발급된 토큰의 iat/nbf가 "미래"로 보이거나
# exp가 경계에서 조기 만료되는 것을 방지(표준 관행). 실측 스큐는 수 초 수준.
_LEEWAY_SECONDS = 60
# JWKS 한 번 조회의 상한(초). 검증은 스레드에서 돌므로 느린 응답이 스레드 풀을 오래 묶지 않게 한다.
_JWKS_TIMEOUT_SECONDS = 5
# 키 묶음을 한 번도 받지 못한 상태에서 실패한 조회는 이 간격(초)만 두고 다시 시도한다.
_FIRST_FETCH_RETRY_SECONDS = 1.0

_jwks_client: PyJWKClient | None = None


class JWKSUnavailable(Exception):
    """키 묶음을 지금 확인할 수 없어 토큰의 유효 여부를 판단하지 못함."""


class _ThrottledJWKClient(PyJWKClient):
    """JWKS 조회를 락 하나로 합치고, 마지막 조회 뒤 min_refetch_s 안에는 다시 받지 않는다.

    PyJWKClient는 캐시에 없는 kid를 받을 때마다 JWKS를 새로 받는다. 모르는 kid 토큰을 쏟아부어도
    인증 서버로 나가는 호출은 간격당 한 번이다. 간격 안에서 kid를 찾지 못하면 마지막 조회가 성공해
    받아 둔 키 묶음에 없는 것이므로 거절한다. 마지막 조회가 실패했거나 키 묶음을 한 번도 받지
    못했으면 kid가 정말 없는지 모르는 것이므로 PyJWKClientConnectionError로 올린다. 받아 둔 키
    묶음이 아직 없으면 간격은 _FIRST_FETCH_RETRY_SECONDS다.
    """

    def __init__(self, uri: str, *, min_refetch_s: float, **kwargs: Any) -> None:
        super().__init__(uri, **kwargs)
        self._min_refetch_s = min_refetch_s
        self._fetch_lock = threading.Lock()
        self._last_attempt: float | None = None
        self._last_data: Any = None
        self._last_ok = False  # 마지막 조회가 성공했는지

    def fetch_data(self) -> Any:
        with self._fetch_lock:
            now = time.monotonic()
            wait_s = self._min_refetch_s if self._last_data is not None else _FIRST_FETCH_RETRY_SECONDS
            if self._last_attempt is not None and now - self._last_attempt < wait_s:
                if self._last_data is None:
                    raise PyJWKClientConnectionError("JWKS 재조회 간격 안, 받아 둔 키 묶음 없음")
                return self._last_data
            self._last_attempt = now
            try:
                self._last_data = super().fetch_data()
            except Exception:
                self._last_ok = False
                raise
            self._last_ok = True
            return self._last_data

    def get_signing_key(self, kid: str) -> Any:
        try:
            return super().get_signing_key(kid)
        except PyJWKClientConnectionError:
            raise
        except PyJWKClientError:
            if not self._last_ok:
                # 마지막 조회가 실패해 kid가 정말 없는지 확인하지 못했다.
                raise PyJWKClientConnectionError("JWKS 확인 실패 상태, kid 미확인") from None
            raise


def _jwks_url() -> str:
    if settings.supabase_jwks_url:
        return settings.supabase_jwks_url
    if settings.supabase_url:
        return f"{settings.supabase_url.rstrip('/')}/auth/v1/.well-known/jwks.json"
    return ""


def _issuer() -> str | None:
    """Supabase iss = "<url>/auth/v1". SUPABASE_URL이 없으면 표준 JWKS 주소에서 유도한다."""
    if settings.supabase_url:
        return f"{settings.supabase_url.rstrip('/')}/auth/v1"
    jwks_path = "/.well-known/jwks.json"
    if settings.supabase_jwks_url.endswith("/auth/v1" + jwks_path):
        return settings.supabase_jwks_url[: -len(jwks_path)]
    return None


def _get_client() -> PyJWKClient | None:
    global _jwks_client
    if _jwks_client is None:
        url = _jwks_url()
        if not url:
            return None
        _jwks_client = _ThrottledJWKClient(
            url, cache_keys=True, timeout=_JWKS_TIMEOUT_SECONDS,
            min_refetch_s=settings.jwks_min_refetch_s,
        )
    return _jwks_client


def _verify_sync(token: str) -> str | None:
    """유효하면 sub, 거절할 토큰이면 None. 키 묶음을 확인할 수 없으면 JWKSUnavailable."""
    client = _get_client()
    if client is None:
        _log.warning("SUPABASE_JWKS_URL/URL 미설정 — 토큰 검증 불가")
        return None
    # iss 검증(심층방어) — 유도할 수 있을 때만.
    issuer = _issuer()
    try:
        signing_key = client.get_signing_key_from_jwt(token)
    except PyJWKClientConnectionError as e:
        _log.warning("JWKS 확인 불가: %r", e)
        raise JWKSUnavailable from None
    except Exception as e:  # noqa: BLE001  # 형식 오류·키 묶음에 없는 kid — 거절
        _log.info("토큰 검증 실패: %r", e)
        return None
    try:
        claims = jwt.decode(
            token,
            signing_key.key,
            algorithms=_ALGORITHMS,
            audience=_AUDIENCE,
            issuer=issuer,
            leeway=_LEEWAY_SECONDS,
            options={"require": ["sub", "exp"]},
        )
    except Exception as e:  # noqa: BLE001  # 서명/만료/형식 오류 — 모두 거절
        _log.info("토큰 검증 실패: %r", e)
        return None
    # 익명 로그인 거부(소셜 전용) — is_anonymous 토큰 차단. 어뷰징(무한 계정·건초 파밍) 방지.
    if claims.get("is_anonymous") is True and not settings.allow_anonymous_auth:
        _log.info("익명 유저 토큰 거부(소셜 로그인 전용)")
        return None
    return claims.get("sub")


async def verify_supabase_token(token: str) -> str | None:
    """access token → user_id(sub). 무효/미설정이면 None, 키 확인 불가면 JWKSUnavailable.

    동기 검증을 스레드로 오프로드한다."""
    return await asyncio.to_thread(_verify_sync, token)


async def get_current_user(
    cred: HTTPAuthorizationCredentials | None = Security(_bearer_scheme),
) -> str:
    """FastAPI 의존성 — Bearer 토큰 검증 후 user_id 반환. 거절 = 401, 키 확인 불가 = 503.

    HTTPBearer 스킴으로 받아 Swagger에 Authorize 버튼이 노출된다. 검증 로직은 동일.
    """
    if cred is None or (cred.scheme or "").lower() != "bearer":
        raise unauthorized()
    try:
        uid = await verify_supabase_token(cred.credentials.strip())
    except JWKSUnavailable:
        raise auth_unavailable() from None
    if not uid:
        raise unauthorized()
    return uid
