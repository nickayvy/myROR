# MMM-NetPulse

The mirror's network panel, meant to sit under the clock:

- **Bandwidth chart in the style of Task Manager.** Receive is a solid filled line and Send is dashed. It shows the last 60 s scrolling smoothly, with an axis that rescales to round numbers (50 Kbps … 100 Mbps). The data is the Pi's own interface counters (`/proc/net/dev`), read by mirror-api once a second, on the interface that holds the default route (normally `wlan0`), plus Wi-Fi signal in dBm. Red ticks on the baseline mark interface errors or drops.
- **Device heartbeats.** Every connected screen (this mirror, each paired phone) and the audio source appear as a row. Each dot pulses when a heartbeat arrives. The state is written out:
  - `alive`, `suspect` or `down`: the verdict of a φ-accrual failure detector on the server.
  - `left`: the device closed its connection cleanly.
  - `idle`: a paused audio source.
  - `no heartbeat`: an older client.

How it works is in [`server/netmon/README.md`](../../server/netmon/README.md).

## Install

Copy this folder to `~/MagicMirror/modules/MMM-NetPulse`. It has no npm dependencies and needs Node 22 or newer for the built-in WebSocket. Put it straight after the clock:

```js
{ module: "clock", position: "top_left" },
{ module: "MMM-NetPulse", position: "top_left", config: { apiPort: 8000 } },
```

| Option | Default | |
| --- | --- | --- |
| `apiHost` / `apiPort` | `127.0.0.1` / `8000` | where mirror-api listens (it must be the same Pi; localhost needs no token) |
| `deviceName` | `"Mirror"` | how this display appears in the device list |
| `showChart` / `showDevices` | `true` | |
| `historySeconds` | `60` | chart window |
| `smooth` | `true` | continuous scroll at ≤30 fps; `false` redraws once a second (lighter on a Pi) |
| `width`, `chartHeight`, `maxDevices` | `480`, `130`, `6` | |

Drawing stops while the module is hidden (MagicMirror `suspend`), for example when MMM-Stylist blanks the mirror.

## Preview without a Pi

Run mirror-api, then open `dev/preview.html?api=127.0.0.1:8000` in a browser on the same machine. Add `&name=Test` to label it, or `&silent=1` to connect without heartbeats.
