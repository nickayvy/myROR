"""Content-addressed artwork: bytes are stored under their SHA-256, so the URL changes when
the picture does and clients may cache it forever (`Cache-Control: immutable`)."""

from __future__ import annotations

import hashlib
from collections import OrderedDict

URL_PREFIX = "/api/nowplaying/artwork/"

_EXT = {"image/jpeg": "jpg", "image/png": "png", "image/svg+xml": "svg", "image/webp": "webp"}


def sniff(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data.lstrip()[:5] in (b"<svg ", b"<?xml"):
        return "image/svg+xml"
    return "application/octet-stream"


class ArtworkStore:
    def __init__(self, capacity: int = 24, max_total_bytes: int = 24 * 1024 * 1024) -> None:
        self.capacity = capacity
        self.max_total_bytes = max_total_bytes
        self._total = 0
        self._items: OrderedDict[str, tuple[bytes, str]] = OrderedDict()

    def put(self, data: bytes, content_type: str | None = None) -> str:
        """Store and return the URL path, e.g. /api/nowplaying/artwork/ab12….jpg"""
        ctype = content_type or sniff(data)
        key = hashlib.sha256(data).hexdigest()
        old = self._items.pop(key, None)
        if old is not None:
            self._total -= len(old[0])
        self._items[key] = (data, ctype)
        self._total += len(data)
        # newest is kept even if it alone is over budget; older ones go first
        while len(self._items) > 1 and (len(self._items) > self.capacity
                                        or self._total > self.max_total_bytes):
            _, (evicted, _t) = self._items.popitem(last=False)
            self._total -= len(evicted)
        return f"{URL_PREFIX}{key}.{_EXT.get(ctype, 'bin')}"

    def get(self, name: str) -> tuple[bytes, str] | None:
        key = name.split(".", 1)[0]
        return self._items.get(key)
