"""Playback stopped: end what a media player put on the frame."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Query, Security

from app.api.deps import PlaybackServiceDep
from app.core.auth import api_key_scheme
from app.providers.base import MAX_PLAYER_LENGTH, clean_player
from app.services.ephemeral import CancelOutcome

display_router = APIRouter(
    prefix="/api/display", tags=["display"], dependencies=[Security(api_key_scheme)]
)


@display_router.delete(
    "/playback",
    response_model=CancelOutcome,
    summary="End a player's album cover or poster (playback stopped)",
)
async def end_playback(
    playback: PlaybackServiceDep,
    player: Annotated[
        str,
        Query(
            min_length=1,
            max_length=MAX_PLAYER_LENGTH,
            pattern=r"\S",
            description="Who stopped playing: the ``player`` of the display requests",
        ),
    ],
) -> CancelOutcome:
    """Restore the previous image if the current one is this player's cover or poster.

    One call whatever the player had put up (``POST /api/display/now-playing`` or
    ``/api/display/tmdb`` with the same ``player``). It waits for a cover or poster still
    being displayed, so it cannot overtake it. Title cards, other players' pictures and
    non-temporary images are never touched. Idempotent: when there is nothing to end the
    answer is ``200`` with ``cancelled: false``.
    """
    # Normalized like the ``player`` of the display requests (the pattern rules out blanks).
    return await playback.stop(clean_player(player) or "")
