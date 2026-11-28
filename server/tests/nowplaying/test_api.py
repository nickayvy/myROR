"""HTTP + WebSocket surface, with no database (Now Playing needs none)."""

import httpx
import pytest
from fastapi.testclient import TestClient

from mirror_api.app import create_app
from mirror_api.config import Settings
from tests.conftest import LAN_CLIENT, LOCAL_CLIENT


def make_settings(tmp_path, **kw):
    return Settings(_env_file=None, app_env="dev", database_url="", storage_backend="local",
                    local_data_dir=tmp_path / "data", llm="fake", hardware="mock",
                    phone_dist_dir=tmp_path / "none", **kw)


@pytest.fixture
async def started(tmp_path):
    app = create_app(make_settings(tmp_path))
    ctx = app.router.lifespan_context(app)
    await ctx.__aenter__()
    yield app
    await ctx.__aexit__(None, None, None)


def client(app, peer=LOCAL_CLIENT):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=peer),
                             base_url="http://mirror.test")


async def test_snapshot_control_and_artwork(started):
    async with client(started) as c:
        r = await c.get("/api/nowplaying")
        assert r.status_code == 200
        body = r.json()
        assert body["state"]["source"] == "sim" and body["state"]["active"]
        v = body["state"]["version"]
        r = await c.post("/api/nowplaying/control", json={"action": "toggle"})
        assert r.json()["playback"]["state"] == "paused"
        assert r.json()["version"] > v
        r = await c.post("/api/nowplaying/control", json={"action": "next"})
        assert r.json()["track"]["title"] == "Morning Static"
        r = await c.post("/api/nowplaying/control", json={"action": "seek"})
        assert r.status_code == 422
        art = r = await c.get(body["state"]["track"]["artwork_url"])
        assert art.status_code == 200
        assert art.headers["content-type"].startswith("image/svg+xml")
        assert "immutable" in art.headers["cache-control"]
        assert (await c.get("/api/nowplaying/artwork/" + "0" * 64 + ".png")).status_code == 404
        assert (await c.get("/api/nowplaying/artwork/../../etc")).status_code == 404


async def test_lab_route_validates(started):
    async with client(started) as c:
        r = await c.post("/api/nowplaying/lab", json={"preset": "lossy"})
        assert r.status_code == 200 and r.json()["preset"] == "lossy"
        assert (await c.post("/api/nowplaying/lab", json={"preset": "x"})).status_code == 422
        assert (await c.post("/api/nowplaying/lab", json={"loss_pct": 99})).status_code == 422


async def test_lan_needs_token_but_artwork_does_not(started):
    async with client(started) as local:
        url = (await local.get("/api/nowplaying")).json()["state"]["track"]["artwork_url"]
    async with client(started, LAN_CLIENT) as c:
        assert (await c.get("/api/nowplaying")).status_code == 401
        assert (await c.get(url)).status_code == 200


async def test_off_and_airplay_modes_refuse_control(tmp_path):
    for mode in ("off", "airplay"):
        s = make_settings(tmp_path, nowplaying_source=mode,
                          shairport_metadata_pipe=tmp_path / f"{mode}.pipe")
        app = create_app(s)
        ctx = app.router.lifespan_context(app)
        await ctx.__aenter__()
        try:
            async with client(app) as c:
                st = (await c.get("/api/nowplaying")).json()["state"]
                assert st["source"] == mode and not st["active"]
                r = await c.post("/api/nowplaying/control", json={"action": "play"})
                assert r.status_code == 409
        finally:
            await ctx.__aexit__(None, None, None)


def test_websocket_time_sync_and_report(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc, tc.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_json({"type": "subscribe", "topics": ["nowplaying", "bogus", 3]})
        first = ws.receive_json()
        assert first["type"] == "nowplaying.state" and first["data"]["source"] == "sim"
        ws.send_json({"type": "time.sync", "t0": 123.0})
        while True:
            m = ws.receive_json()
            if m["type"] == "time.sync":
                break
        assert m["data"]["t0"] == 123.0 and m["data"]["t2"] >= m["data"]["t1"]
        ws.send_json({"type": "time.sync", "t0": "nope"})  # ignored, connection survives
        ws.send_json({"type": "time.report", "rtt_ms": 1.5, "offset_ms": float("nan")})
        ws.send_json({"type": "ping"})
        while ws.receive_json()["type"] != "pong":
            pass
        links = [d for d in app.state.services.netmon.registry.snapshot(0)
                 if d.kind == "mirror"]
        assert links and links[0].rtt_ms == 1.5 and links[0].offset_ms is None


def test_unsubscribed_clients_get_no_nowplaying_events(tmp_path):
    import time

    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc, tc.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "hello"
        time.sleep(1.5)  # at least one stats tick and a few lab changes could have fired
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"  # nothing queued ahead of it
