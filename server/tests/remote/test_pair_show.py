"""POST /api/pair/show and /api/pair/hide: put the pairing QR on the mirror on demand."""

import httpx
from fastapi.testclient import TestClient

from mirror_api.app import create_app
from tests.conftest import LAN_CLIENT, LOCAL_CLIENT
from tests.nowplaying.test_api import make_settings


def recv_until(ws, type_):
    while True:
        m = ws.receive_json()
        if m["type"] == type_:
            return m


def test_show_and_hide_reach_the_mirror(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc, tc.websocket_connect("/ws") as mirror:
        assert mirror.receive_json()["type"] == "hello"
        r = tc.post("/api/pair/show")
        assert r.status_code == 200 and r.json() == {"shown": 1}
        assert recv_until(mirror, "pair.show")["type"] == "pair.show"
        r = tc.post("/api/pair/hide")
        assert r.json() == {"shown": 1}
        assert recv_until(mirror, "pair.hide")["type"] == "pair.hide"


def test_show_reports_no_mirror(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc:
        assert tc.post("/api/pair/show").json() == {"shown": 0}


async def test_lan_needs_a_token(tmp_path):
    app = create_app(make_settings(tmp_path))
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=LAN_CLIENT),
                                     base_url="http://mirror.test") as c:
            assert (await c.post("/api/pair/show")).status_code == 401
            assert (await c.post("/api/pair/hide")).status_code == 401
            # proxied through something on the Pi: still not the mirror
        async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app, client=LOCAL_CLIENT),
                base_url="http://mirror.test",
                headers={"X-Forwarded-For": "100.64.0.9"}) as c:
            assert (await c.post("/api/pair/show")).status_code == 401
    finally:
        await ctx.__aexit__(None, None, None)
