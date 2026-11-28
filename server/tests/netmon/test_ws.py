"""Heartbeat protocol and the netmon topic over a real WebSocket (no database)."""

import time

from fastapi.testclient import TestClient

from mirror_api.app import create_app
from tests.conftest import LOCAL_CLIENT
from tests.nowplaying.test_api import make_settings


def recv_until(ws, type_):
    while True:
        m = ws.receive_json()
        if m["type"] == type_:
            return m


def test_heartbeat_ack_and_registry(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc:
        with tc.websocket_connect("/ws") as ws:
            assert ws.receive_json()["type"] == "hello"
            ws.send_json({"type": "heartbeat", "seq": 1, "t": 123.0, "name": "NetPulse"})
            ack = recv_until(ws, "heartbeat.ack")["data"]
            assert ack["seq"] == 1 and ack["t"] == 123.0 and ack["server_ms"] > 0
            ws.send_json({"type": "heartbeat", "seq": float("nan"), "t": "x"})
            ack = recv_until(ws, "heartbeat.ack")["data"]
            assert ack["seq"] is None and ack["t"] is None
            reg = app.state.services.netmon.registry
            mine = [d for d in reg.snapshot(time.time() * 1000) if d.name == "NetPulse"]
            assert mine and mine[0].state == "alive" and mine[0].beats == 2
            link_id = mine[0].id
        # clean close: left
        app.state.services.netmon.registry.evaluate(time.time() * 1000)
        assert reg.devices[link_id].ended == "left"


def test_ids_unique_across_reconnects(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc:
        for _ in range(3):
            with tc.websocket_connect("/ws") as ws:
                ws.receive_json()
        ids = list(app.state.services.netmon.registry.devices)
        assert len(ids) == len(set(ids)) >= 3


def test_snapshot_on_subscribe_then_samples(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc, tc.websocket_connect("/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "subscribe", "topics": ["netmon"]})
        snap = recv_until(ws, "netmon.snapshot")["data"]
        assert "history" in snap and isinstance(snap["devices"], list)
        sample = recv_until(ws, "netmon.sample")["data"]  # needs two reads: about 2 s
        assert sample["iface"] and sample["rx_kbps"] >= 0
        assert any(d["kind"] == "source" for d in sample["devices"])
        r = tc.get("/api/netmon")
        assert r.status_code == 200 and r.json()["history"]


def test_unsubscribed_get_no_netmon_events(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc, tc.websocket_connect("/ws") as ws:
        ws.receive_json()
        time.sleep(2.2)
        ws.send_json({"type": "ping"})
        assert ws.receive_json()["type"] == "pong"
