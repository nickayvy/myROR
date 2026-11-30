"""Spotify sign-in for the Now Playing card (NOWPLAYING_SOURCE=spotify). Localhost only:
the tokens can only be set from the Pi itself, or through an SSH tunnel to it, because
Spotify accepts plain-http redirects only to 127.0.0.1.

GET  /api/spotify/status     {"configured", "signed_in", "redirect_uri", "error", ...}
GET  /api/spotify/login      302 to Spotify's consent page
GET  /api/spotify/callback   Spotify redirects here; stores the tokens, starts polling
POST /api/spotify/logout     forget the tokens (the card hides)
"""

from __future__ import annotations

import html

from fastapi import APIRouter, HTTPException, status
from fastapi.responses import HTMLResponse, RedirectResponse

from mirror_api.deps import ServicesDep
from nowplaying import get_service

AUTH = "localhost"
router = APIRouter(prefix="/api/spotify", tags=["spotify"])


def _source(services):
    svc = get_service(services)
    if svc.mode != "spotify" or svc.source is None:
        raise HTTPException(status.HTTP_409_CONFLICT,
                            "Spotify is not the Now Playing source (set NOWPLAYING_SOURCE=spotify)")
    return svc.source


def _page(title: str, body: str, code: int = 200) -> HTMLResponse:
    doc = (
        "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
        f"<title>{html.escape(title)}</title>"
        "<body style='font:16px system-ui;max-width:32em;margin:3em auto;padding:0 1em'>"
        f"<h1 style='font-size:1.4em'>{html.escape(title)}</h1><p>{html.escape(body)}</p>"
    )
    return HTMLResponse(doc, status_code=code)


@router.get("/status")
async def spotify_status(services: ServicesDep) -> dict:
    return _source(services).status()


@router.get("/login")
async def spotify_login(services: ServicesDep) -> RedirectResponse:
    src = _source(services)
    if not src.auth.client_id:
        raise HTTPException(status.HTTP_409_CONFLICT, "SPOTIFY_CLIENT_ID is not set")
    return RedirectResponse(src.auth.login_url(), status_code=302)


@router.get("/callback", response_class=HTMLResponse)
async def spotify_callback(services: ServicesDep, code: str = "", state: str = "",
                           error: str = "") -> HTMLResponse:
    from nowplaying.spotify import SpotifyAuthError

    src = _source(services)
    if error:
        return _page("Spotify not connected", f"Spotify said: {error}. You can try again.", 400)
    if not code or not state:
        return _page("Spotify not connected", "The sign-in reply was incomplete.", 400)
    try:
        await src.auth.complete(code, state)
    except SpotifyAuthError as e:
        return _page("Spotify not connected", str(e), 400)
    src.wake()
    return _page("Spotify connected",
                 "The mirror will now show what you play on Spotify. You can close this tab.")


@router.post("/logout")
async def spotify_logout(services: ServicesDep) -> dict:
    src = _source(services)
    src.auth.forget()
    src.clear()
    src.wake()
    return src.status()
