"""문의 API. Bearer 인증."""
from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, Depends, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.core.db import get_session
from app.core.rate_limit import per_user
from app.core.security import get_current_user
from app.schemas.feedback import CreateFeedbackRequest
from app.services.users import feedback

router = APIRouter(tags=["feedback"])

# 문의마다 Slack 알림과(한글 밖 글자가 있으면) LLM 번역이 붙는다.
_feedback_rate = per_user(lambda: settings.rate_limit_feedback_per_hour, 3600.0)


@router.post("/feedback", status_code=status.HTTP_204_NO_CONTENT, dependencies=[Depends(_feedback_rate)])
async def create_feedback(
    req: CreateFeedbackRequest,
    background_tasks: BackgroundTasks,
    user_id: str = Depends(get_current_user),
    session: AsyncSession = Depends(get_session),
) -> None:
    nickname = await feedback.create_feedback(session, user_id, req)
    # 저장 성공 후 슬랙 알림 — 백그라운드(응답 204를 지연 안 시킴) + best-effort(URL 없거나 실패해도 무영향).
    background_tasks.add_task(
        feedback.notify_feedback,
        user_id, nickname, req.message, req.contact,
    )
