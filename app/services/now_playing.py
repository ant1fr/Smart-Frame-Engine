"""Now-playing album covers (Home Assistant music playback).

A request describes the track that is playing. The cover comes from, in order:

1. ``artwork_base64`` / ``artwork_url`` sent by Home Assistant;
2. when missing or unusable (and enrichment is enabled), a high-resolution cover looked up
   on Deezer, then MusicBrainz / Cover Art Archive;
3. otherwise a clean typographic card (title, artist, album).

The cover is rendered with the ``album`` template and is ephemeral by default. It stays
while the music plays and ends in one of two ways: the caller reports that playback stopped
(:meth:`NowPlayingService.stop`), or - as a safety net - it expires one track length plus a
grace period after the last request, so a frame waking up later shows the previous image
again instead of a stale song. The playback position is deliberately ignored: at a track
change players often still report the previous track's position, which expired the cover in
the middle of the new song.

Home Assistant fires automations on every attribute change (position updates, volume...).
A request for the track that is already displayed is **deduplicated**: only its expiry is
moved (never earlier, unless ``ttl_seconds`` asks for it), nothing is rendered or sent again
(no needless wake-up of a battery frame).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Final, Literal

from pydantic import JsonValue

from app.clients.http_images import ImageFetcher, ImageFetchError, decode_base64_image
from app.core.config_models import MusicConfig
from app.core.config_store import ConfigStore
from app.core.security import InvalidImageError, PayloadTooLargeError
from app.core.text import fold
from app.processor.templates import (
    AlbumLayout,
    AlbumStyle,
    Canvas,
    Layout,
    TitleCardLayout,
    album_cover_side,
)
from app.providers.music.artwork import ArtworkResolver
from app.providers.music.models import NowPlayingRequest
from app.services.current_image import CurrentImageMeta, CurrentImageStore
from app.services.display import DisplayMeta, DisplayResult, DisplayService
from app.services.ephemeral import CancelOutcome, EphemeralService

logger = logging.getLogger(__name__)

SOURCE: Final = "music"
TITLE_CARD_ACCENT: Final = (0, 0, 255)

ArtworkOrigin = Literal["provided", "deezer", "musicbrainz", "none"]
Clock = Callable[[], datetime]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def content_key(request: NowPlayingRequest, style: str, *, show_title: bool) -> str:
    """Identity of the displayed cover: what is printed on it decides what is the same picture.

    The track title only counts when it is printed, so tracks of one album share a key.
    """
    title = fold(request.title or "") if show_title else ""
    parts = [title, fold(request.artist), fold(request.album or ""), style]
    return "music:" + hashlib.sha256("\x1f".join(parts).encode("utf-8")).hexdigest()[:32]


def cover_ttl(request: NowPlayingRequest, config: MusicConfig) -> timedelta:
    """How long the cover stays: explicit ttl, else the track length, else the default."""
    if request.ttl_seconds is not None:
        return timedelta(seconds=request.ttl_seconds)
    if request.duration_seconds:
        return timedelta(seconds=request.duration_seconds + config.ttl_grace_seconds)
    return timedelta(minutes=config.default_ttl_minutes)


class NowPlayingService:
    """Renders and pushes now-playing covers."""

    def __init__(
        self,
        config_store: ConfigStore,
        display: DisplayService,
        current: CurrentImageStore,
        fetcher: ImageFetcher,
        artwork: ArtworkResolver,
        ephemeral: EphemeralService,
        *,
        clock: Clock = _utcnow,
    ) -> None:
        self._config_store = config_store
        self._display = display
        self._current = current
        self._fetcher = fetcher
        self._artwork = artwork
        self._ephemeral = ephemeral
        self._clock = clock
        # One request at a time: two close attribute updates must not both render and send
        # the same cover, and a stop must not overtake the cover it is meant to end.
        self._lock = asyncio.Lock()

    async def show(self, request: NowPlayingRequest) -> DisplayResult:
        """Display (or refresh the expiry of) the cover of the track that is playing.

        Raises:
            InvalidImageError: The cover could not be rendered.
        """
        async with self._lock:
            return await self._show_locked(request)

    async def stop(self, player: str | None = None) -> CancelOutcome:
        """Playback stopped: end the album cover and restore the previous image.

        Only a music cover is ended, never a poster or a title card. A no-op
        (``cancelled=False``) when no such cover is current.

        Args:
            player: Only end the cover if it belongs to this player.
        """

        def ours(meta: CurrentImageMeta) -> bool:
            return meta.source == SOURCE and (
                player is None or meta.details.get("player") == player
            )

        async with self._lock:
            return await self._ephemeral.cancel(matching=ours)

    async def _show_locked(self, request: NowPlayingRequest) -> DisplayResult:
        config = self._config_store.config.music
        style = request.style or config.default_style
        show_title = request.shows_title(config.show_track_title)
        key = content_key(request, style, show_title=show_title)
        now = self._clock()
        expires_at = now + cover_ttl(request, config) if request.ephemeral else None

        if request.push_to_fraimic and request.ephemeral:
            current = self._current.meta
            if (
                current is not None
                and current.ephemeral
                and current.content_key == key
                and not current.expired(now)
            ):
                if (
                    request.ttl_seconds is None
                    and expires_at is not None
                    and current.expires_at is not None
                ):
                    expires_at = max(expires_at, current.expires_at)
                updated = await self._display.extend_expiry(
                    key,
                    expires_at,
                    details={"player": request.player} if request.player else None,
                )
                if updated is not None:
                    logger.debug(
                        "Now playing by %r is already displayed; expiry moved", request.artist
                    )
                    return DisplayResult(image=updated, delivery=None, deduplicated=True)

        data, origin = await self._cover(request, config)
        layout: Layout
        if data is not None:
            layout = AlbumLayout(
                title=request.title if show_title else None,
                artist=request.artist,
                album=request.album,
                style=style,
            )
        elif show_title:
            layout = TitleCardLayout(
                title=request.title or "",
                subtitle=request.artist,
                caption=request.album,
                accent=TITLE_CARD_ACCENT,
            )
        else:
            layout = TitleCardLayout(
                title=request.album or request.artist,
                subtitle=request.artist if request.album else None,
                accent=TITLE_CARD_ACCENT,
            )
        label = (request.title if show_title else request.album) or request.artist
        details: dict[str, JsonValue] = {
            "title": request.title if show_title else None,
            "artist": request.artist,
            "album": request.album,
            "style": style,
            "artwork": origin,
            "duration_seconds": request.duration_seconds,
            "player": request.player,
        }
        meta = DisplayMeta(
            source=SOURCE,
            title=f"{label} — {request.artist}",
            details={k: v for k, v in details.items() if v is not None},
            push=request.push_to_fraimic,
            ephemeral=request.ephemeral,
            expires_at=expires_at,
            content_key=key,
        )
        return await self._display.display_layout(data, layout, meta)

    def _cover_side(self, style: AlbumStyle) -> int:
        """Side (px) of the album cover on the configured panel and orientation."""
        config = self._config_store.config
        canvas = Canvas(config.frame_size, config.eink, config.display.safe_margin_px)
        return album_cover_side(canvas, style)

    async def _cover(
        self, request: NowPlayingRequest, config: MusicConfig
    ) -> tuple[bytes | None, ArtworkOrigin]:
        if request.artwork_base64:
            try:
                return decode_base64_image(request.artwork_base64, self._fetcher.max_bytes), (
                    "provided"
                )
            except (InvalidImageError, PayloadTooLargeError) as exc:
                logger.info("Ignoring artwork_base64: %s", exc)
        if request.artwork_url:
            try:
                return await self._fetcher.fetch(request.artwork_url), "provided"
            except ImageFetchError as exc:
                logger.info("Ignoring artwork_url: %s", exc)
        if request.enrich_artwork and config.enrich_artwork:
            artwork = await self._artwork.find(
                title=request.title or request.album or "",
                artist=request.artist,
                album=request.album,
                min_side=self._cover_side(request.style or config.default_style),
            )
            if artwork is not None:
                return artwork.data, artwork.match.source
        return None, "none"
