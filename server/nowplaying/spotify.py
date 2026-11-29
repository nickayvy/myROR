"""Spotify as a Now Playing source: the mirror asks Spotify's Web API what the user is
playing, so the audio stays on the phone (or wherever Spotify plays) and nothing streams
to the mirror.

Sign-in is OAuth 2 Authorization Code with PKCE (no client secret), once:

    1. GET /api/spotify/login     (localhost only) -> 302 to accounts.spotify.com
    2. the user approves          -> 302 to SPOTIFY_REDIRECT_URI (http://127.0.0.1:8000/...)
    3. GET /api/spotify/callback  exchanges the code for tokens, saved to
                                  <LOCAL_DATA_DIR>/spotify/token.json (mode 0600)

Spotify only allows plain-http redirects to loopback IP literals, so step 1 is opened in a
browser on the Pi or through an SSH tunnel (`ssh -L 8000:127.0.0.1:8000 pi`). Refresh
tokens last six months (refreshing does not extend them); after that `needs_login` is set
and the user signs in again.

Polling: GET /v1/me/player every POLL_PLAYING_S while playing (or sooner, at the end of the
track) and every POLL_IDLE_S otherwise. Nothing is requested until the user has signed in.
State changes are only broadcast when the track, play state or position (a seek) changes,
so a steady song costs no WebSocket traffic.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hashlib
import json
import logging
import os
import secrets
import time
from collections import OrderedDict
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import httpx

from nowplaying.artwork import ArtworkStore
from nowplaying.model import Peer, Playback, StreamStats, Track, now_ms

log = logging.getLogger(__name__)

AUTHORIZE_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"  # noqa: S105 - a URL, not a secret
PLAYER_URL = "https://api.spotify.com/v1/me/player"
SCOPES = "user-read-playback-state user-read-currently-playing"

POLL_PLAYING_S = 3.0
POLL_IDLE_S = 15.0
POLL_ERROR_S = 30.0
PAUSED_HIDE_S = 300.0  # hide the card after this long paused
SEEK_TOLERANCE_MS = 2000.0
LOGIN_TTL_S = 600.0
REFRESH_MARGIN_S = 60.0
HTTP_TIMEOUT_S = 10.0
ART_TARGET_PX = 300


class SpotifyAuthError(Exception):
    """Sign-in failed, or the refresh token is no longer valid."""


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def pkce_pair() -> tuple[str, str]:
    """(code_verifier, code_challenge) per RFC 7636, S256."""
    verifier = _b64url(secrets.token_bytes(64))  # 86 chars, within 43..128
    challenge = _b64url(hashlib.sha256(verifier.encode()).digest())
    return verifier, challenge


class SpotifyAuth:
    def __init__(self, client_id: str, redirect_uri: str, token_path: Path,
                 http: httpx.AsyncClient) -> None:
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.token_path = Path(token_path)
        self.http = http
        self._pending: dict[str, tuple[str, float]] = {}  # state -> (verifier, created)
        self.tokens: dict[str, Any] | None = self._load()
        self.needs_login = self.tokens is None
        self.error = ""
        self._lock = asyncio.Lock()

    # -- storage ---------------------------------------------------------------

    def _load(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.token_path.read_text())
        except (OSError, ValueError):
            return None
        return data if isinstance(data, dict) and data.get("refresh_token") else None

    def _save(self) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.token_path.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(self.tokens, f)
        os.replace(tmp, self.token_path)

    def forget(self) -> None:
        self.tokens = None
        self.needs_login = True
        with contextlib.suppress(OSError):
            self.token_path.unlink()

    # -- sign-in -----------------------------------------------------------------

    def login_url(self) -> str:
        now = time.monotonic()
        self._pending = {s: v for s, v in self._pending.items() if now - v[1] < LOGIN_TTL_S}
        verifier, challenge = pkce_pair()
        state = secrets.token_urlsafe(24)
        self._pending[state] = (verifier, now)
        q = {"client_id": self.client_id, "response_type": "code",
             "redirect_uri": self.redirect_uri, "scope": SCOPES, "state": state,
             "code_challenge_method": "S256", "code_challenge": challenge}
        return f"{AUTHORIZE_URL}?{urlencode(q)}"

    async def complete(self, code: str, state: str) -> None:
        entry = self._pending.pop(state, None)
        if entry is None or time.monotonic() - entry[1] > LOGIN_TTL_S:
            raise SpotifyAuthError("This sign-in link expired or was already used. Start again.")
        data = {"grant_type": "authorization_code", "code": code,
                "redirect_uri": self.redirect_uri, "client_id": self.client_id,
                "code_verifier": entry[0]}
        await self._token_request(data)

    async def _token_request(self, data: dict[str, str]) -> None:
        r = await self.http.post(TOKEN_URL, data=data)
        if r.status_code != 200:
            try:
                err = r.json().get("error", "")
            except ValueError:
                err = ""
            if err == "invalid_grant" and data["grant_type"] == "refresh_token":
                self.forget()
                self.error = "Spotify sign-in expired; sign in again"
            raise SpotifyAuthError(f"token request failed: {r.status_code} {err}".strip())
        body = r.json()
        old_refresh = (self.tokens or {}).get("refresh_token")
        self.tokens = {
            "access_token": body["access_token"],
            # Spotify may rotate the refresh token; keep the old one if it doesn't
            "refresh_token": body.get("refresh_token") or old_refresh,
            "expires_at": time.time() + float(body.get("expires_in", 3600)),
        }
        self.needs_login = False
        self.error = ""
        self._save()

    async def access_token(self, force_refresh: bool = False) -> str:
        async with self._lock:
            if not self.tokens:
                raise SpotifyAuthError("not signed in")
            fresh = time.time() < float(self.tokens.get("expires_at", 0)) - REFRESH_MARGIN_S
            if force_refresh or not fresh or not self.tokens.get("access_token"):
                await self._token_request({"grant_type": "refresh_token",
                                           "refresh_token": self.tokens["refresh_token"],
                                           "client_id": self.client_id})
            return self.tokens["access_token"]  # type: ignore[index]


def _pick_image(images: list[dict[str, Any]] | None) -> str | None:
    if not images:
        return None
    def score(img: dict[str, Any]) -> float:
        w = img.get("width") or ART_TARGET_PX
        return abs(w - ART_TARGET_PX)
    return min(images, key=score).get("url")


def parse_player(body: dict[str, Any]) -> tuple[Track, bool, float, str, str, str | None]:
    """(track, is_playing, progress_ms, item_id, device_name, image_url) from /v1/me/player."""
    item = body.get("item") or {}
    kind = body.get("currently_playing_type") or item.get("type") or ""
    if kind == "episode" or item.get("type") == "episode":
        show = item.get("show") or {}
        track = Track(title=item.get("name", ""), artist=show.get("publisher", ""),
                      album=show.get("name", ""), duration_ms=item.get("duration_ms"))
        image = _pick_image(item.get("images") or show.get("images"))
    elif kind == "ad":
        track = Track(title="Advertisement", artist="Spotify")
        image = None
    else:
        album = item.get("album") or {}
        track = Track(title=item.get("name", ""),
                      artist=", ".join(a.get("name", "") for a in item.get("artists") or []),
                      album=album.get("name", ""), duration_ms=item.get("duration_ms"))
        image = _pick_image(album.get("images"))
    device = (body.get("device") or {}).get("name", "")
    item_id = item.get("id") or item.get("uri") or f"{track.title}|{track.artist}"
    return (track, bool(body.get("is_playing")), float(body.get("progress_ms") or 0),
            str(item_id), device, image)


class SpotifySource:
    name = "spotify"
    transport_label = "Spotify Web API"
    observes_traffic = False  # metadata only: silence proves nothing about the phone

    def __init__(self, client_id: str, redirect_uri: str, token_path: Path,
                 artwork: ArtworkStore, on_change: Callable[[], None],
                 http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(timeout=HTTP_TIMEOUT_S)
        self._own_http = http is None
        self.auth = SpotifyAuth(client_id, redirect_uri, token_path, self.http)
        self.artwork = artwork
        self.on_change = on_change
        self.track = Track()
        self.playback = Playback()
        self.device = ""
        self.item_id = ""
        self._paused_since: float | None = None
        self._hidden = False
        self._art: OrderedDict[str, str] = OrderedDict()  # image url -> artwork path
        self._wake = asyncio.Event()
        self._task: asyncio.Task | None = None
        self.error = ""
        self.polls = 0
        self.rtt_ms: float | None = None
        self.rtt_history: list[float] = []
        self.last_poll_ms: float | None = None

    # -- lifecycle ---------------------------------------------------------------

    async def start(self) -> None:
        if not self.auth.client_id:
            self.error = "SPOTIFY_CLIENT_ID is not set"
            log.warning("now playing: %s; the Spotify card stays hidden", self.error)
        self._task = asyncio.create_task(self._run(), name="nowplaying.spotify")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        if self._own_http:
            await self.http.aclose()

    def wake(self) -> None:
        """Poll now (after sign-in)."""
        self._wake.set()

    # -- views -------------------------------------------------------------------

    @property
    def active(self) -> bool:
        if self.playback.state == "playing":
            return True
        return self.playback.state == "paused" and not self._hidden

    def peer(self) -> Peer:
        return Peer(name=self.device, agent="Spotify")

    def traffic_seen(self) -> bool:
        return False

    def stats(self) -> StreamStats:
        if self.auth.needs_login:
            note = self.auth.error or "Not signed in to Spotify yet"
        else:
            note = self.error or "Audio plays on your phone; the mirror only polls Spotify"
        return StreamStats(transport=self.transport_label, codec="", rtt_ms=self.rtt_ms,
                           history_kbps=[], note=note)

    def status(self) -> dict[str, Any]:
        return {"configured": bool(self.auth.client_id), "signed_in": not self.auth.needs_login,
                "redirect_uri": self.auth.redirect_uri, "error": self.auth.error or self.error,
                "polls": self.polls, "api_rtt_ms": self.rtt_ms, "device": self.device,
                "playing": self.playback.state == "playing"}

    # -- polling -----------------------------------------------------------------

    async def _run(self) -> None:
        while True:
            delay = POLL_ERROR_S
            if self.auth.client_id and not self.auth.needs_login:
                try:
                    delay = await self.poll()
                    self.error = ""
                except asyncio.CancelledError:
                    raise
                except SpotifyAuthError as e:
                    self.error = str(e)
                    log.warning("spotify: %s", e)
                    self.clear()
                except (httpx.HTTPError, ValueError, KeyError) as e:
                    self.error = f"Spotify unreachable: {type(e).__name__}"
                    log.warning("spotify poll failed: %s", e)
                except Exception:  # noqa: BLE001 - never let the poller die
                    self.error = "Spotify poll failed"
                    log.exception("spotify poll failed")
            else:
                # not configured or signed out: never poll; /callback wakes us after sign-in
                delay = 3600.0
            self._wake.clear()
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=delay)

    async def poll(self) -> float:
        """One request; returns seconds until the next one."""
        token = await self.auth.access_token()
        r = await self._get_player(token)
        if r.status_code == 401:
            token = await self.auth.access_token(force_refresh=True)
            r = await self._get_player(token)
        self.polls += 1
        if r.status_code == 429:
            return max(POLL_IDLE_S, float(r.headers.get("Retry-After", "30") or 30))
        if r.status_code == 204 or (r.status_code == 200 and not r.content):
            self.clear()
            return POLL_IDLE_S
        if r.status_code != 200:
            self.error = f"Spotify answered {r.status_code}"
            return POLL_ERROR_S
        await self._apply(r.json())
        if self.playback.state == "playing" and self.track.duration_ms:
            left_s = (self.track.duration_ms - self.playback.position_ms) / 1000.0
            return max(0.5, min(POLL_PLAYING_S, left_s + 0.5))
        return POLL_PLAYING_S if self.playback.state == "playing" else POLL_IDLE_S

    async def _get_player(self, token: str) -> httpx.Response:
        t0 = time.perf_counter()
        r = await self.http.get(PLAYER_URL, params={"additional_types": "track,episode"},
                                headers={"Authorization": f"Bearer {token}"})
        rtt = (time.perf_counter() - t0) * 1000.0
        self.rtt_ms = round(rtt, 1)
        self.rtt_history = (self.rtt_history + [self.rtt_ms])[-60:]
        self.last_poll_ms = now_ms()
        return r

    async def _apply(self, body: dict[str, Any]) -> None:
        track, playing, progress, item_id, device, image = parse_player(body)
        if not body.get("item") and body.get("currently_playing_type") != "ad":
            self.clear()
            return
        rtt = self.rtt_ms or 0.0
        anchor = now_ms() - rtt / 2.0
        state = "playing" if playing else "paused"
        changed = False
        if item_id != self.item_id or track != self._without_art(self.track):
            self.item_id = item_id
            track.artwork_url = await self._artwork(image)
            self.track = track
            changed = True
        elif self.track.artwork_url is None and image:
            url = await self._artwork(image)
            if url:
                self.track = self.track.model_copy(update={"artwork_url": url})
                changed = True
        expected = self.playback.position_at(anchor)
        if (changed or state != self.playback.state
                or abs(expected - progress) > SEEK_TOLERANCE_MS):
            self.playback = Playback(state=state, position_ms=progress, anchor_ms=anchor)
            changed = True
        if device != self.device:
            self.device = device
            changed = True
        if playing:
            self._paused_since = None
            if self._hidden:
                self._hidden = False
                changed = True
        else:
            if self._paused_since is None:
                self._paused_since = time.monotonic()
            hide = time.monotonic() - self._paused_since > PAUSED_HIDE_S
            if hide != self._hidden:
                self._hidden = hide
                changed = True
        if changed:
            self.on_change()

    @staticmethod
    def _without_art(t: Track) -> Track:
        return t.model_copy(update={"artwork_url": None})

    def clear(self) -> None:
        """Nothing is playing (or signed out): hide the card."""
        if self.playback.state != "stopped" or self.item_id:
            self.playback = Playback(state="stopped")
            self.track = Track()
            self.item_id = ""
            self._paused_since = None
            self._hidden = False
            self.on_change()

    async def _artwork(self, url: str | None) -> str | None:
        if not url:
            return None
        if url in self._art:
            path = self._art[url]
            # the store may have evicted it; check before reusing
            if self.artwork.get(path.rsplit("/", 1)[-1]) is not None:
                self._art.move_to_end(url)
                return path
            del self._art[url]
        try:
            r = await self.http.get(url)
            r.raise_for_status()
        except httpx.HTTPError as e:
            log.info("spotify artwork %s: %s", url, e)
            return None
        ctype = r.headers.get("content-type", "").split(";")[0].strip() or None
        path = self.artwork.put(r.content, ctype if ctype and ctype.startswith("image/")
                                and ctype != "image/svg+xml" else None)
        self._art[url] = path
        while len(self._art) > 32:
            self._art.popitem(last=False)
        return path
