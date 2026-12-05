"""광고 API — 세션 발급(인증) + SSV 웹훅(공개, 서명검증 후 자동 지급)."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.db import get_session
from app.core.security import get_current_user
from app.schemas.ads import AdSsvResponse, RewardAdSessionResponse
from app.services.wallet import ads, ads_ssv
from app.services.horoscope import fortune_ads

router = APIRouter(tags=["ads"])
_log = logging.getLogger("moly-backend")


@router.post("/reward-ad-sessions", response_model=RewardAdSessionResponse)
async def create_reward_ad_session(
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> dict[str, Any]:
    """광고 시청 전 세션 발급 — 오늘 한도 확인 후 SSV에 실을 값 반환. 초과 = 429."""
    return await ads.create_session(session, user_id)


@router.get("/webhooks/ad-ssv", response_model=AdSsvResponse)
async def ad_ssv(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> dict[str, str]:
    """AdMob 리워드 SSV 콜백(서버-서버). 인증 = 서명. 검증 후 세션으로 자동 +20 지급.

    서명 통과 후에는 항상 200 — 비-200이면 Google이 1초 간격 5회 재전송하는데 중복·한도 등
    영구 조건엔 무의미. 처리 결과는 body `result`로 구분(운영·테스트용, Google은 무시).
    """
    try:
        raw_query = request.scope.get("query_string", b"").decode("ascii")
    except UnicodeDecodeError:
        _log.info("AdMob SSV rejected: non_ascii_query")
        raise errors.ad_verify_failed() from None
    verified = await ads_ssv.verify_and_parse(raw_query)
    if verified is None:
        _log.info("AdMob SSV rejected: invalid_signature_or_envelope")
        raise errors.ad_verify_failed()
    reward_session_id = verified.get("custom_data")
    transaction_id = verified.get("transaction_id")
    # AdMob 콘솔의 콜백 URL 확인 요청은 실제 보상 콜백과 달리 선택 매개변수를
    # 생략할 수 있다. Google 서명이 유효한 요청만 200으로 종결하되, 세션/거래가
    # 없으면 어떤 보상도 지급하지 않는다. 실제 콜백은 아래 처리 경로에서 두 값을
    # 모두 사용하므로 누락된 요청이 보상으로 이어질 수 없다.
    if not (reward_session_id and transaction_id):
        _log.info("AdMob SSV result: kind=unknown result=invalid_session")
        return {"status": "ok", "result": "invalid_session"}
    if reward_session_id.startswith("fortune:"):
        kind = "fortune"
        result = await fortune_ads.verify_from_ssv(
            session,
            custom_data=reward_session_id,
            transaction_id=transaction_id,
            signed_user_id=verified.get("user_id"),
            ad_unit=verified.get("ad_unit"),
            reward_item=verified.get("reward_item"),
            reward_amount=verified.get("reward_amount"),
        )
    else:
        kind = "hay"
        # 기존 UUID custom_data는 건초 보상 경로로 그대로 전달한다.
        result = await ads.grant_from_ssv(
            session,
            reward_session_id,
            transaction_id,
            signed_user_id=verified.get("user_id"),
            ad_unit=verified.get("ad_unit"),
            reward_item=verified.get("reward_item"),
            reward_amount=verified.get("reward_amount"),
        )
    # Google은 응답 body를 무시한다. 거절 이유도 남겨 수신 실패와 계약 불일치를 구분한다.
    # 사용자/세션/거래 식별자 및 원본 쿼리·서명은 기록하지 않는다.
    _log.info(
        "AdMob SSV result: kind=%s result=%s ad_unit=%r reward_item=%r reward_amount=%r",
        kind, result, verified.get("ad_unit"), verified.get("reward_item"),
        verified.get("reward_amount"),
    )
    return {"status": "ok", "result": result}
