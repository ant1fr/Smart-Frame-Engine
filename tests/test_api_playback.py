"""Playback pictures: resending the poster on screen, and ending a player's cover or poster."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx
from fastapi.testclient import TestClient

from app.providers.music.models import NowPlayingRequest
from app.providers.tmdb.models import TmdbDisplayRequest
from tests.conftest import ClientFactory
from tests.test_api_tmdb import API, IMG, mock_amelie, png_bytes, show, tmdb_client

TV_PLAYER = "media_player.tv"
BEDROOM = "media_player.bedroom"


def expiry(body: Any) -> datetime:
    return datetime.fromisoformat(body["image"]["expires_at"])


def upload_base(client: TestClient) -> str:
    response = client.post(
        "/api/display/upload",
        files={"file": ("photo.png", png_bytes((90, 160, 60)), "image/png")},
    )
    assert response.status_code == 200, response.text
    return str(response.json()["image"]["sha256"])


def current_sha(client: TestClient) -> str:
    return str(client.get("/api/status").json()["current_image"]["sha256"])


def tmdb_calls() -> int:
    """Requests made to TMDB (the sleeping frame is probed in the background too)."""
    hosts = {httpx.URL(API).host, httpx.URL(IMG).host}
    return sum(1 for call in respx.calls if call.request.url.host in hosts)


def stop(client: TestClient, player: str = TV_PLAYER) -> Any:
    response = client.delete("/api/display/playback", params={"player": player})
    assert response.status_code == 200, response.text
    return response.json()


def play_music(client: TestClient, **body: Any) -> str:
    respx.get("https://ha.test/c.jpg").respond(content=png_bytes((10, 10, 200)))
    body = {
        "artist": "Air",
        "album": "Moon Safari",
        "artwork_url": "https://ha.test/c.jpg",
        **body,
    }
    response = client.post("/api/display/now-playing", json=body)
    assert response.status_code == 200, response.text
    return current_sha(client)


@respx.mock
def test_the_poster_on_screen_is_not_sent_again(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    first = show(client, ttl_minutes=60)
    lookups = tmdb_calls()

    resumed = show(client, query="AMELIE", ttl_minutes=120)

    assert resumed["deduplicated"] is True and resumed["delivery"] is None
    assert resumed["image"]["sha256"] == first["image"]["sha256"]
    assert expiry(resumed) - expiry(first) > timedelta(minutes=59)
    assert tmdb_calls() == lookups  # nothing was looked up or downloaded
    queue = client.get("/api/queue").json()
    assert datetime.fromisoformat(queue["pending"]["expires_at"]) == expiry(resumed)


@respx.mock
def test_a_repeat_never_shortens_the_poster_unless_a_ttl_asks_for_it(
    make_client: ClientFactory,
) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    first = show(client, ttl_minutes=600)

    assert expiry(show(client)) == expiry(first)  # the default lifetime is shorter
    assert expiry(show(client, ttl_minutes=5)) < expiry(first)


@respx.mock
@pytest.mark.parametrize("change", [{"year": 2001}, {"language": "de-DE"}, {"media_type": "multi"}])
def test_another_request_is_another_poster(
    make_client: ClientFactory, change: dict[str, Any]
) -> None:
    mock_amelie()
    respx.get(f"{API}/search/multi").respond(
        json={"results": [{"id": 194, "media_type": "movie", "title": "Amélie"}]}
    )
    client = tmdb_client(make_client)
    show(client)

    assert show(client, **change)["deduplicated"] is False


@respx.mock
def test_a_preview_or_a_permanent_poster_is_never_deduplicated(
    make_client: ClientFactory,
) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    show(client)

    assert show(client, push_to_fraimic=False)["deduplicated"] is False
    permanent = show(client, ephemeral=False)
    assert permanent["deduplicated"] is False and permanent["image"]["ephemeral"] is False
    assert show(client, ephemeral=False)["deduplicated"] is False


@respx.mock
def test_a_deduplicated_poster_also_counts_for_the_scheduler(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    show(client, hold_minutes=1)

    assert show(client, hold_minutes=120)["deduplicated"] is True

    hold = client.get("/api/status").json()["scheduler"]["hold_until"]
    assert datetime.fromisoformat(hold) > datetime.now(UTC) + timedelta(minutes=100)


def test_a_stand_in_for_an_unknown_title_is_deduplicated(make_client: ClientFactory) -> None:
    client = make_client(fraimic_host="frame.test", fraimic_power_mode="deepsleep")  # no TMDB key
    first = show(client)

    assert first["image"]["details"]["fallback"] == "title_card"
    assert show(client)["deduplicated"] is True


@respx.mock
def test_a_stand_in_for_an_unreachable_tmdb_is_retried(make_client: ClientFactory) -> None:
    mock_amelie()
    search = respx.get(f"{API}/search/movie")
    search.mock(side_effect=httpx.ConnectError("down"))
    client = tmdb_client(make_client)
    first = show(client)
    assert first["image"]["details"]["fallback_transient"] is True

    search.mock(
        return_value=httpx.Response(
            200, json={"results": [{"id": 194, "title": "Amélie", "release_date": "2001-04-25"}]}
        )
    )
    again = show(client)

    assert again["deduplicated"] is False
    assert "fallback" not in again["image"]["details"]


@respx.mock
def test_stop_restores_the_previous_image_and_drops_the_queued_poster(
    make_client: ClientFactory,
) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    base = upload_base(client)
    body = show(client, player=f"  {TV_PLAYER} ")
    assert body["image"]["details"]["player"] == TV_PLAYER

    outcome = stop(client, player=TV_PLAYER)

    assert outcome["cancelled"] and outcome["dropped_pending"] and outcome["reverted"]
    assert current_sha(client) == base
    assert client.get("/api/queue").json()["pending"]["sha256"] == base
    assert stop(client)["cancelled"] is False  # idempotent
    # Playing again after the stop shows the poster again.
    assert show(client, player=TV_PLAYER)["deduplicated"] is False


@respx.mock
def test_stop_leaves_the_pictures_of_another_player(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    upload_base(client)
    show(client, player=TV_PLAYER)
    poster = current_sha(client)

    outcome = stop(client, player=BEDROOM)

    assert outcome["cancelled"] is False and outcome["dropped_pending"] is False
    assert current_sha(client) == poster
    cover = play_music(client, player=TV_PLAYER)
    assert stop(client, player=BEDROOM)["cancelled"] is False
    assert current_sha(client) == cover


@pytest.mark.parametrize("params", [{}, {"player": ""}, {"player": "   "}])
def test_stop_needs_a_player(make_client: ClientFactory, params: dict[str, str]) -> None:
    client = make_client()
    assert client.delete("/api/display/playback", params=params).status_code == 422


@respx.mock
def test_stop_never_ends_a_picture_without_a_player(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    upload_base(client)
    show(client)
    poster = current_sha(client)

    assert stop(client)["cancelled"] is False
    assert current_sha(client) == poster


@respx.mock
def test_a_deduplicated_request_takes_the_poster_over(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    upload_base(client)
    show(client, player=TV_PLAYER)

    taken = show(client, player=BEDROOM)
    assert taken["deduplicated"] is True
    assert taken["image"]["details"]["player"] == BEDROOM

    assert stop(client, player=TV_PLAYER)["cancelled"] is False
    assert stop(client, player=BEDROOM)["cancelled"] is True


@respx.mock
def test_one_call_ends_whichever_picture_the_player_put_up(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    base = upload_base(client)

    play_music(client, player=TV_PLAYER)
    assert stop(client, player=f" {TV_PLAYER} ")["reverted"] is True
    assert current_sha(client) == base

    show(client, player=TV_PLAYER)
    assert stop(client)["reverted"] is True
    assert current_sha(client) == base


@respx.mock
def test_the_album_cover_stop_still_never_ends_a_poster(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    upload_base(client)
    show(client, player=TV_PLAYER)
    poster = current_sha(client)

    response = client.delete("/api/display/now-playing", params={"player": TV_PLAYER})

    assert response.json()["cancelled"] is False
    assert current_sha(client) == poster


@respx.mock
def test_stop_leaves_title_cards_and_permanent_posters(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    upload_base(client)
    show(client, ephemeral=False, player=TV_PLAYER)
    permanent = current_sha(client)
    assert stop(client)["cancelled"] is False
    assert current_sha(client) == permanent

    response = client.post("/api/display/title-card", json={"title": "Dinner", "ephemeral": True})
    assert response.status_code == 200, response.text
    card = current_sha(client)
    assert stop(client)["cancelled"] is False
    assert current_sha(client) == card


@respx.mock
def test_the_player_is_not_part_of_the_replayed_rule(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    show(client, ephemeral=False, player=TV_PLAYER)

    refreshed = client.post("/api/refresh")

    assert refreshed.status_code == 200, refreshed.text
    assert "player" not in refreshed.json()["display"]["image"]["details"]


def test_stop_requires_the_api_key(make_client: ClientFactory) -> None:
    client = make_client(app_api_key="poster-key")
    url = "/api/display/playback?player=media_player.tv"
    assert client.delete(url).status_code == 401
    assert client.delete(url, headers={"X-API-Key": "poster-key"}).status_code == 200


@respx.mock
def test_concurrent_requests_show_the_poster_once(make_client: ClientFactory) -> None:
    mock_amelie()
    client = tmdb_client(make_client)
    service = client.app.state.poster_service  # type: ignore[attr-defined]
    request = TmdbDisplayRequest(query="Amélie", media_type="movie")

    async def twice() -> list[bool]:
        results = await asyncio.gather(service.show(request), service.show(request))
        return [result.deduplicated for result in results]

    assert client.portal is not None
    assert client.portal.call(twice) == [False, True]
    downloads = [c for c in respx.calls if c.request.url.path.endswith("/original/fr.jpg")]
    assert len(downloads) == 1


@respx.mock
@pytest.mark.parametrize("kind", ["poster", "cover"])
def test_a_stop_waits_for_the_picture_being_displayed(
    make_client: ClientFactory, kind: str
) -> None:
    mock_amelie()
    respx.get("https://ha.test/c.jpg").respond(content=png_bytes((10, 10, 200)))
    client = tmdb_client(make_client)
    base = upload_base(client)
    state = client.app.state  # type: ignore[attr-defined]

    async def show_then_stop() -> bool:
        if kind == "poster":
            showing = state.poster_service.show(
                TmdbDisplayRequest(query="Amélie", media_type="movie", player=TV_PLAYER)
            )
        else:
            showing = state.now_playing_service.show(
                NowPlayingRequest(
                    artist="Air",
                    album="Moon Safari",
                    artwork_url="https://ha.test/c.jpg",
                    player=TV_PLAYER,
                )
            )
        _, outcome = await asyncio.gather(showing, state.playback_service.stop(TV_PLAYER))
        return bool(outcome.cancelled)

    assert client.portal is not None
    assert client.portal.call(show_then_stop) is True
    assert current_sha(client) == base
