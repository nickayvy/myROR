"""Now Playing on the mirror: what the phone is playing, plus live stream measurements.

Sources: `lab` (simulated stream over a real loopback UDP path with an emulated link,
the default with mock hardware), `shairport` (AirPlay 2 via shairport-sync on the Pi) and
`spotify` (Spotify's Web API; the audio stays on the phone).
See service.py for the WebSocket events and routers/nowplaying.py for the HTTP API.
"""

from nowplaying.service import NowPlayingService, get_service

__all__ = ["NowPlayingService", "get_service"]
