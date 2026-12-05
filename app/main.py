import asyncio
import contextlib
import logging
import time

from fastapi import FastAPI, Request

from app.api import articles
from app.api.ads import router as ads_router
from app.api.affirmation import router as affirmation_router
from app.api.attendance import router as attendance_router
from app.api.banners import router as banners_router
from app.api.bgm import router as bgm_router
from app.api.chat import router as chat_router
from app.api.daily_practice import router as daily_practice_router
from app.api.diary import router as diary_router
from app.api.economy import router as economy_router
from app.api.feedback import router as feedback_router
from app.api.fortune import router as fortune_router
from app.api.health import router as health_router
from app.api.mood import router as mood_router
from app.api.review import router as review_router
from app.api.routine import router as routine_router
from app.api.routine import templates_router as routine_templates_router
from app.api.shop import router as shop_router
from app.api.subscription import router as subscription_router
from app.api.trainings import router as trainings_router
from app.config import settings
from app.core.errors import register_error_handlers
from app.core.logging_setup import configure_logging


def create_app() -> FastAPI:
    """API 앱 팩토리. 모듈 라우터는 여기서 등록한다."""
    # 로깅을 가장 먼저 — 없으면 root에 핸들러가 없어 INFO(chat_turn_metrics 등)가 전부 버려지고
    # WARNING은 레벨·로거명 없이 찍힌다.
    configure_logging()
    # 비-local이면 RevenueCat 웹훅 인증값·LLM 키 등 운영 필수 설정을 강제(누락 시 부팅 실패).
    settings.require_production_ready()
    # Swagger/OpenAPI는 로컬과 격리된 개발 서버에서만 노출한다. dev는 실제 인증·DB를 붙인
    # 수동 대화 검증 표면이고, staging/prod/알 수 없는 환경은 계속 fail-closed다.
    _docs_enabled = settings.environment in {"local", "development"}
    # 원장 close 배치 flush — 챗 lane의 close_call이 버퍼로 가므로, API 프로세스에도
    # flusher와 **graceful shutdown flush**가 반드시 있어야 한다(consumer만 있으면 챗 close가
    # 프로세스 종료 때 유실돼 reconciler(24h)까지 unknown으로 밀린다).
    @contextlib.asynccontextmanager
    async def _lifespan(app: FastAPI):
        from app.services.conversation import chat
        from app.services.crisis import crisis_chat
        from app.services.content import training_catalog
        from app.services.quota import usage_ledger
        from app.services.content.banner_catalog import BannerCatalog
        from app.services.conversation.topic_catalog import TopicCatalog

        from app.services.conversation.chat_content_encryption import prepare_runtime
        await prepare_runtime()
        app.state.banner_catalog = None
        try:
            app.state.banner_catalog = BannerCatalog.load()
        except (OSError, ValueError) as exc:
            logging.getLogger('moly-backend').error('banner catalog unavailable: %s', type(exc).__name__)
        app.state.topic_catalog = None
        try:
            app.state.topic_catalog = TopicCatalog.load()
        except (OSError, ValueError) as exc:
            logging.getLogger('moly-backend').error('topic catalog unavailable: %s', type(exc).__name__)
        # 트레이닝 원고를 부팅 때 한 번 검증한다. 깨졌으면 로그를 남기고 빈 목록으로 둔다.
        training_catalog.current()
        # Build local SDK/collection metadata before the first reply's short
        # recall budget starts. This performs no model, DB or vector request.
        await chat.prepare_recall_clients()
        stop = asyncio.Event()
        flusher = asyncio.ensure_future(usage_ledger.run_close_flusher(stop))
        try:
            yield
        finally:
            await crisis_chat.drain_cost_tasks()
            stop.set()
            with contextlib.suppress(Exception):
                await asyncio.wait_for(flusher, timeout=10.0)

    app = FastAPI(
        title="BeCappy API",
        docs_url="/docs" if _docs_enabled else None,
        redoc_url=None,
        openapi_url="/openapi.json" if _docs_enabled else None,
        lifespan=_lifespan,
    )
    register_error_handlers(app)

    @app.middleware("http")
    async def request_clock(request: Request, call_next):  # type: ignore[no-untyped-def]
        # 인증 dependency와 DB 대기까지 포함한 절대 HTTP 예산의 시작점.
        request.state.started_monotonic = time.monotonic()
        response = await call_next(request)
        if (request.url.path in {'/banners', '/banners/resolve', '/chat/topic-entries',
                                 '/daily-affirmation', '/daily-practice'}
                or request.url.path.startswith('/daily-practice/')):
            response.headers['Cache-Control'] = 'private, no-store'
        return response
    # 공개(인증 불필요): 헬스체크. 상세 점검은 헬스 토큰을 요구한다.
    app.include_router(health_router)
    # 인증 필요: 각 엔드포인트가 get_current_user 의존
    # (계정 API — /me·/onboarding·알림·푸시토큰·로그아웃·탈퇴 — 는 계정 서버 소유)
    app.include_router(chat_router)
    app.include_router(diary_router)
    app.include_router(mood_router)
    app.include_router(economy_router)
    app.include_router(attendance_router)
    app.include_router(routine_router)
    app.include_router(routine_templates_router)
    app.include_router(banners_router)
    app.include_router(bgm_router)
    app.include_router(shop_router)
    app.include_router(review_router)
    app.include_router(feedback_router)
    app.include_router(fortune_router)
    app.include_router(trainings_router)
    app.include_router(articles.router)
    app.include_router(affirmation_router)
    app.include_router(daily_practice_router)
    app.include_router(subscription_router)
    app.include_router(ads_router)
    # 로컬/격리 개발 서버 전용: 워커·회상·모델 평가를 Swagger에서 손으로 검증한다.
    # 명시 플래그와 환경 allowlist를 모두 만족해야 하므로 production·staging·알 수 없는 환경은
    # 플래그가 잘못 켜져도 라우트 자체가 등록되지 않는다.
    if settings.enable_dev_routes and settings.environment in {"local", "development"}:
        from app.api.dev import router as dev_router

        app.include_router(dev_router)
    return app


app = create_app()
