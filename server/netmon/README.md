# Network panel (netmon/)

Two things on the mirror, under the clock (`mirror/MMM-NetPulse`), and on the phone (`/network`):

1. **Bandwidth.** A live Send/Receive chart of the Pi's network interface, in the style of Task Manager.
2. **Device heartbeats.** Which screens and audio sources are alive, judged by a φ-accrual failure detector rather than a fixed timeout.

```
 phone ──heartbeat 2 s──▶ ┐                         ┌──▶ netmon.sample (1 Hz): rx/tx kbps,
 mirror ─heartbeat 2 s──▶ ├─ mirror-api /ws ────────┤    Wi-Fi dBm, errors, devices
 audio source (traffic) ─▶ ┘   φ-accrual per device  └──▶ netmon.devices (on state change)
                               /proc/net/dev @ 1 Hz        topic "netmon", subscribers only
```

## Bandwidth: `ifstats.py`

- **Counters:** `/proc/net/dev` holds the kernel's per-interface byte, packet, error and drop counters (the same numbers `ip -s link` shows). Throughput is the delta between two reads divided by the elapsed time on a monotonic clock. There's no root, no subprocess and no packet capture.
- **Interface:** the one carrying the default route (`/proc/net/route`, lowest metric), so the chart follows Wi-Fi or Ethernet automatically. If there's no default route, the busiest interface is used instead. `lo` is never charted.
- **Wi-Fi:** `/proc/net/wireless` gives link quality and signal in dBm. Old drivers that report an unsigned byte are converted.
- **Counter edge cases:**
  - 32-bit counters (older Pi OS) wrap at 4 GiB, about every 9 minutes at 60 Mbit/s; a smaller value is treated as a wrap.
  - A counter that was already above 32 bits and went down means the interface was re-created, so it's a reset.
  - After more than 5 s with no read (nobody watching), the baseline restarts instead of showing the whole gap as one spike.
- **History:** the server keeps 120 samples, so a new subscriber draws a full chart at once (`netmon.snapshot`).

## Heartbeats: `heartbeat.py`

- **Heartbeat:** every client sends `{"type":"heartbeat","seq","t"}` every 2 s on its WebSocket. The server answers `heartbeat.ack {seq, t, server_ms, id}`, so the client gets an RTT, a clock offset, and its own id in the device list. The phone runs the same detector on those acks to judge the mirror from its side.
- **φ-accrual** (Hayashibara et al., 2004; used by Cassandra and Akka). For each device, the recent inter-arrival times give a Normal(mean, std) model of when the next heartbeat should land. φ = −log10 P(it arrives later than now): φ 1 means a 10 % chance the device is merely late, φ 3 means 0.1 %, φ 8 means 10⁻⁸.
  - Thresholds: **suspect at φ ≥ 1, down at φ ≥ 8.**
  - Settings: std has a floor of 400 ms and there's a 1 s acceptable pause, so a Wi-Fi hiccup isn't an outage. With a 2 s rhythm, suspect comes after about 3.5 s of silence and down after about 5 s (see the tests). A device with an irregular rhythm automatically gets more patience.
  - A new device starts from two seeded intervals (mean ± mean/4, as Akka does), so it isn't suspect after its first beat.
  - The normal tail uses the logistic approximation Akka uses, computed in log space so a long silence gives a large finite φ.
- **Clean exit vs crash:**
  - A WebSocket closed with 1000/1001 means **left** at once.
  - Any other ending, or silence on a socket that stays open, is judged by φ and ends as **down**.
  - Left entries are dropped after 15 s, down ones after 60 s.
- **No heartbeats:** a client that never sends one is shown as **connected**, not judged. Only explicit heartbeats feed the detector; time.sync bursts would distort the learned rhythm.
- **Connection ids** are unique per connection, so a quick reconnect can't erase the new entry.
- **Audio source as a device** (`id: "source"`, from `nowplaying/service.py`):
  - It gets one beat per second in which media (stream lab) or metadata or stream bytes (AirPlay) arrived, and is **idle** while paused.
  - An AirPlay sender that stays down for 20 s while "playing" gets its Now Playing card hidden. This is the stale-AirPlay case from HANDOFF.
- **Evaluation and fan-out:** devices are evaluated 4 times a second, and state changes are pushed at once as `netmon.devices`. Samples and devices only go to clients subscribed to the `netmon` topic, and the interface is not read while nobody is subscribed.

## Demo

On the phone: **More → Network & device heartbeats → "Go silent for 15 s"**. The phone keeps its socket open but stops heartbeating. The mirror's panel shows it go **suspect** about 3–4 s in, then **down** about 5–7 s in, then **alive** again when heartbeats resume. Closing the phone app shows **left** immediately.

## Files

- `model.py`: wire models.
- `ifstats.py`: the `/proc/net` sampler.
- `heartbeat.py`: the φ-accrual detector and registry.
- `service.py`: the loop and broadcasts.
- `lifecycle.py`
- Elsewhere:
  - `../mirror_api/routers/netmon.py` (`GET /api/netmon`)
  - `../mirror_api/routers/ws.py` (heartbeat and ack)
  - `../tests/netmon/`
  - `phone/src/lib/phi.ts` (the same detector in TypeScript)
