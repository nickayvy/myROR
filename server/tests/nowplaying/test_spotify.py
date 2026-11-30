"""Spotify source: PKCE sign-in, token refresh, polling and the sign-in routes, against a
fake Spotify (httpx.MockTransport). No network, no database."""

from __future__ import annotations

import base64
import hashlib
import json
import stat
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from mirror_api.app import create_app
from nowplaying import get_service
from nowplaying import spotify as sp
from nowplaying.artwork import ArtworkStore
from tests.conftest import LAN_CLIENT, LOCAL_CLIENT
from tests.nowplaying.test_api import make_settings

JPEG = b"\xff\xd8\xff\xe0" + b"art" * 50

TRACK = {
    "is_playing": True,
    "progress_ms": 60_000,
    "currently_playing_type": "track",
    "device": {"name": "Nick's iPhone", "type": "Smartphone"},
    "item": {
        "id": "t1", "type": "track", "name": "Song One", "duration_ms": 200_000,
        "artists": [{"name": "Artist A"}, {"name": "Artist B"}],
        "album": {"name": "Album X", "images": [
            {"url": "https://i.scdn.co/image/big", "width": 640},
            {"url": "https://i.scdn.co/image/mid", "width": 300},
            {"url": "https://i.scdn.co/image/small", "width": 64}]},
    },
}


class FakeSpotify:
    """Records requests; answers from `player` (a dict, or an int status code)."""

    def __init__(self) -> None:
        self.player: dict | int = TRACK
        self.requests: list[httpx.Request] = []
        self.token_status = 200
        self.token_error = ""
        self.reject_token = ""  # access token the player endpoint answers 401 to
        self.issued = 0
        self.art_fetches = 0
        self.retry_after = "7"

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        if req.url.host == "accounts.spotify.com":
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": self.token_error})
            self.issued += 1
            body = {"access_token": f"at{self.issued}", "expires_in": 3600,
                    "token_type": "Bearer"}
            form = parse_qs(req.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                body["refresh_token"] = "rt1"
            return httpx.Response(200, json=body)
        if req.url.host == "i.scdn.co":
            self.art_fetches += 1
            return httpx.Response(200, content=JPEG, headers={"content-type": "image/jpeg"})
        if req.url.path == "/v1/me/player":
            if req.headers.get("authorization") == f"Bearer {self.reject_token}":
                return httpx.Response(401, json={"error": {"status": 401}})
            if isinstance(self.player, int):
                headers = {"Retry-After": self.retry_after} if self.player == 429 else {}
                return httpx.Response(self.player, headers=headers)
            return httpx.Response(200, json=self.player)
        return httpx.Response(404)

    def form(self, i: int = -1) -> dict[str, list[str]]:
        reqs = [r for r in self.requests if r.url.host == "accounts.spotify.com"]
        return parse_qs(reqs[i].content.decode())


@pytest.fixture
def fake():
    return FakeSpotify()


@pytest.fixture
def make_source(tmp_path, fake):
    made = []

    def make(signed_in: bool = True):
        token = tmp_path / "spotify" / "token.json"
        if signed_in:
            token.parent.mkdir(parents=True, exist_ok=True)
            token.write_text(json.dumps({"access_token": "at0", "refresh_token": "rt0",
                                         "expires_at": 9e12}))
        changes = []
        src = sp.SpotifySource("cid", "http://127.0.0.1:8000/api/spotify/callback", token,
                               ArtworkStore(), lambda: changes.append(1),
                               http=httpx.AsyncClient(transport=httpx.MockTransport(fake)))
        src.changes = changes  # type: ignore[attr-defined]
        made.append(src)
        return src

    return make


def test_pkce_challenge_is_s256_of_verifier():
    verifier, challenge = sp.pkce_pair()
    assert 43 <= len(verifier) <= 128
    want = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    assert challenge == want.decode()


async def test_sign_in_exchanges_code_with_verifier_and_no_secret(make_source, fake, tmp_path):
    src = make_source(signed_in=False)
    assert src.auth.needs_login
    url = urlparse(src.auth.login_url())
    q = parse_qs(url.query)
    assert url.netloc == "accounts.spotify.com" and q["code_challenge_method"] == ["S256"]
    assert q["redirect_uri"] == ["http://127.0.0.1:8000/api/spotify/callback"]
    assert "user-read-playback-state" in q["scope"][0]

    with pytest.raises(sp.SpotifyAuthError):
        await src.auth.complete("code", "wrong-state")
    await src.auth.complete("code", q["state"][0])
    form = fake.form()
    assert form["grant_type"] == ["authorization_code"] and "code_verifier" in form
    assert "client_secret" not in form
    assert not src.auth.needs_login
    path = tmp_path / "spotify" / "token.json"
    assert json.loads(path.read_text())["refresh_token"] == "rt1"
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    with pytest.raises(sp.SpotifyAuthError):  # a state is single-use
        await src.auth.complete("code", q["state"][0])


async def test_poll_playing_track_sets_card_and_fetches_art_once(make_source, fake):
    src = make_source()
    delay = await src.poll()
    assert src.active and src.playback.state == "playing"
    assert src.track.title == "Song One" and src.track.artist == "Artist A, Artist B"
    assert src.track.album == "Album X" and src.track.artwork_url.endswith(".jpg")
    assert src.peer().name == "Nick's iPhone"
    assert 0 < delay <= sp.POLL_PLAYING_S
    assert fake.art_fetches == 1
    assert [r.url.path for r in fake.requests if r.url.host == "i.scdn.co"] == ["/image/mid"]
    n = len(src.changes)
    await src.poll()  # same song, position as predicted: no broadcast, no new art fetch
    assert len(src.changes) == n and fake.art_fetches == 1
    assert src.rtt_ms is not None and src.stats().rtt_ms == src.rtt_ms


async def test_seek_pause_and_stop_are_changes(make_source, fake):
    src = make_source()
    await src.poll()
    n = len(src.changes)
    fake.player = {**TRACK, "progress_ms": 150_000}
    await src.poll()
    assert len(src.changes) == n + 1 and src.playback.position_ms == 150_000
    fake.player = {**TRACK, "is_playing": False, "progress_ms": 150_000}
    assert await src.poll() == sp.POLL_IDLE_S
    assert src.playback.state == "paused" and src.active
    fake.player = 204
    await src.poll()
    assert not src.active and src.track.title == ""


async def test_long_pause_hides_card(make_source, fake, monkeypatch):
    src = make_source()
    fake.player = {**TRACK, "is_playing": False}
    await src.poll()
    assert src.active
    monkeypatch.setattr(sp, "PAUSED_HIDE_S", -1.0)
    await src.poll()
    assert not src.active
    fake.player = TRACK  # playing again: back
    await src.poll()
    assert src.active


async def test_track_end_polls_sooner(make_source, fake):
    src = make_source()
    fake.player = {**TRACK, "progress_ms": 199_000}
    assert await src.poll() <= 1.5


async def test_expired_access_token_is_refreshed_and_retried(make_source, fake):
    src = make_source()
    fake.reject_token = "at0"
    await src.poll()
    assert src.track.title == "Song One"
    form = fake.form()
    assert form["grant_type"] == ["refresh_token"] and form["refresh_token"] == ["rt0"]
    assert form["client_id"] == ["cid"] and "client_secret" not in form
    # Spotify did not rotate the refresh token: the old one is kept
    assert src.auth.tokens["refresh_token"] == "rt0"


async def test_revoked_refresh_token_asks_for_sign_in(make_source, fake, tmp_path):
    src = make_source()
    await src.poll()
    src.auth.tokens["expires_at"] = 0
    fake.token_status, fake.token_error = 400, "invalid_grant"
    with pytest.raises(sp.SpotifyAuthError):
        await src.poll()
    assert src.auth.needs_login and not (tmp_path / "spotify" / "token.json").exists()
    assert "sign in" in src.stats().note.lower()


async def test_rate_limit_backs_off(make_source, fake):
    src = make_source()
    fake.player, fake.retry_after = 429, "40"
    assert await src.poll() == 40.0


def test_parse_episode_and_ad():
    ep = {"is_playing": True, "progress_ms": 5, "currently_playing_type": "episode",
          "item": {"id": "e1", "type": "episode", "name": "Ep 1", "duration_ms": 9,
                   "images": [{"url": "u", "width": 300}],
                   "show": {"name": "Show", "publisher": "Pub"}}}
    track, playing, _pos, item_id, _dev, image = sp.parse_player(ep)
    assert (track.title, track.artist, track.album, item_id, image) == (
        "Ep 1", "Pub", "Show", "e1", "u")
    ad = {"is_playing": True, "currently_playing_type": "ad", "item": None}
    assert sp.parse_player(ad)[0].title == "Advertisement"


async def test_signed_out_source_never_polls(make_source, fake):
    src = make_source(signed_in=False)
    await src.start()
    import asyncio
    await asyncio.sleep(0.05)
    await src.stop()
    assert fake.requests == []


# -- routes ---------------------------------------------------------------------


@pytest.fixture
async def spotify_app(tmp_path, fake):
    app = create_app(make_settings(tmp_path, nowplaying_source="spotify",
                                   spotify_client_id="cid"))
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    src = get_service(app.state.services).source
    mock = httpx.AsyncClient(transport=httpx.MockTransport(fake))
    src.http = src.auth.http = mock
    yield app
    await ctx.__aexit__(None, None, None)
    await mock.aclose()


def client(app, peer=LOCAL_CLIENT):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=peer),
                             base_url="http://127.0.0.1:8000")


async def test_routes_sign_in_flow(spotify_app, fake):
    async with client(spotify_app) as c:
        r = await c.get("/api/spotify/status")
        assert r.status_code == 200 and r.json()["signed_in"] is False
        r = await c.get("/api/nowplaying")
        assert r.json()["state"]["source"] == "spotify"
        assert r.json()["state"]["active"] is False
        r = await c.get("/api/spotify/login")
        assert r.status_code == 302
        state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
        r = await c.get("/api/spotify/callback", params={"code": "c", "state": "nope"})
        assert r.status_code == 400
        r = await c.get("/api/spotify/callback", params={"code": "c", "state": state})
        assert r.status_code == 200 and "connected" in r.text
        assert (await c.get("/api/spotify/status")).json()["signed_in"] is True
        r = await c.get("/api/spotify/callback", params={"error": "access_denied"})
        assert r.status_code == 400 and "access_denied" in r.text
        r = await c.post("/api/spotify/logout")
        assert r.json()["signed_in"] is False


async def test_routes_are_localhost_only(spotify_app):
    async with client(spotify_app, LAN_CLIENT) as c:
        for path in ("/api/spotify/status", "/api/spotify/login", "/api/spotify/callback"):
            assert (await c.get(path)).status_code in (401, 403)


async def test_routes_conflict_when_spotify_is_not_the_source(tmp_path):
    app = create_app(make_settings(tmp_path))  # sim
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        async with client(app) as c:
            assert (await c.get("/api/spotify/status")).status_code == 409
    finally:
        await ctx.__aexit__(None, None, None)
