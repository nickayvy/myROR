"""Regression tests for bugs found in the Now Playing QA pass (one test per bug)."""

import asyncio
import os
import stat
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from mirror_api.app import create_app
from nowplaying.artwork import ArtworkStore
from nowplaying.lab import StreamLab
from nowplaying.meter import RtpMeter
from nowplaying.service import NowPlayingService
from nowplaying.shairport import (
    AirPlaySource,
    AirPlayState,
    MetadataParser,
    encode_item,
)
from nowplaying.tcpinfo import SockInfo, TcpSampler
from tests.conftest import LOCAL_CLIENT
from tests.nowplaying.test_api import make_settings
from tests.nowplaying.test_shairport import PNG, bundle

FRAME = 960


# -- meter ------------------------------------------------------------------------------


def test_rtp_timestamp_u32_wrap_is_not_a_jitter_spike():
    m = RtpMeter(48000)
    start_ts = (1 << 32) - 10 * FRAME  # wraps after 10 packets (~25 h into a real stream)
    for i in range(40):
        m.on_packet(i, (start_ts + i * FRAME) & 0xFFFFFFFF, 800, 1000.0 + i * 20.0)
    r = m.report(2000.0)
    assert r.jitter_ms < 1e-6
    assert r.buffer_ms is not None and r.buffer_ms < 5000  # not ~89 000 s of "media"


def test_late_packet_from_before_the_first_one_is_still_expected():
    m = RtpMeter(48000)
    for s in range(5, 60):
        m.on_packet(s, s * FRAME, 800, 1000.0 + s * 20.0)
    m.on_packet(65530, 0, 800, 3200.0)  # a reordered packet of the previous cycle
    r = m.report(4000.0)
    # expected = -6..59 (66), received 56: before the fix it counted as received while
    # outside the expected range, hiding one real loss
    assert r.cumulative_lost == 10
    assert r.reordered == 1


def test_duplicate_of_a_late_packet_is_not_reordered_again():
    m = RtpMeter(48000)
    for s in (0, 1, 3, 4, 2, 2):
        m.on_packet(s, s * FRAME, 800, 1000.0 + s * 20.0)
    r = m.report(2000.0)
    assert r.reordered == 1 and r.duplicates == 1


def test_stragglers_after_pause_do_not_look_like_an_underrun():
    m = RtpMeter(48000)
    for s in range(50):
        m.on_packet(s, s * FRAME, 800, 1000.0 + s * 20.0)
    m.pause_playout()
    # packets that were still in flight when the sender paused
    for s in range(50, 55):
        m.on_packet(s, s * FRAME, 800, 2100.0 + (s - 50) * 20.0, playout=False)
    m.report(2200.0)
    m.report(5000.0)
    assert m.underruns == 0 and m.buffer_ms(5000.0) is None
    assert m.report(5000.0).received == 55  # still counted for loss/rate


def test_prerolling_is_not_a_stall():
    m = RtpMeter(48000, playout_delay_ms=250.0)
    m.on_packet(0, 0, 800, 1000.0)
    m.on_packet(1, FRAME, 800, 1020.0)
    assert m.prerolling(1050.0)
    assert not m.prerolling(1300.0)


# -- lab: ABR -----------------------------------------------------------------------------


def _playing_lab() -> StreamLab:
    lab = StreamLab(ArtworkStore(), lambda: None, seed=1)
    lab.playback = lab.playback.model_copy(update={"state": "playing"})
    return lab


def test_resuming_does_not_trigger_a_step_down_from_the_half_empty_window():
    lab = _playing_lab()
    lab.pause()
    lab.play()
    top = lab.tier
    lab._adapt(0.0, 500.0, 40.0)  # first report after resume: window mostly silence
    assert lab.tier == top
    lab._hold_until = 0.0  # ...but a real problem later still steps down
    lab._adapt(0.0, 500.0, 40.0)
    assert lab.tier == top - 1


def test_failed_probe_backs_off():
    lab = _playing_lab()
    lab.tier = 1
    for _ in range(8):
        lab._adapt(0.0, 500.0, 160.0)
    assert lab.tier == 2  # probed up after 8 clean reports
    lab._adapt(0.2, 500.0, 160.0)  # the probe fails at once
    assert lab.tier == 1
    lab._hold_until = 0.0
    for _ in range(8):
        lab._adapt(0.0, 500.0, 160.0)
    assert lab.tier == 1  # needs 16 clean reports this time, not 8
    for _ in range(8):
        lab._adapt(0.0, 500.0, 160.0)
    assert lab.tier == 2


# -- shairport ----------------------------------------------------------------------------


def test_cover_art_sent_inside_the_bundle_survives_a_track_change():
    st = AirPlayState(ArtworkStore())
    for it in MetadataParser().feed(bundle("Old", "A", "X")):
        st.apply(it)
    items = [encode_item("ssnc", "mdst"), encode_item("core", "minm", b"New"),
             encode_item("core", "asar", b"B"), encode_item("ssnc", "PICT", PNG),
             encode_item("ssnc", "mden")]
    for it in MetadataParser().feed(b"".join(items)):
        st.apply(it)
    assert st.track.title == "New"
    assert st.track.artwork_url and st.track.artwork_url.endswith(".png")


def test_progress_before_the_start_frame_is_position_zero_not_27_hours():
    st = AirPlayState(ArtworkStore())
    # `current` trails `start` by two seconds of frames while the receiver's latency fills
    st.apply(next(MetadataParser().feed(encode_item("ssnc", "prgr", b"1000000/911800/5000000"))))
    assert st.playback.position_ms == 0.0
    # and a real wrap of the u32 counters still works
    st.apply(next(MetadataParser().feed(
        encode_item("ssnc", "prgr", f"{(1 << 32) - 44100}/44100/{44100 * 10}".encode()))))
    assert st.playback.position_ms == pytest.approx(2000.0)


def test_a_failing_consumer_does_not_replay_items_on_the_next_chunk():
    p = MetadataParser()
    data = encode_item("core", "minm", b"A") + encode_item("core", "asar", b"B")
    it = p.feed(data)
    next(it)
    del it  # consumer gave up / raised mid-iteration
    assert list(p.feed(b"")) == []


async def test_source_survives_a_bad_item_and_keeps_applying(tmp_path, monkeypatch):
    src = AirPlaySource(tmp_path / "p", ArtworkStore(), lambda: None)
    real = src.state.apply
    calls = []

    def flaky(item):
        calls.append(item.code)
        if item.code == "minm":
            raise ValueError("boom")
        return real(item)

    monkeypatch.setattr(src.state, "apply", flaky)
    src.feed(encode_item("core", "minm", b"T") + encode_item("core", "asar", b"Artist"))
    assert calls == ["minm", "asar"] and src.state.track.artist == "Artist"


async def test_recreated_pipe_is_reopened(tmp_path, monkeypatch):
    import nowplaying.shairport as sp

    monkeypatch.setattr(sp, "PIPE_CHECK_S", 0.05)
    pipe = tmp_path / "meta"
    changes = []
    src = AirPlaySource(pipe, ArtworkStore(), lambda: changes.append(1))
    await src.start()
    try:
        for _ in range(100):
            await asyncio.sleep(0.02)
            if src._rfd is not None:
                break
        assert stat.S_ISFIFO(pipe.stat().st_mode)
        old_ino = os.fstat(src._rfd).st_ino
        os.unlink(pipe)  # shairport-sync's service recreated the pipe
        os.mkfifo(pipe)
        for _ in range(100):
            await asyncio.sleep(0.05)
            if src._rfd is not None and os.fstat(src._rfd).st_ino != old_ino:
                break
        assert os.fstat(src._rfd).st_ino == os.stat(pipe).st_ino
        fd = os.open(pipe, os.O_WRONLY | os.O_NONBLOCK)
        os.write(fd, bundle())
        os.close(fd)
        for _ in range(100):
            await asyncio.sleep(0.02)
            if src.state.track.title:
                break
        assert src.state.track.title == "Glass Weather"
    finally:
        await src.stop()


# -- artwork ------------------------------------------------------------------------------


def test_artwork_store_is_bounded_by_bytes_not_just_count():
    store = ArtworkStore(capacity=24, max_total_bytes=1000)
    urls = [store.put(PNG + bytes([i]) * 300) for i in range(5)]
    assert store.get(urls[-1].rsplit("/", 1)[1]) is not None  # newest always kept
    assert store.get(urls[0].rsplit("/", 1)[1]) is None
    assert store._total <= 1000


# -- service ------------------------------------------------------------------------------


class _Hub:
    def __init__(self):
        self.sent = []

    def subscribers(self, topic):
        return 1

    async def broadcast(self, type_, data=None, *, audience="all", topic=None):
        self.sent.append(type_)
        return 1


async def test_changed_without_a_loop_does_not_wedge_later_broadcasts():
    hub = _Hub()
    svc = NowPlayingService(SimpleNamespace(hub=hub, settings=None), "off")
    # from a plain thread there is no running loop
    await asyncio.get_running_loop().run_in_executor(None, svc.changed)
    assert svc._dirty is False
    svc.changed()
    await asyncio.sleep(0.01)
    assert hub.sent == ["nowplaying.state"]


async def test_flush_tasks_are_referenced_and_cleaned_up():
    svc = NowPlayingService(SimpleNamespace(hub=_Hub(), settings=None), "off")
    svc.changed()
    assert len(svc._flushes) == 1
    await asyncio.sleep(0.01)
    assert not svc._flushes


async def test_a_source_that_fails_to_start_does_not_break_the_app():
    svc = NowPlayingService(SimpleNamespace(hub=_Hub(), settings=SimpleNamespace(
        shairport_metadata_pipe="/nonexistent/x")), "sim")

    class Boom:
        async def start(self):
            raise OSError("no loopback")

        async def stop(self):
            pass

    import nowplaying.lab as lab_mod

    orig = lab_mod.StreamLab
    lab_mod.StreamLab = lambda *a, **k: Boom()  # type: ignore[assignment]
    try:
        await svc.start()
    finally:
        lab_mod.StreamLab = orig
    assert svc.source is None and svc.snapshot().source == "off"
    await svc.stop()


# -- tcpinfo ------------------------------------------------------------------------------


def test_first_sample_after_an_idle_gap_is_a_baseline_not_a_bogus_rate():
    s = TcpSampler(ss_path="/bin/true")
    s.ingest([SockInfo("a:1", "b:2", bytes_received=1000)], 10.0)
    s.ingest([SockInfo("a:1", "b:2", bytes_received=50_000_000)], 600.0)  # idle for 10 min
    assert s.bitrate_kbps is None and s.total_bytes == 0
    s.ingest([SockInfo("a:1", "b:2", bytes_received=50_040_000)], 601.0)
    assert s.bitrate_kbps == pytest.approx(320.0)


async def test_hung_ss_is_killed(tmp_path):
    script = tmp_path / "ss"
    pidfile = tmp_path / "pid"
    script.write_text(f"#!/bin/sh\necho $$ > {pidfile}\nexec sleep 30\n")
    script.chmod(0o755)
    s = TcpSampler(ss_path=str(script))
    await s.sample("192.168.1.20")
    assert "ss failed" in s.note
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):  # killed and reaped
        os.kill(pid, 0)


def test_garbage_bytes_received_does_not_raise():
    from nowplaying.tcpinfo import parse_ss

    socks = parse_ss("ESTAB 0 0 1.1.1.1:7000 2.2.2.2:5\n\t cubic bytes_received:abc rtt:1/1\n")
    assert socks[0].bytes_received == 0


# -- websocket ----------------------------------------------------------------------------


def test_websocket_survives_nan_time_sync_and_binary_frames(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=LOCAL_CLIENT) as tc, tc.websocket_connect("/ws") as ws:
        assert ws.receive_json()["type"] == "hello"
        ws.send_text('{"type": "time.sync", "t0": NaN}')  # would answer with invalid JSON
        ws.send_text('{"type": "time.sync", "t0": Infinity}')
        ws.send_text('{"type": "time.sync", "t0": true}')
        ws.send_json({"type": "time.sync", "t0": 1.7e12})  # a real Date.now()
        m = ws.receive_json()
        assert m["type"] == "time.sync" and m["data"]["t0"] == 1.7e12
        ws.send_bytes(b"\x00\x01")  # binary frame: the connection closes cleanly
        with pytest.raises(Exception):  # noqa: B017, PT011 - WebSocketDisconnect
            ws.receive_json()


def test_websocket_non_string_token_is_rejected_cleanly(tmp_path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app, client=("192.168.1.50", 5555)) as tc, tc.websocket_connect("/ws") as ws:
        ws.send_json({"type": "auth", "token": 12345})
        with pytest.raises(Exception):  # noqa: B017, PT011
            ws.receive_json()


async def test_airplay_not_hidden_when_traffic_cannot_be_observed(tmp_path, monkeypatch):
    """No `ss` (metadata only): a long song with no metadata must not be judged down and
    the card must not be hidden."""
    from types import SimpleNamespace

    from netmon.heartbeat import mono_ms
    from nowplaying import service as svc_mod
    from nowplaying.service import SOURCE_ID, NowPlayingService

    hub = SimpleNamespace(subscribers=lambda t: 0)
    svc = NowPlayingService(SimpleNamespace(hub=hub, settings=None), "off")
    src = AirPlaySource(tmp_path / "p", ArtworkStore(), lambda: None)
    src.sampler.ss = None
    src.state.playback.state = "playing"
    svc.source, svc.mode = src, "airplay"
    svc.registry.join(SOURCE_ID, "source", "AirPlay sender", mono_ms(), expected_ms=1000.0)
    assert src.observes_traffic is False
    for _ in range(3):
        svc._source_heartbeat()
    d = svc.registry.devices[SOURCE_ID]
    d.state, d.state_since_ms = "down", mono_ms() - svc_mod.STALE_AFTER_MS - 1
    svc._source_heartbeat()
    assert src.stale is False
    assert svc.registry.snapshot(mono_ms() + 60_000)[0].state == "connected"
