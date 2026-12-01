"""Now-playing album covers (music playback from Home Assistant)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, HTTPException, Query, Security

from app.api.deps import NowPlayingServiceDep, SchedulerDep
from app.core.auth import api_key_scheme
from app.core.security import InvalidImageError
from app.providers.base import MAX_PLAYER_LENGTH, clean_player
from app.providers.music.models import NowPlayingRequest
from app.services.display import DisplayResult
from app.services.ephemeral import CancelOutcome

display_router = APIRouter(
    prefix="/api/display", tags=["display"], dependencies=[Security(api_key_scheme)]
)


@display_router.post(
    "/now-playing",
    response_model=DisplayResult,
    responses={502: {"description": "The cover could not be decoded as an image"}},
    summary="Display the album cover of the track that is playing",
)
async def display_now_playing(
    body: NowPlayingRequest, now_playing: NowPlayingServiceDep, scheduler: SchedulerDep
) -> DisplayResult:
    """Show the full, uncropped cover with the title, artist and album underneath.

    The cover is ``artwork_base64`` / ``artwork_url`` when usable; otherwise (with
    ``enrich_artwork``) a 1000x1000 cover is looked up on Deezer, then MusicBrainz / Cover
    Art Archive; otherwise a typographic card is shown.

    The cover is **ephemeral** by default: the previous image comes back on
    ``DELETE /api/display/now-playing`` (playback stopped) or
    ``DELETE /api/queue/ephemeral``, and otherwise expires after ``ttl_seconds``, else the
    track length (``duration_seconds`` plus ``music.ttl_grace_seconds``), else
    ``music.default_ttl_minutes``. Sending the track or album that is already displayed only
    moves its expiry (``deduplicated: true``), never earlier unless ``ttl_seconds`` is given,
    so Home Assistant can call this on every attribute change.
    """
    try:
        result = await now_playing.show(body)
    except InvalidImageError as exc:
        raise HTTPException(
            status_code=502, detail="The cover could not be decoded as an image"
        ) from exc
    # Deduplicated calls count too: no scheduled refresh in the middle of an album.
    if body.push_to_fraimic:
        await scheduler.record_manual(
            None, ephemeral=body.ephemeral, hold_minutes=body.hold_minutes
        )
    return result


@display_router.delete(
    "/now-playing",
    response_model=CancelOutcome,
    summary="End the album cover (playback stopped)",
)
async def end_now_playing(
    now_playing: NowPlayingServiceDep,
    player: Annotated[
        str | None,
        Query(
            max_length=MAX_PLAYER_LENGTH,
            description="Only end the cover if this player put it up",
        ),
    ] = None,
) -> CancelOutcome:
    """Restore the previous image if an album cover is current.

    Unlike ``DELETE /api/queue/ephemeral`` this never ends a movie poster or a title card,
    and with ``player`` it leaves another player's cover alone. Idempotent: when there is
    nothing to end the answer is ``200`` with ``cancelled: false``.
    """
    if player is not None:
        # Normalized like NowPlayingRequest.player; blank must not mean "any player".
        player = clean_player(player) or ""
    return await now_playing.stop(player)
