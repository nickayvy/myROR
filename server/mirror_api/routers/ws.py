"""WS /ws. The mirror connects from localhost and is accepted at once. A phone sends
{"type": "auth", "token": "<device token>"} as its first message within 5 s (the
token stays out of URLs and access logs). The server replies {"type": "hello"}.

Clock sync (NTP-style, used by the Now Playing progress bar and its link stats): a client
sends {"type": "time.sync", "t0": <its clock, ms>} and gets "time.sync" with data
{"t0", "t1": server receive ms, "t2": server send ms}. With t3 = its receive time:
offset = ((t1 - t0) + (t2 - t3)) / 2, rtt = (t3 - t0) - (t2 - t1). It may then send
{"type": "time.report", "rtt_ms", "offset_ms"} (its best sample), shown to every client
in nowplaying.stats.clients.

Heartbeats (network panel, see netmon/): {"type": "heartbeat", "seq": n, "t": <client ms>}
every 2 s, answered with "heartbeat.ack" {seq, t, server_ms, id} (id: this connection in the
device list) so the client can time the
round trip and notice a dead mirror. The first heartbeat arms a φ-accrual failure
detector for this connection. Only heartbeats feed it: other messages (time.sync bursts)
would distort the learned rhythm. A local
client (the mirror) may label itself with "name". Closing the socket cleanly (1000/1001)
marks the device "left"; any other ending marks it "down".
"""

from __future__ import annotations

import asyncio
import contextlib
import math

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from mirror_api.auth import AuthUnavailable
from mirror_api.deps import is_local
from mirror_api.ws import WsClient
from netmon import get_netmon
from netmon.heartbeat import mono_ms
from nowplaying import get_service
from nowplaying.model import now_ms

AUTH = "none"
router = APIRouter(tags=["ws"])
AUTH_TIMEOUT_S = 5.0
TOPICS = {"nowplaying", "netmon"}
CLEAN_CLOSE = {1000, 1001, 1005}  # 1005: JS `ws.close()` with no code
MIN_HEARTBEAT_GAP_MS = 250.0


@router.websocket("/ws")
async def websocket(ws: WebSocket) -> None:
    services = ws.app.state.services
    hub, auth = services.hub, services.auth
    await ws.accept()
    if is_local(ws):
        client = WsClient(ws, "mirror")
        name = "Mirror"
    else:
        try:
            msg = await asyncio.wait_for(ws.receive_json(), AUTH_TIMEOUT_S)
            is_auth = isinstance(msg, dict) and msg.get("type") == "auth"
            token = msg.get("token") if is_auth else None
            device = await auth.authenticate(token if isinstance(token, str) else "")
        except (TimeoutError, WebSocketDisconnect, ValueError, KeyError, AuthUnavailable):
            device = None
        if device is None or device.kind == "shortcut":
            with contextlib.suppress(Exception):
                await ws.close(code=4401)
            return
        client = WsClient(ws, "phone", device_id=str(device.id))
        name = device.name or "Phone"
    hub.add(client)
    await hub.send(client, "hello", {"kind": client.kind})
    netmon = get_netmon(services)
    link_id = netmon.new_id(client.kind, client.device_id)
    netmon.registry.join(link_id, client.kind, name, mono_ms())
    last_hb = 0.0
    clean = False
    try:
        while True:
            msg = await ws.receive_json()
            t1 = now_ms()
            kind = msg.get("type") if isinstance(msg, dict) else None
            if kind == "heartbeat":
                hb_t = mono_ms()
                if hb_t - last_hb >= MIN_HEARTBEAT_GAP_MS:  # a client sends one every 2 s
                    last_hb = hb_t  # a flood must not teach the detector a 1 ms rhythm
                    netmon.registry.beat(link_id, hb_t)
                label = msg.get("name")
                if client.kind == "mirror" and isinstance(label, str):
                    netmon.registry.rename(link_id, label.strip()[:40])
                seq, t = msg.get("seq"), msg.get("t")
                await hub.send(client, "heartbeat.ack", {
                    "seq": seq if _finite(seq) else None, "t": t if _finite(t) else None,
                    "server_ms": now_ms(), "id": link_id})
            if kind == "ping":
                await hub.send(client, "pong")
            elif kind in ("subscribe", "unsubscribe"):
                topics = msg.get("topics")
                if isinstance(topics, list):
                    names = {t for t in topics if isinstance(t, str) and t in TOPICS}
                    if kind == "subscribe":
                        client.topics |= names
                    else:
                        client.topics -= names
                    if kind == "subscribe" and "netmon" in names:
                        await hub.send(client, "netmon.snapshot",
                                       netmon.snapshot().model_dump(mode="json"))
                    if kind == "subscribe" and "nowplaying" in names:
                        # a fresh subscriber gets the current picture at once
                        svc = get_service(services)
                        await hub.send(client, "nowplaying.state",
                                       svc.snapshot().model_dump(mode="json"))
            elif kind == "time.sync":
                t0 = msg.get("t0")
                if _finite(t0):  # NaN/Infinity are not valid JSON for the client to parse
                    await hub.send(client, "time.sync", {"t0": t0, "t1": t1, "t2": now_ms()})
            elif kind == "time.report":
                netmon.registry.link(link_id, _num(msg.get("rtt_ms")), _num(msg.get("offset_ms")))
    except WebSocketDisconnect as e:
        clean = e.code in CLEAN_CLOSE
    except (ValueError, RuntimeError, KeyError):
        pass  # KeyError: a binary frame where we only speak JSON text
    finally:
        hub.remove(client)
        netmon.registry.end(link_id, clean=clean)
        with contextlib.suppress(Exception):  # no-op when the peer already left
            await ws.close(code=1003)


def _finite(v) -> bool:
    return (not isinstance(v, bool) and isinstance(v, int | float)
            and math.isfinite(v) and abs(v) < 1e300)


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    if v != v or abs(v) > 1e9:  # NaN or absurd
        return None
    return round(float(v), 2)
