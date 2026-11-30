# Now Playing (nowplaying/)

The mirror shows what the phone is playing, like the iOS lock-screen media card, with live
stream measurements under it. The phone gets a full player with a network panel.

```
 iPhone (any app) ──AirPlay 2──▶ shairport-sync on the Pi ──▶ speaker
                                   │ metadata pipe (FIFO)
                                   ▼
                              mirror-api ── nowplaying.state / .stats (WS topic) ──▶ mirror card
                                   ▲  ss -ti (kernel TCP_INFO for the AirPlay socket)   └─▶ phone
```

## Why AirPlay (research, 2026-11-28)

| Option | Works with | Audio crosses our network? | Verdict |
| --- | --- | --- | --- |
| Phone web app reads "now playing" | — | — | Not possible. iOS gives a web page no access to other apps' media sessions; a page's Media Session only covers its own `<audio>` |
| Spotify Web API `currently-playing` | Spotify only | No (metadata only, so no real bitrate) | Since Feb 2026 Development Mode needs Premium, allows 5 users and a reduced endpoint list. Fallback only |
| Spotify Connect receiver (librespot) | Spotify only | Yes, from Spotify's CDN | Single-app |
| **AirPlay 2 receiver (shairport-sync)** | **Every app on the iPhone** | **Yes, phone → Pi** | **Chosen.** Same metadata iOS shows on its own card; real traffic to measure |
| Phone uploads a local file | Local files only | Yes | Few people keep music files on an iPhone |

Consequence: **the mirror needs a speaker** (it becomes the AirPlay output). This is a hardware
decision for the user (e.g. a small I2S amp + speaker behind the glass, or a USB speaker); see
HANDOFF section 0. Without one, AirPlay still works but is silent.

## Sources (`NOWPLAYING_SOURCE`)

- `sim` (default with `HARDWARE=mock`): `lab.py`, the stream lab. Real UDP datagrams on
  loopback through an emulated link, so the whole measurement path runs without a phone.
- `airplay` (default with `HARDWARE=pi`): `shairport.py` reads the metadata pipe
  (`SHAIRPORT_METADATA_PIPE`) and `tcpinfo.py` samples the AirPlay TCP connection.
- `off`: no card.

## What is measured, and how

| Metric | Stream lab (UDP) | AirPlay (TCP) |
| --- | --- | --- |
| Bitrate | Bytes received in a 1 s sliding window at the receiver | `bytes_received` delta per second from `ss -tinH dst <phone>` |
| RTT | RTCP-style: receiver echoes the sender timestamp plus the delay since it arrived (LSR/DLSR) | Kernel smoothed RTT |
| Jitter | RFC 3550 interarrival jitter, J += (\|D\| − J)/16 | RTT variance (closest kernel analogue) |
| Loss | Expected − received from 16-bit sequence numbers extended across wrap (RFC 3550 A.1); fraction per report interval | TCP retransmits |
| Buffer, stalls | Playout clock starts 250 ms after the first packet; media ahead of it is the buffer, empty = underrun | — |
| Bitrate adaptation | Sender steps 320/256/160/96 kbps down on loss, a draining buffer or low throughput; up after 8 clean reports | Done by iOS itself |

The lab's link emulator (`NetEm`) applies Bernoulli or bursty (Gilbert-Elliott) loss, base
latency plus random jitter (which reorders packets) and a token-bucket bandwidth cap with a
bounded queue (tail drop). Presets: LAN, Far Wi-Fi, Congested, Lossy, Edge. The phone's
Network lab changes them live.

## Distributed-systems pieces

- **Topic pub/sub over the WebSocket hub.** `nowplaying.*` events go only to clients that sent
  `{"type":"subscribe","topics":["nowplaying"]}`; a new subscriber gets the current state at
  once; the 1 Hz stats loop idles when nobody is subscribed.
- **Versioned state.** Every change bumps `version`; clients drop older snapshots (a reconnect
  can deliver a snapshot after a newer event). Changes in one event-loop turn (a metadata
  bundle) coalesce into one broadcast.
- **No position streaming.** The server sends `position_ms` at `anchor_ms` (server clock);
  each client extrapolates locally. That needs each client's clock offset:
- **NTP-style clock sync.** `time.sync` probes give offset = ((t1 − t0) + (t2 − t3)) / 2 and
  rtt = (t3 − t0) − (t2 − t1); the lowest-RTT sample of a window wins (NTP's clock filter).
  Clients report their best sample, and `stats.clients` lists every subscriber's link.
- **Event delivery latency.** The phone shows server-send → screen time for stats events,
  using the offset above.

## Setting up AirPlay on the Pi [UNTESTED]

1. Build shairport-sync with AirPlay 2 (`--with-airplay-2`, plus `nqptp` running as a service)
   and metadata support (`--with-metadata`), per its README.
2. In `/etc/shairport-sync.conf`:
   ```
   general = { name = "Mirror"; };
   metadata = { enabled = "yes"; include_cover_art = "yes"; pipe_name = "/tmp/shairport-sync-metadata"; };
   ```
3. Run mirror-api with `NOWPLAYING_SOURCE=airplay` (the default with `HARDWARE=pi`), as a
   user that can read the pipe. Install `iproute2` for `ss`.
4. On the iPhone: Control Center → AirPlay → "Mirror".

Not yet verified on real hardware: that iOS music apps use AirPlay 2 *buffered* audio over TCP
to shairport-sync (so `ss` sees it), cover-art sizes, and `prgr` timing on a real stream.

## Spotify (`NOWPLAYING_SOURCE=spotify`)

The audio stays on the phone: the mirror polls Spotify's Web API (`GET /v1/me/player`) for
what is playing on any device. Title, artist, album, cover art and a locally run progress
bar; no stream is measured, so the stats show only the API round trip. Chosen by the user
on 2026-11-28 because AirPlay moves the sound to the mirror, which has no speaker.

- **Requirements (Spotify, Feb 2026 Development Mode):** the app owner needs Premium; up to
  5 users; `GET /me/player` and `/me/player/currently-playing` remain available.
- **Polling:** every 3 s while playing (sooner at the end of a track), 15 s otherwise, and
  nothing at all until someone has signed in. Changes are broadcast only on a new track,
  play/pause or a seek. Paused for 5 minutes hides the card.
- **Waking the mirror:** a Spotify song does not wake a blanked mirror (it may be playing in
  the car); the card shows while someone is in front of it. AirPlay still wakes it.
- **Tokens:** PKCE, no client secret. Stored in `<LOCAL_DATA_DIR>/spotify/token.json`
  (0600). Refresh tokens last six months; after that the phone screen asks to sign in again.

Setup:

1. developer.spotify.com → Dashboard → Create app. Redirect URI exactly
   `http://127.0.0.1:8000/api/spotify/callback`; API: Web API. Copy the Client ID.
2. In the Pi's `.env`: `NOWPLAYING_SOURCE=spotify` and `SPOTIFY_CLIENT_ID=<id>`; restart
   mirror-api.
3. Sign in once. Spotify only allows http redirects to 127.0.0.1, so tunnel from a computer:
   `ssh -N -L 8000:127.0.0.1:8000 nick@raspberrypi.local`, then open
   `http://127.0.0.1:8000/api/spotify/login` in that computer's browser. The routes are
   localhost-only (`mirror_api/routers/spotify.py`); `GET /api/spotify/status` checks it.

## Files

`model.py` wire models · `meter.py` RFC 3550 receiver measurements · `lab.py` stream lab +
NetEm + ABR · `shairport.py` metadata pipe · `tcpinfo.py` `ss` sampler · `artwork.py`
content-addressed cover art · `service.py` state, broadcasts, client links ·
`spotify.py` Spotify Web API source · `../mirror_api/routers/nowplaying*.py` and `spotify.py` HTTP API · tests in `../tests/nowplaying/`.

Sources: [shairport-sync](https://github.com/mikebrady/shairport-sync),
[its metadata/MQTT notes](https://github.com/mikebrady/shairport-sync/blob/master/MQTT.md),
[Spotify developer access update, Feb 2026](https://developer.spotify.com/blog/2026-02-06-update-on-developer-access-and-platform-security),
[RFC 3550](https://www.rfc-editor.org/rfc/rfc3550).
