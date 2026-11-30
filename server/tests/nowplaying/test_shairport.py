"""shairport-sync metadata pipe parsing and state folding."""

import os

import pytest

from nowplaying.artwork import ArtworkStore
from nowplaying.shairport import (
    AIRPLAY_RATE,
    AirPlaySource,
    AirPlayState,
    MetadataParser,
    encode_item,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64


def bundle(title="Glass Weather", artist="The Halyards", album="Low Pressure", ms=214000):
    return b"".join([
        encode_item("ssnc", "mdst"),
        encode_item("core", "minm", title.encode()),
        encode_item("core", "asar", artist.encode()),
        encode_item("core", "asal", album.encode()),
        encode_item("core", "astm", ms.to_bytes(4, "big")),
        encode_item("ssnc", "mden"),
    ])


def test_parser_handles_arbitrary_chunking():
    data = bundle() + encode_item("ssnc", "PICT", PNG)
    for size in (1, 7, 64, len(data)):
        p = MetadataParser()
        items = []
        for i in range(0, len(data), size):
            items.extend(p.feed(data[i:i + size]))
        assert [(it.type, it.code) for it in items] == [
            ("ssnc", "mdst"), ("core", "minm"), ("core", "asar"), ("core", "asal"),
            ("core", "astm"), ("ssnc", "mden"), ("ssnc", "PICT")]
        assert items[1].text == "Glass Weather"
        assert items[-1].data == PNG


def test_parser_unicode_and_empty_items():
    p = MetadataParser()
    items = list(p.feed(encode_item("core", "asar", "Sigur Rós ✨".encode())
                        + encode_item("ssnc", "pend")))
    assert items[0].text == "Sigur Rós ✨"
    assert items[1].data == b""


def test_parser_bounded_on_garbage():
    p = MetadataParser()
    list(p.feed(b"x" * (9 * 1024 * 1024)))
    assert len(p._buf) < 9 * 1024 * 1024


def fold(chunks: bytes) -> tuple[AirPlayState, int]:
    st = AirPlayState(ArtworkStore())
    changes = sum(st.apply(i) for i in MetadataParser().feed(chunks))
    return st, changes


def test_bundle_sets_track_atomically():
    st, _ = fold(bundle())
    assert st.track.title == "Glass Weather"
    assert st.track.artist == "The Halyards"
    assert st.track.duration_ms == 214000


def test_full_session_lifecycle():
    data = (encode_item("ssnc", "abeg") + encode_item("ssnc", "snam", b"Nick's iPhone")
            + encode_item("ssnc", "clip", b"192.168.1.20")
            + encode_item("ssnc", "styp", b"Buffered")
            + encode_item("ssnc", "pbeg") + bundle() + encode_item("ssnc", "PICT", PNG))
    st, _ = fold(data)
    assert st.active and st.playback.state == "playing"
    assert st.peer.name == "Nick's iPhone" and st.peer.address == "192.168.1.20"
    assert st.track.artwork_url.endswith(".png")
    st.apply(next(MetadataParser().feed(encode_item("ssnc", "pfls"))))
    assert st.playback.state == "paused"
    st.apply(next(MetadataParser().feed(encode_item("ssnc", "prsm"))))
    assert st.playback.state == "playing"
    st.apply(next(MetadataParser().feed(encode_item("ssnc", "aend"))))
    assert not st.active and st.playback.state == "stopped"


def test_new_song_clears_old_artwork():
    st, _ = fold(bundle() + encode_item("ssnc", "PICT", PNG))
    assert st.track.artwork_url
    for it in MetadataParser().feed(bundle(title="Morning Static", ms=187000)):
        st.apply(it)
    assert st.track.title == "Morning Static"
    assert st.track.artwork_url is None
    assert st.track.duration_ms == 187000


def test_progress_rtp_frames_including_wrap():
    start = (1 << 32) - AIRPLAY_RATE * 10  # 10 s before the u32 wraps
    cur = (start + AIRPLAY_RATE * 30) % (1 << 32)
    end = (start + AIRPLAY_RATE * 200) % (1 << 32)
    st, _ = fold(encode_item("ssnc", "prgr", f"{start}/{cur}/{end}".encode()))
    assert abs(st.playback.position_ms - 30_000) < 1
    assert abs(st.track.duration_ms - 200_000) < 1
    assert st.playback.state == "playing"


def test_bad_progress_ignored():
    st, changes = fold(encode_item("ssnc", "prgr", b"nonsense"))
    assert changes == 0


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs named pipes")
async def test_source_reads_real_fifo(tmp_path):
    import asyncio

    pipe = tmp_path / "meta"
    changes = []
    src = AirPlaySource(pipe, ArtworkStore(), lambda: changes.append(1))
    await src.start()
    for _ in range(50):
        if pipe.exists():
            break
        await asyncio.sleep(0.02)
    fd = os.open(pipe, os.O_WRONLY | os.O_NONBLOCK)
    os.write(fd, encode_item("ssnc", "pbeg") + bundle())
    os.close(fd)  # writer goes away: the source must not spin or die
    for _ in range(100):
        if src.track.title:
            break
        await asyncio.sleep(0.02)
    assert src.track.title == "Glass Weather"
    assert src.active
    await src.stop()
