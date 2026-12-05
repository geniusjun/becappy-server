"""요청 수 제한 — 프로세스 안 토큰 버킷을 인증 사용자 단위로 건다.

비용이 드는 엔드포인트(LLM 호출·외부 알림)에 `Depends(per_user(...))`로 붙인다. 상태는 프로세스
메모리에만 있어, API 프로세스가 여럿이면 제한도 프로세스마다 따로 걸린다.
"""
from __future__ import annotations

import math
import threading
import time
from collections import OrderedDict
from collections.abc import Callable

from fastapi import Depends

from app.core import errors
from app.core.security import get_current_user

# 버킷을 들고 있는 사용자 수 상한. 넘으면 가장 오래 안 쓴 사용자부터 버린다(버려진 사용자는 가득 찬 버킷으로 다시 시작).
_MAX_KEYS = 10_000


class TokenBucket:
    """capacity개까지 모았다가 period_s마다 capacity개 비율로 다시 채운다."""

    def __init__(self, capacity: int, period_s: float, *, max_keys: int = _MAX_KEYS) -> None:
        self.capacity = capacity
        self.rate = capacity / period_s
        self._max_keys = max_keys
        self._buckets: OrderedDict[str, tuple[float, float]] = OrderedDict()
        self._lock = threading.Lock()

    def allow(self, key: str, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._buckets.pop(key, (float(self.capacity), now))
            tokens = min(float(self.capacity), tokens + (now - last) * self.rate)
            allowed = tokens >= 1.0
            self._buckets[key] = (tokens - 1.0 if allowed else tokens, now)
            while len(self._buckets) > self._max_keys:
                self._buckets.popitem(last=False)
            return allowed

    def retry_after_s(self, key: str, now: float | None = None) -> int:
        """key가 다음 요청 하나를 보낼 수 있을 때까지 남은 초. 올림하고 최소 1이다."""
        now = time.monotonic() if now is None else now
        with self._lock:
            tokens, last = self._buckets.get(key, (float(self.capacity), now))
        tokens = min(float(self.capacity), tokens + (now - last) * self.rate)
        return max(1, math.ceil((1.0 - tokens) / self.rate))


def per_user(limit: Callable[[], int], period_s: float) -> Callable[..., object]:
    """인증된 사용자마다 period_s 동안 limit()회까지 허용하는 의존성. 넘으면 429 RATE_LIMITED(Retry-After 포함).

    limit은 요청마다 읽어 설정 변경을 따른다. 값이 바뀌면 버킷을 새로 만든다.
    """
    bucket: TokenBucket | None = None

    async def dependency(user_id: str = Depends(get_current_user)) -> None:
        nonlocal bucket
        capacity = limit()
        if bucket is None or bucket.capacity != capacity:
            bucket = TokenBucket(capacity, period_s)
        if not bucket.allow(user_id):
            raise errors.rate_limited(bucket.retry_after_s(user_id))

    return dependency
