"""모르는 kid의 JWKS 재조회 제한. 인증 서버는 PyJWKClient.fetch_data 자리에서 흉내 낸다."""
from __future__ import annotations

import threading
import time

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt import PyJWKClient
from jwt.algorithms import ECAlgorithm

from app.core import security

_ISS = "https://auth.example.test/auth/v1"
_URL = f"{_ISS}/.well-known/jwks.json"


def _key(kid):
    private = ec.generate_private_key(ec.SECP256R1())
    public = ECAlgorithm.to_jwk(private.public_key(), as_dict=True) | {"kid": kid, "use": "sig", "alg": "ES256"}
    return private, public


def _token(private, kid, sub="11111111-1111-1111-1111-111111111111"):
    return jwt.encode({"sub": sub, "aud": "authenticated", "exp": int(time.time()) + 600, "iss": _ISS},
                      private, algorithm="ES256", headers={"kid": kid})


class _AuthServer:
    def __init__(self, *keys):
        self.keys = list(keys)
        self.calls = 0
        self.lock = threading.Lock()

    def fetch(self, client):
        with self.lock:
            self.calls += 1
        time.sleep(0.01)  # 동시 요청이 실제로 겹치게 한다
        return {"keys": list(self.keys)}


@pytest.fixture
def server(monkeypatch):
    old_private, old_public = _key("old")
    auth = _AuthServer(old_public)
    monkeypatch.setattr(PyJWKClient, "fetch_data", lambda client: auth.fetch(client))
    monkeypatch.setattr(security.settings, "supabase_jwks_url", _URL)
    monkeypatch.setattr(security.settings, "supabase_url", "")
    monkeypatch.setattr(security.settings, "jwks_min_refetch_s", 30.0)
    monkeypatch.setattr(security, "_jwks_client", None)
    clock = [1000.0]
    monkeypatch.setattr(security.time, "monotonic", lambda: clock[0])
    auth.old_private = old_private
    auth.clock = clock
    return auth


def _verify(token):
    """None = 거절(401), "unavailable" = 키 확인 불가(503)."""
    try:
        return security._verify_sync(token)
    except security.JWKSUnavailable:
        return "unavailable"


def test_unknown_kid_flood_fetches_jwks_at_most_once_per_interval(server):
    assert _verify(_token(server.old_private, "old")) is not None
    assert server.calls == 1
    forged, _ = _key("unknown")
    server.clock[0] += 1
    for _ in range(50):
        # 간격 안: 마지막 조회가 성공한 키 묶음에 없으므로 거절한다.
        assert _verify(_token(forged, "unknown")) is None
    assert server.calls == 1
    server.clock[0] += 31
    # 간격 밖: 새로 받은 키 묶음에도 없으면 거절한다.
    assert _verify(_token(forged, "unknown")) is None
    assert server.calls == 2


def test_concurrent_unknown_kids_share_one_fetch(server):
    server.clock[0] += 31  # 간격 밖에서 동시에 몰린 요청
    forged, _ = _key("unknown")
    tokens = [_token(forged, "unknown") for _ in range(16)]
    results = []
    threads = [threading.Thread(target=lambda t=t: results.append(_verify(t))) for t in tokens]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert len(results) == 16 and set(results) <= {None, "unavailable"}
    assert server.calls == 1


def test_rotated_key_is_rejected_inside_the_interval_and_accepted_after(server):
    assert _verify(_token(server.old_private, "old")) is not None
    new_private, new_public = _key("new")
    server.keys.append(new_public)  # 인증 서버가 새 서명 키를 올렸다
    fresh = _token(new_private, "new")
    server.clock[0] += 1
    assert _verify(fresh) is None
    assert server.calls == 1
    server.clock[0] += 31
    assert _verify(fresh) == "11111111-1111-1111-1111-111111111111"
    assert server.calls == 2
    # 받은 새 키는 캐시에 남아 이후 요청은 다시 조회하지 않는다.
    assert _verify(_token(new_private, "new")) is not None
    assert server.calls == 2


def test_failed_first_fetch_is_retryable_and_retried_after_a_short_pause(monkeypatch, server):
    def down(client):
        server.calls += 1
        raise jwt.exceptions.PyJWKClientConnectionError("down")

    monkeypatch.setattr(PyJWKClient, "fetch_data", down)
    token = _token(server.old_private, "old")
    for _ in range(20):
        assert _verify(token) == "unavailable"
    assert server.calls == 1
    server.clock[0] += security._FIRST_FETCH_RETRY_SECONDS
    assert _verify(token) == "unavailable"
    assert server.calls == 2


def test_unknown_kid_after_a_failed_refetch_is_retryable(monkeypatch, server):
    assert _verify(_token(server.old_private, "old")) is not None
    forged, _ = _key("unknown")

    def down(client):
        server.calls += 1
        raise jwt.exceptions.PyJWKClientConnectionError("down")

    monkeypatch.setattr(PyJWKClient, "fetch_data", down)
    server.clock[0] += 31
    # 간격 밖 재조회가 실패하면 kid가 정말 없는지 모른다.
    assert _verify(_token(forged, "unknown")) == "unavailable"
    assert server.calls == 2
    server.clock[0] += 1
    # 간격 안이어도 마지막 조회가 실패했으므로 재시도 가능한 응답이다.
    assert _verify(_token(forged, "unknown")) == "unavailable"
    assert server.calls == 2


def test_bad_signature_and_expired_tokens_are_still_rejected(server):
    assert _verify(_token(server.old_private, "old")) is not None
    other, _ = _key("old")  # 아는 kid, 다른 키로 서명
    assert _verify(_token(other, "old")) is None
    expired = jwt.encode({"sub": "x", "aud": "authenticated", "exp": int(time.time()) - 3600, "iss": _ISS},
                         server.old_private, algorithm="ES256", headers={"kid": "old"})
    assert _verify(expired) is None


async def test_unavailable_keys_answer_503_not_401(monkeypatch):
    from fastapi.security import HTTPAuthorizationCredentials

    from app.core.errors import AppError

    def unavailable(token):
        raise security.JWKSUnavailable

    monkeypatch.setattr(security, "_verify_sync", unavailable)
    with pytest.raises(AppError) as caught:
        await security.get_current_user(HTTPAuthorizationCredentials(scheme="Bearer", credentials="t"))
    assert caught.value.http_status == 503
    assert caught.value.details == {"retryable": True}


@pytest.mark.parametrize(("supabase_url", "jwks_url", "issuer"), [
    ("https://p.example.test", "", "https://p.example.test/auth/v1"),
    ("https://p.example.test/", "", "https://p.example.test/auth/v1"),
    ("", _URL, _ISS),
    ("", "https://keys.example.test/jwks.json", None),
])
def test_issuer_comes_from_either_url(monkeypatch, supabase_url, jwks_url, issuer):
    monkeypatch.setattr(security.settings, "supabase_url", supabase_url)
    monkeypatch.setattr(security.settings, "supabase_jwks_url", jwks_url)
    assert security._issuer() == issuer


def test_jwks_url_ignores_trailing_slash_on_supabase_url(monkeypatch):
    monkeypatch.setattr(security.settings, "supabase_url", "https://p.example.test/")
    monkeypatch.setattr(security.settings, "supabase_jwks_url", "")
    assert security._jwks_url() == "https://p.example.test/auth/v1/.well-known/jwks.json"


def test_token_from_another_issuer_is_rejected_with_only_a_jwks_url(server):
    private = server.old_private
    claims = {"sub": "x", "aud": "authenticated", "exp": int(time.time()) + 600}
    good = jwt.encode(claims | {"iss": _ISS}, private,
                      algorithm="ES256", headers={"kid": "old"})
    bad = jwt.encode(claims | {"iss": "https://evil.example.test/auth/v1"}, private,
                     algorithm="ES256", headers={"kid": "old"})
    assert _verify(good) == "x"
    assert _verify(bad) is None


def test_client_uses_short_timeout_and_configured_interval(server):
    client = security._get_client()
    assert isinstance(client, security._ThrottledJWKClient)
    assert client.timeout == security._JWKS_TIMEOUT_SECONDS <= 5
    assert client._min_refetch_s == 30.0
