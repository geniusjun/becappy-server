"""Authenticated, request-scoped banner selection and data binding."""

import logging
from datetime import datetime

from sqlalchemy import exists, func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core import errors
from app.core.app_day import AppDay, validate_app_timezone
from app.core.advisory_lock import advisory_xact_lock
from app.models.profile import Profile
from app.models.routine import Routine, RoutineCompletion, RoutineSkip
from app.services.users.account import _load_profile, _uid
from app.services.content.banner_catalog import BannerCatalog, render_feed, select_candidates
from app.services.common.i18n import resolve
from app.services.conversation.topic_catalog import TopicCatalog
from app.services.conversation.topic_state import resolve_offer
from app.services.users import privacy

_log = logging.getLogger("moly-backend")


async def remaining_today(session: AsyncSession, user_id: str, day: AppDay) -> int:
    uid = _uid(user_id)
    completed = exists(
        select(RoutineCompletion.id).where(
            RoutineCompletion.user_id == uid,
            RoutineCompletion.routine_id == Routine.id,
            RoutineCompletion.activity_date == day.local_date,
        )
    )
    skipped = exists(
        select(RoutineSkip.routine_id).where(
            RoutineSkip.user_id == uid,
            RoutineSkip.routine_id == Routine.id,
            RoutineSkip.activity_date == day.local_date,
        )
    )
    query = (
        select(func.count())
        .select_from(Routine)
        .where(
            Routine.user_id == uid,
            Routine.deleted_at.is_(None),
            Routine.days_of_week.any(day.local_date.isoweekday()),
            ~completed,
            ~skipped,
        )
    )
    async with session.begin_nested():
        return (await session.execute(query)).scalar_one()


async def list_banners(
    catalog: BannerCatalog,
    session: AsyncSession,
    user_id: str,
    *,
    now: datetime,
    platform: str,
    app_version: str,
    locale: str | None,
    timezone_name: str | None,
    capabilities: frozenset[str],
    topic_catalog: TopicCatalog | None = None,
):
    validate_app_timezone(timezone_name)
    candidates = select_candidates(
        catalog,
        now=now,
        platform=platform,
        app_version=app_version,
        locale=resolve(locale),
        supported=capabilities,
    )
    if topic_catalog is None:
        candidates = tuple(c for c in candidates if not any(
            b.source == "topic.question" for b in c[0].bindings.values()
        ))
    needs_day = any(banner.bindings for banner, _, _ in candidates)
    needs_count = any(
        binding.source == "routines.remaining_today"
        for banner, _, _ in candidates
        for binding in banner.bindings.values()
    )
    day = None
    if needs_day:
        if timezone_name is None:
            profile = await _load_profile(session, user_id)
            timezone_name = profile.timezone
        day = AppDay.at(now, timezone_name)
    remaining = None
    topic_offer = None
    if topic_catalog is not None and any(
        binding.source == "topic.question"
        for banner, _, _ in candidates for binding in banner.bindings.values()
    ):
        async with session.begin_nested():
            await advisory_xact_lock(session, _uid(user_id))
            await privacy.ensure_subject_active(session, _uid(user_id))
            # A token can outlive its account. Without a profile the topic-state insert fails on
            # its foreign key, so answer with the same 503 up front. A 404 would make the app
            # treat this server as old and call the legacy GET /banners again.
            if await session.get(Profile, _uid(user_id)) is None:
                raise errors.AppError("BANNERS_UNAVAILABLE", 503, "배너를 불러올 수 없습니다.")
            topic_offer = await resolve_offer(session, _uid(user_id), topic_catalog, day)
    if needs_count:
        try:
            remaining = await remaining_today(session, user_id, day)
        except DBAPIError as exc:
            # begin_nested has restored the transaction; a lost connection cannot be isolated.
            if exc.connection_invalidated:
                raise
    music_title = None
    if "remote_bgm_v1" in capabilities and any(
        binding.source == "music.daily_title"
        for banner, _, _ in candidates for binding in banner.bindings.values()
    ):
        from app.services.content.bgm import list_tracks
        from app.services.content.banner_music import pick_music_title
        try:
            async with session.begin_nested():
                snapshot = await list_tracks(session, locale)
                music_title = pick_music_title(day.local_date, snapshot.tracks)
        except (DBAPIError, ValueError) as exc:
            if isinstance(exc, DBAPIError) and exc.connection_invalidated:
                raise
            _log.warning("BGM recommendation unavailable: %s", type(exc).__name__)
            candidates = tuple(c for c in candidates if not any(
                b.source == "music.daily_title" for b in c[0].bindings.values()
            ))
    return render_feed(
        catalog,
        candidates,
        now=now,
        local_date=day.local_date if day else None,
        day_ends_at=day.ends_at if day else None,
        remaining=remaining,
        topic_offer=topic_offer,
        music_title=music_title,
    )
