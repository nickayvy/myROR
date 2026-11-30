"""GET /api/nowplaying/artwork/{sha256}.{ext}: cover art for the Now Playing card.

No token: the name is the SHA-256 of the image (unguessable, like a signed link) and
<img> tags cannot send a bearer token. Content-addressed, so cacheable forever.
"""

from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Response, status

from mirror_api.deps import ServicesDep
from nowplaying import get_service

AUTH = "none"
router = APIRouter(prefix="/api/nowplaying/artwork", tags=["nowplaying"])
_NAME = re.compile(r"^[0-9a-f]{64}\.[a-z]{2,5}$")


@router.get("/{name}")
async def artwork(name: str, services: ServicesDep) -> Response:
    if not _NAME.match(name):
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    hit = get_service(services).artwork.get(name)
    if hit is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND)
    data, ctype = hit
    return Response(data, media_type=ctype, headers={
        "Cache-Control": "public, max-age=31536000, immutable",
        "ETag": f'"{name.split(".")[0][:32]}"',
        "X-Content-Type-Options": "nosniff",
        # the SVG covers are ours, but never let an image run script
        "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'",
    })
