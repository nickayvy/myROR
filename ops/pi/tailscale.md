# Phone access away from home (Tailscale)

The mirror API runs on the Pi and is never exposed to the internet (HANDOFF U27). Tailscale puts the Pi and your iPhone on a private, end-to-end encrypted network (WireGuard), so the phone app works anywhere with no open router ports. At home, Tailscale connects the two directly over your Wi-Fi.

Use **one address everywhere**, the Pi's Tailscale HTTPS name. The phone app stores its pairing token per address, so pairing via the LAN IP and then opening the Tailscale name would look unpaired.

## 1. Pi [UNTESTED on the Pi]

```bash
curl -fsSL https://tailscale.com/install.sh | sh
sudo tailscale up
sudo tailscale set --hostname=mirror
```

In the Tailscale admin console:
1. Under **DNS**, enable **MagicDNS** and **HTTPS Certificates**.
2. Note your tailnet name, e.g. `tail1234.ts.net`.

Serve the API over HTTPS on the tailnet only. This is `serve`, not `funnel`, so nothing is public:

```bash
sudo tailscale serve --bg 8000
tailscale serve status        # https://mirror.tail1234.ts.net -> http://127.0.0.1:8000
```

HTTPS matters on iOS: it gives the app a secure context (`wss://` live updates, and a proper Home Screen app).

## 2. mirror-api

In the repo-root `.env` on the Pi:

```
PHONE_BASE_URL=https://mirror.tail1234.ts.net
```

The pairing QR on the mirror now opens that address. Restart mirror-api after changing it.

Why this is safe: `tailscale serve` runs on the Pi, so it relays your phone's requests from `127.0.0.1`. The API normally treats loopback as the mirror itself, with no token needed (HANDOFF A8). To stop the proxy inheriting that trust, any loopback request carrying proxy headers (`X-Forwarded-For`, `Forwarded`, `X-Real-IP`, `Tailscale-User-*`) is treated as a remote device and must present its token (`mirror_api/deps.py`, tests in `server/tests/remote/`). Keep `proxy_headers=False` in `mirror_api/__main__.py`.

## 3. iPhone

1. Install **Tailscale** from the App Store and sign in to the same tailnet. Optionally turn on VPN On Demand so it reconnects by itself.
2. At home, scan the pairing QR on the mirror. It opens `https://mirror.tail1234.ts.net/pair?code=…`.
3. Share → **Add to Home Screen**, then pair once more from inside the Home Screen app (iOS gives it its own storage).

From then on the app works at home and away whenever Tailscale is connected.

## Checks

- Away from home with Tailscale off: the app can't reach the mirror. This is expected; nothing is public.
- `curl -s https://mirror.tail1234.ts.net/api/nowplaying` from another tailnet machine without a token should return **401**. If it returns data, the proxy guard isn't working: stop `tailscale serve` and report it.
- Only devices you add to your tailnet can connect. Remove a lost phone in the admin console, and also revoke its pairing token (Settings → Devices in the app).
