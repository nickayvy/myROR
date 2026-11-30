"""Remote access through a tunnel on the Pi (ops/pi/tailscale.md): a proxy on loopback must
never be mistaken for the mirror, and the pairing QR uses PHONE_BASE_URL."""

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from starlette.websockets import WebSocketDisconnect

from mirror_api.app import create_app
from tests.conftest import LOCAL_CLIENT
from tests.nowplaying.test_api import make_settings


def client(app, headers=None):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=LOCAL_CLIENT),
                             base_url="http://mirror.test", headers=headers or {})


@pytest.fixture
async def started(tmp_path):
    app = create_app(make_settings(tmp_path, phone_base_url="https://mirror.tail1234.ts.net/"))
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    yield app
    await ctx.__aexit__(None, None, None)


@pytest.mark.parametrize("header", [
    {"X-Forwarded-For": "100.101.102.103"},
    {"Forwarded": "for=100.101.102.103"},
    {"X-Real-IP": "100.101.102.103"},
    {"Tailscale-User-Login": "someone@example.com"},
])
async def test_loopback_with_proxy_headers_is_not_the_mirror(started, header):
    async with client(started, header) as c:
        assert (await c.get("/api/nowplaying")).status_code == 401
        assert (await c.post("/api/pair/code")).status_code in (401, 403)
    async with client(started) as c:  # the real mirror, no proxy headers
        assert (await c.get("/api/nowplaying")).status_code == 200


def test_proxied_websocket_must_authenticate(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc:
        with tc.websocket_connect("/ws", headers={"X-Forwarded-For": "100.64.0.9"}) as ws:
            ws.send_json({"type": "auth", "token": "nope"})
            # treated as a phone: a bad token is refused, never greeted as the mirror
            with pytest.raises(WebSocketDisconnect) as e:
                ws.receive_json()
            assert e.value.code == 4401


async def test_pair_qr_uses_phone_base_url(started):
    async with client(started) as c:
        r = await c.post("/api/pair/code")
        assert r.status_code == 200
        assert r.json()["pair_url"].startswith("https://mirror.tail1234.ts.net/pair?code=")
        r = await c.post("/api/pair/code", json={"base_url": "http://192.168.1.20:8000"})
        assert r.json()["pair_url"].startswith("http://192.168.1.20:8000/pair?code=")


@pytest.mark.parametrize("bad", ["mirror.ts.net", "ftp://x", "https://x/path", "https://a b"])
def test_phone_base_url_validated(tmp_path, bad):
    with pytest.raises(ValidationError):
        make_settings(tmp_path, phone_base_url=bad)
