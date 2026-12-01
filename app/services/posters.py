"""Movie and series posters (``POST /api/display/tmdb``).

A poster is ephemeral by default: it leaves when its lifetime ends or when the caller reports
that playback stopped (:meth:`app.services.media.PlaybackService.stop`). Asking again for the
poster that is already shown - playback resumed, the next episode of a season - is
**deduplicated**: only the expiry moves, so the eInk panel is not refreshed for nothing.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from datetime import datetime, timedelta

from app.core.config_store import ConfigStore
from app.core.text import fold
from app.providers.tmdb import PosterResolver
from app.providers.tmdb.models import TmdbDisplayRequest
from app.providers.tmdb.provider import TRANSIENT_FALLBACK
from app.services.current_image import CurrentImageStore
from app.services.display import DisplayResult, DisplayService
from app.services.media import PlaybackService, keep_if_displayed

logger = logging.getLogger(__name__)

Clock = Callable[[], datetime]


def poster_key(request: TmdbDisplayRequest, language: str) -> str:
    """Identity of a requested poster.

    The fallback pictures are left out: Home Assistant picture URLs carry short-lived tokens.
    """
    parts = [
        fold(request.query),
        request.media_type,
        str(request.year),
        str(request.season),
        language,
    ]
    return "tmdb:" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


class PosterService:
    """Shows posters."""

    def __init__(
        self,
        config_store: ConfigStore,
        resolver: PosterResolver,
        display: DisplayService,
        current: CurrentImageStore,
        playback: PlaybackService,
        *,
        clock: Clock,
    ) -> None:
        self._config_store = config_store
        self._resolver = resolver
        self._display = display
        self._current = current
        self._playback = playback
        self._clock = clock

    async def show(self, request: TmdbDisplayRequest) -> DisplayResult:
        """Display the poster, or only move its expiry when it is already shown.

        Raises:
            ProviderError: No poster and no usable fallback.
            InvalidImageError: The poster could not be decoded.
        """
        async with self._playback.lock:
            return await self._show_locked(request)

    async def _show_locked(self, request: TmdbDisplayRequest) -> DisplayResult:
        settings = self._config_store.config.tmdb
        key = poster_key(request, request.language or settings.language)
        ttl = timedelta(minutes=request.ttl_minutes or settings.ephemeral_ttl_minutes)
        now = self._clock()

        if request.push_to_fraimic and request.ephemeral:
            kept = await keep_if_displayed(
                self._current,
                self._display,
                content_key=key,
                expires_at=now + ttl,
                explicit_lifetime=request.ttl_minutes is not None,
                player=request.player,
                now=now,
            )
            if kept is not None:
                logger.debug("The poster of %r is already displayed; expiry moved", request.query)
                return kept

        asset = await self._resolver.resolve(
            request.search(),
            fallback_url=request.fallback_url,
            fallback_base64=request.fallback_base64,
        )
        # A stand-in shown because TMDB was unreachable is not "the poster": try again then.
        transient = bool(asset.details.get(TRANSIENT_FALLBACK))
        if request.player:
            asset.details["player"] = request.player
        return await self._display.display_asset(
            asset,
            push=request.push_to_fraimic,
            ephemeral=request.ephemeral,
            expires_at=self._clock() + ttl if request.ephemeral else None,
            content_key=None if transient else key,
        )
