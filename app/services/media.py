"""Behaviour shared by the temporary pictures of a media player (album covers, posters).

Both stay while something plays and need the same things: a request for the picture that is
already shown must not send it again (an eInk refresh for nothing), "playback stopped" must
only end the picture of the kinds, and of the player, that are concerned, and a stop must
never overtake a picture that is still being prepared. :class:`PlaybackService` holds the one
lock that orders all of this.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Collection
from datetime import datetime
from typing import Final

from app.providers.music.models import SOURCE as MUSIC_SOURCE
from app.providers.tmdb.provider import SOURCE as POSTER_SOURCE
from app.services.current_image import CurrentImageMeta, CurrentImageStore
from app.services.display import DisplayResult, DisplayService
from app.services.ephemeral import CancelOutcome, EphemeralService

#: The image sources that illustrate what a media player is playing.
PLAYBACK_SOURCES: Final = frozenset({MUSIC_SOURCE, POSTER_SOURCE})


def owned_by(sources: Collection[str], player: str | None) -> Callable[[CurrentImageMeta], bool]:
    """Matches a picture of one of ``sources``, put up by ``player`` when one is given."""

    def matches(meta: CurrentImageMeta) -> bool:
        return meta.source in sources and (player is None or meta.details.get("player") == player)

    return matches


class PlaybackService:
    """Orders the requests about playback pictures and ends them."""

    def __init__(self, ephemeral: EphemeralService) -> None:
        self._ephemeral = ephemeral
        #: Held while a cover or a poster is displayed or ended: two close attribute updates
        #: must not both send a picture, and a stop must not overtake the one it ends.
        self.lock = asyncio.Lock()

    async def stop(self, player: str) -> CancelOutcome:
        """``player`` stopped playing: end its album cover or poster.

        Title cards, other players' pictures and non-temporary images are never touched; a
        no-op (``cancelled=False``) when the current image is not this player's.
        """
        return await self.end(PLAYBACK_SOURCES, player)

    async def end(self, sources: Collection[str], player: str | None) -> CancelOutcome:
        """End the temporary picture of ``sources`` (and of ``player``), if it is current."""
        async with self.lock:
            return await self._ephemeral.cancel(matching=owned_by(sources, player))


async def keep_if_displayed(
    current: CurrentImageStore,
    display: DisplayService,
    *,
    content_key: str,
    expires_at: datetime | None,
    explicit_lifetime: bool,
    player: str | None,
    now: datetime,
) -> DisplayResult | None:
    """Only move the expiry when the temporary picture ``content_key`` is already shown.

    The expiry never moves earlier unless the request asked for a lifetime
    (``explicit_lifetime``). A request naming a ``player`` takes the picture over.

    Returns:
        The deduplicated result, or ``None`` when the picture has to be displayed.
    """
    meta = current.meta
    if meta is None or not meta.ephemeral or meta.content_key != content_key or meta.expired(now):
        return None
    if not explicit_lifetime and expires_at is not None and meta.expires_at is not None:
        expires_at = max(expires_at, meta.expires_at)
    updated = await display.extend_expiry(
        content_key, expires_at, details={"player": player} if player else None
    )
    if updated is None:
        return None
    return DisplayResult(image=updated, delivery=None, deduplicated=True)
