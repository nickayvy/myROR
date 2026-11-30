"""The stream lab end to end: real UDP datagrams over loopback through the link emulator."""

import asyncio
import random

import pytest

from nowplaying.artwork import ArtworkStore
from nowplaying.lab import PRESETS, Impairment, NetEm, StreamLab


async def run_lab(seconds: float, **imp) -> StreamLab:
    lab = StreamLab(ArtworkStore(), lambda: None, seed=7)
    await lab.start()
    if imp:
        lab.set_impairment(**imp)
    await asyncio.sleep(seconds)
    return lab


async def test_clean_link_delivers_full_rate():
    lab = await run_lab(2.3)
    try:
        st = lab.stats()
        assert st.bitrate_kbps == pytest.approx(320, rel=0.15)
        assert st.packets_lost == 0
        assert st.rtt_ms is not None and st.rtt_ms < 100
        assert st.target_kbps == 320
    finally:
        await lab.stop()


async def test_lossy_link_measures_loss_and_steps_down():
    lab = await run_lab(3.3, loss_pct=20)
    try:
        st = lab.stats()
        assert st.packets_lost > 0
        assert lab.tier < 3
        assert any("loss" in e for e in st.quality_events)
    finally:
        await lab.stop()


async def test_pause_stops_traffic():
    lab = await run_lab(1.2)
    try:
        lab.pause()
        sent = lab.down.sent
        await asyncio.sleep(0.5)
        assert lab.down.sent - sent <= 2  # in-flight only
        assert lab.playback.state == "paused"
    finally:
        await lab.stop()


def test_presets_and_clamp():
    lab = StreamLab(ArtworkStore(), lambda: None)
    lab.set_impairment("congested")
    assert lab.preset == "congested" and lab.imp.bandwidth_kbps == 200
    lab.set_impairment(None, loss_pct=999)
    assert lab.imp.loss_pct == 60 and lab.preset == "custom"
    lab.set_impairment("lan")
    assert lab.preset == "lan"
    with pytest.raises(ValueError):
        lab.set_impairment("nope")


def test_bursty_loss_rate_close_to_target():
    em = NetEm(Impairment(loss_pct=10, burst=True), random.Random(1))
    n = 200_000
    lost = sum(em._lose() for _ in range(n))
    assert lost / n == pytest.approx(0.10, abs=0.02)


def test_skip_and_seek():
    changes = []
    lab = StreamLab(ArtworkStore(), lambda: changes.append(1), autoplay=False)
    lab._load(0)
    lab.play()
    lab.skip(1)
    assert lab.track.title == "Morning Static"
    lab.seek(10_000_000)
    assert lab.playback.position_ms <= lab.track.duration_ms
    lab.skip(-1)  # within 3 s? no: we are near the end, so it restarts the track
    assert lab.track.title == "Morning Static" and lab.playback.position_ms == 0
    lab.skip(-1)
    assert lab.track.title == "Glass Weather"
    assert len(changes) >= 5
    assert set(PRESETS) >= {"lan", "lossy"}
