"""WS /ws. The mirror connects from localhost and is accepted at once. A phone sends
{"type": "auth", "token": "<device token>"} as its first message within 5 s (the
token stays out of URLs and access logs). The server replies {"type": "hello"}.

Clock sync (NTP-style, used by the Now Playing progress bar and its link stats): a client
sends {"type": "time.sync", "t0": <its clock, ms>} and gets "time.sync" with data
{"t0", "t1": server receive ms, "t2": server send ms}. With t3 = its receive time:
offset = ((t1 - t0) + (t2 - t3)) / 2, rtt = (t3 - t0) - (t2 - t1). It may then send
{"type": "time.report", "rtt_ms", "offset_ms"} (its best sample), shown to every client
in nowplaying.stats.clients.
"""

from __future__ import annotations

import asyncio
import contextlib

from fastapi import APIRouter, WebSocket, WebSocketDisconnect

from mirror_api.auth import AuthUnavailable
from mirror_api.deps import is_local
from mirror_api.ws import WsClient
from nowplaying import get_service
from nowplaying.model import now_ms

AUTH = "none"
router = APIRouter(tags=["ws"])
AUTH_TIMEOUT_S = 5.0
TOPICS = {"nowplaying"}


@router.websocket("/ws")
async def websocket(ws: WebSocket) -> None:
    services = ws.app.state.services
    hub, auth = services.hub, services.auth
    await ws.accept()
    if is_local(ws):
        client = WsClient(ws, "mirror")
    else:
        try:
            msg = await asyncio.wait_for(ws.receive_json(), AUTH_TIMEOUT_S)
            is_auth = isinstance(msg, dict) and msg.get("type") == "auth"
            token = msg.get("token") if is_auth else None
            device = await auth.authenticate(token or "")
        except (TimeoutError, WebSocketDisconnect, ValueError, AuthUnavailable):
            device = None
        if device is None or device.kind == "shortcut":
            with contextlib.suppress(Exception):
                await ws.close(code=4401)
            return
        client = WsClient(ws, "phone", device_id=str(device.id))
    hub.add(client)
    await hub.send(client, "hello", {"kind": client.kind})
    link_id = f"{client.kind}-{(client.device_id or format(id(client), 'x'))[-6:]}"
    try:
        while True:
            msg = await ws.receive_json()
            t1 = now_ms()
            kind = msg.get("type") if isinstance(msg, dict) else None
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
                    if kind == "subscribe" and "nowplaying" in names:
                        # a fresh subscriber gets the current picture at once
                        svc = get_service(services)
                        await hub.send(client, "nowplaying.state",
                                       svc.snapshot().model_dump(mode="json"))
            elif kind == "time.sync":
                t0 = msg.get("t0")
                if isinstance(t0, int | float):
                    await hub.send(client, "time.sync", {"t0": t0, "t1": t1, "t2": now_ms()})
            elif kind == "time.report":
                get_service(services).record_link(
                    client.kind, link_id, _num(msg.get("rtt_ms")), _num(msg.get("offset_ms")))
    except (WebSocketDisconnect, ValueError, RuntimeError):
        pass
    finally:
        hub.remove(client)
        nowplaying = getattr(services, "nowplaying", None)
        if nowplaying is not None:
            nowplaying.forget_link(link_id)


def _num(v) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float):
        return None
    if v != v or abs(v) > 1e9:  # NaN or absurd
        return None
    return round(float(v), 2)
