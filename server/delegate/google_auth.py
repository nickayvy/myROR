"""One-time Google sign-in for delegated email tasks.

    uv run python -m delegate.google_auth ~/Downloads/client_secret_XXXX.json [--out PATH]

Run it on a computer with a browser (the Mac). It opens Google's consent page, catches the
redirect on 127.0.0.1, and writes the refresh token (mode 0600) to the backend's token
path (default server/data/google/token.json). Copy that file to the same path on the Pi.

The client file comes from Google Cloud Console: an OAuth client of type "Desktop app"
(server/delegate/README.md has the steps). Nothing here is sent anywhere except Google.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import http.server
import json
import secrets
import sys
import threading
import time
import urllib.parse
import webbrowser
from pathlib import Path

import httpx

from delegate.mail import SCOPES, TOKEN_URL

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("client_file", type=Path)
    ap.add_argument("--out", type=Path, default=None)
    args = ap.parse_args(argv)

    conf = json.loads(args.client_file.read_text())
    conf = conf.get("installed") or conf.get("web") or conf
    client_id, client_secret = conf["client_id"], conf["client_secret"]
    if args.out is None:
        from mirror_api.config import load_settings
        args.out = load_settings().google_token_path

    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=")
    state = secrets.token_urlsafe(16)
    got: dict[str, str] = {}

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self) -> None:  # noqa: N802
            q = dict(urllib.parse.parse_qsl(urllib.parse.urlsplit(self.path).query))
            if q.get("state") == state:
                got.update(q)
            self.send_response(200)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.end_headers()
            msg = "Done. You can close this tab." if "code" in got else "Sign-in did not finish."
            self.wfile.write(msg.encode())

        def log_message(self, *a) -> None:
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    redirect = f"http://127.0.0.1:{server.server_port}"
    threading.Thread(target=server.handle_request, daemon=True).start()

    url = AUTH_URL + "?" + urllib.parse.urlencode({
        "client_id": client_id, "redirect_uri": redirect, "response_type": "code",
        "scope": " ".join(SCOPES), "access_type": "offline", "prompt": "consent",
        "state": state, "code_challenge": challenge.decode(), "code_challenge_method": "S256",
    })
    print("Opening Google sign-in. If no browser opens, visit:\n" + url, flush=True)
    webbrowser.open(url)
    deadline = time.time() + 300
    while "code" not in got and "error" not in got and time.time() < deadline:
        time.sleep(0.2)
    server.server_close()
    if "code" not in got:
        print(f"Sign-in failed: {got.get('error', 'timed out')}", file=sys.stderr)
        if got.get("error") == "access_denied":
            print("If Google said your school's admin blocks this app, see README "
                  "'If the school blocks it'.", file=sys.stderr)
        return 1

    r = httpx.post(TOKEN_URL, data={
        "client_id": client_id, "client_secret": client_secret, "code": got["code"],
        "code_verifier": verifier, "grant_type": "authorization_code", "redirect_uri": redirect})
    if r.status_code != 200:
        print(f"Token exchange failed: {r.text[:300]}", file=sys.stderr)
        return 1
    data = r.json()
    granted = set(data.get("scope", "").split())
    missing = [s.rsplit("/", 1)[-1] for s in SCOPES if s not in granted]
    token = {"client_id": client_id, "client_secret": client_secret,
             "refresh_token": data["refresh_token"], "access_token": data["access_token"],
             "expires_at": time.time() + int(data.get("expires_in", 3600))}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(token))
    args.out.chmod(0o600)
    print(f"Saved token to {args.out}")
    if missing:
        print("Not granted (those features will be skipped): " + ", ".join(missing))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
