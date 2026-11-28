"""AirPlay source: the Pi runs shairport-sync as an AirPlay 2 receiver, so the mirror shows
whatever the iPhone is playing in any app (Apple Music, Spotify, podcasts...), the same
data iOS puts on its own Now Playing card.

shairport-sync writes metadata to a named pipe (`metadata.pipe_name`, enabled with
`metadata = { enabled = "yes"; include_cover_art = "yes"; }`) as a stream of items:

    <item><type>636f7265</type><code>6d696e6d</code><length>9</length>
    <data encoding="base64">
    R2xhc3MgV2VhdGhlcg==</data></item>

type and code are four ASCII characters in hex: type `core` carries DMAP fields from the
sender, `ssnc` carries shairport-sync's own events. The ones used here:

    core minm title · asar artist · asal album · astm duration (ms, u32 BE)
    ssnc mdst/mden  a metadata bundle starts/ends (apply the track at mden)
    ssnc pbeg/pend  play stream begins/ends    ssnc pfls/prsm  paused (flush)/resumed
    ssnc prgr       "start/current/end" RTP frame numbers at 44.1 kHz
    ssnc PICT       cover art bytes            ssnc snam/snua/clip  sender name, agent, IP
    ssnc abeg/aend  session active/inactive    ssnc styp   stream type (Realtime/Buffered)

Opening a FIFO: O_NONBLOCK so start-up never waits for shairport-sync, plus a dummy write
end held by us so the read end never sees EOF (and never spins) while the writer restarts.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import logging
import os
import re
import stat
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path

from nowplaying.artwork import ArtworkStore
from nowplaying.model import Peer, Playback, StreamStats, Track, now_ms
from nowplaying.tcpinfo import TcpSampler

log = logging.getLogger(__name__)

AIRPLAY_RATE = 44100
_ITEM = re.compile(
    rb"<item><type>([0-9a-fA-F]{8})</type><code>([0-9a-fA-F]{8})</code>"
    rb"<length>(\d+)</length>(?:\s*<data encoding=\"base64\">\s*([A-Za-z0-9+/=\s]*?)</data>)?"
    rb"\s*</item>",
)
MAX_BUFFER = 8 * 1024 * 1024  # cover art can be a few hundred kB as base64


@dataclass
class Item:
    type: str
    code: str
    data: bytes

    @property
    def text(self) -> str:
        return self.data.decode("utf-8", "replace")


class MetadataParser:
    """Incremental parser: feed() arbitrary chunks, iterate complete items."""

    def __init__(self) -> None:
        self._buf = b""

    def feed(self, chunk: bytes) -> Iterator[Item]:
        self._buf += chunk
        pos = 0
        while True:
            m = _ITEM.search(self._buf, pos)
            if not m:
                break
            typ = bytes.fromhex(m.group(1).decode()).decode("latin-1")
            code = bytes.fromhex(m.group(2).decode()).decode("latin-1")
            raw = m.group(4) or b""
            try:
                data = base64.b64decode(b"".join(raw.split()), validate=False) if raw else b""
            except ValueError:
                data = b""
            pos = m.end()
            yield Item(typ, code, data)
        self._buf = self._buf[pos:]
        if len(self._buf) > MAX_BUFFER:  # garbage that never closes an item
            start = self._buf.rfind(b"<item>")
            self._buf = self._buf[start:] if start > 0 else b""


def encode_item(typ: str, code: str, data: bytes = b"") -> bytes:
    """The wire format, for tests and the dev replay route."""
    head = f"<item><type>{typ.encode().hex()}</type><code>{code.encode().hex()}</code>"
    head += f"<length>{len(data)}</length>"
    if data:
        head += f"\n<data encoding=\"base64\">\n{base64.b64encode(data).decode()}</data>"
    return (head + "</item>\n").encode()


class AirPlayState:
    """Folds metadata items into a Track / Playback / Peer."""

    def __init__(self, artwork: ArtworkStore) -> None:
        self.artwork = artwork
        self.track = Track()
        self.playback = Playback(state="stopped")
        self.peer = Peer()
        self.stream_type = ""
        self.active = False
        self._pending: dict[str, object] = {}
        self._in_bundle = False

    def apply(self, item: Item) -> bool:
        """Returns True when something visible changed."""
        t, c = item.type, item.code
        if t == "core":
            key = {"minm": "title", "asar": "artist", "asal": "album"}.get(c)
            if key:
                self._pending[key] = item.text
            elif c == "astm" and len(item.data) == 4:
                self._pending["duration_ms"] = float(int.from_bytes(item.data, "big"))
            if not self._in_bundle and self._pending:
                return self._commit()
            return False
        if t != "ssnc":
            return False
        if c == "mdst":
            self._in_bundle = True
            self._pending = {}
            return False
        if c == "mden":
            self._in_bundle = False
            return self._commit()
        if c == "PICT":
            if item.data:
                url = self.artwork.put(item.data)
                self.track = self.track.model_copy(update={"artwork_url": url})
                return True
            return False
        if c == "prgr":
            return self._progress(item.text)
        if c in ("pbeg", "prsm"):
            self.active = True
            return self._set_state("playing")
        if c == "pfls":
            return self._set_state("paused")
        if c == "pend":
            return self._set_state("stopped")
        if c == "abeg":
            self.active = True
            return True
        if c == "aend":
            self.active = False
            self.playback = Playback(state="stopped")
            return True
        if c == "snam":
            self.peer = self.peer.model_copy(update={"name": item.text})
            return True
        if c == "snua":
            self.peer = self.peer.model_copy(update={"agent": item.text})
            return False
        if c == "clip":
            self.peer = self.peer.model_copy(update={"address": item.text})
            return True
        if c == "styp":
            self.stream_type = item.text
            return True
        return False

    def _commit(self) -> bool:
        if not self._pending:
            return False
        changed_track = any(k in self._pending and self._pending[k] != getattr(self.track, k)
                            for k in ("title", "artist", "album"))
        upd = dict(self._pending)
        if changed_track:
            # a new song: old artwork and duration belong to the previous one
            upd.setdefault("artwork_url", None)
            upd.setdefault("duration_ms", None)
        self.track = self.track.model_copy(update=upd)
        self._pending = {}
        return True

    def _set_state(self, state: str) -> bool:
        if self.playback.state == state:
            return False
        pos = self.playback.position_at(now_ms())
        self.playback = Playback(state=state, position_ms=pos if state != "stopped" else 0.0,
                                 anchor_ms=now_ms())
        return True

    def _progress(self, text: str) -> bool:
        try:
            start, cur, end = (int(x) for x in text.strip().split("/"))
        except ValueError:
            return False
        # RTP frame numbers are u32 and may wrap between start and end
        pos = ((cur - start) % (1 << 32)) * 1000.0 / AIRPLAY_RATE
        dur = ((end - start) % (1 << 32)) * 1000.0 / AIRPLAY_RATE
        self.active = True
        if dur > 0:
            self.track = self.track.model_copy(update={"duration_ms": dur})
        state = "playing" if self.playback.state != "paused" else "paused"
        self.playback = Playback(state=state, position_ms=pos, anchor_ms=now_ms())
        return True


def ensure_fifo(path: Path) -> None:
    if path.exists():
        if not stat.S_ISFIFO(path.stat().st_mode):
            raise RuntimeError(f"{path} exists and is not a named pipe")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    os.mkfifo(path, 0o660)


class AirPlaySource:
    name = "airplay"

    def __init__(self, pipe: Path, artwork: ArtworkStore, on_change: Callable[[], None],
                 sampler: TcpSampler | None = None) -> None:
        self.pipe = Path(pipe)
        self.state = AirPlayState(artwork)
        self.on_change = on_change
        self.parser = MetadataParser()
        self.sampler = sampler or TcpSampler()
        self._rfd: int | None = None
        self._wfd: int | None = None
        self._task: asyncio.Task | None = None
        self.error = ""

    async def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="nowplaying.airplay")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await self._task
        self._close()

    def _close(self) -> None:
        loop = asyncio.get_event_loop()
        if self._rfd is not None:
            with contextlib.suppress(Exception):
                loop.remove_reader(self._rfd)
            os.close(self._rfd)
        if self._wfd is not None:
            os.close(self._wfd)
        self._rfd = self._wfd = None

    async def _run(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                ensure_fifo(self.pipe)
                self._rfd = os.open(self.pipe, os.O_RDONLY | os.O_NONBLOCK)
                self._wfd = os.open(self.pipe, os.O_WRONLY | os.O_NONBLOCK)
                self.error = ""
                done = loop.create_future()
                loop.add_reader(self._rfd, self._readable, done)
                await done
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001 - keep retrying; the card just stays hidden
                self.error = f"metadata pipe: {e}"
                log.warning("airplay metadata pipe %s: %s", self.pipe, e)
            self._close()
            await asyncio.sleep(5)

    def _readable(self, done: asyncio.Future) -> None:
        try:
            chunk = os.read(self._rfd, 65536)  # type: ignore[arg-type]
        except BlockingIOError:
            return
        except OSError as e:
            if not done.done():
                done.set_exception(e)
            return
        if not chunk:
            return
        self.feed(chunk)

    def feed(self, chunk: bytes) -> None:
        changed = False
        for item in self.parser.feed(chunk):
            changed |= self.state.apply(item)
        if changed:
            self.on_change()

    # -- views ------------------------------------------------------------------

    @property
    def track(self) -> Track:
        return self.state.track

    @property
    def playback(self) -> Playback:
        return self.state.playback

    def peer(self) -> Peer:
        return self.state.peer

    @property
    def active(self) -> bool:
        return self.state.active and self.state.playback.state != "stopped"

    @property
    def transport_label(self) -> str:
        st = self.state.stream_type
        return f"AirPlay 2 · {st.lower()}" if st else "AirPlay"

    async def sample(self) -> None:
        await self.sampler.sample(self.state.peer.address)

    def stats(self) -> StreamStats:
        s = self.sampler.stats()
        s.transport = self.transport_label
        s.codec = "AAC/ALAC from the sender" if not s.codec else s.codec
        if self.error:
            s.note = self.error
        return s
