import random

from netmon.heartbeat import DOWN_PHI, SUSPECT_PHI, HeartbeatRegistry, PhiAccrual


def regular(det: PhiAccrual, n=30, every=2000.0, jitter=50.0, seed=1) -> float:
    rng = random.Random(seed)
    t = 0.0
    for _ in range(n):
        t += every + rng.uniform(-jitter, jitter)
        det.heartbeat(t)
    return t


def test_phi_low_while_on_time_and_rises_monotonically():
    d = PhiAccrual(2000)
    t = regular(d)
    assert d.phi(t + 2000) < SUSPECT_PHI
    values = [d.phi(t + ms) for ms in range(0, 15000, 250)]
    assert values == sorted(values)
    assert all(v < 1e3 for v in values)  # finite even for long silences


def test_thresholds_crossed_at_sensible_times():
    d = PhiAccrual(2000)
    t = regular(d)
    first_suspect = next(ms for ms in range(0, 20000, 50) if d.phi(t + ms) >= SUSPECT_PHI)
    first_down = next(ms for ms in range(0, 20000, 50) if d.phi(t + ms) >= DOWN_PHI)
    assert 3000 <= first_suspect <= 4500
    assert 4500 <= first_down <= 7000


def test_irregular_device_gets_more_patience():
    steady, shaky = PhiAccrual(2000), PhiAccrual(2000)
    t1 = regular(steady, jitter=20)
    t2 = regular(shaky, jitter=1500, seed=2)
    assert shaky.phi(t2 + 5000) < steady.phi(t1 + 5000)


def test_bootstrap_does_not_false_alarm():
    d = PhiAccrual(2000)
    d.heartbeat(0)
    assert d.phi(2500) < SUSPECT_PHI
    assert d.phi(0) < SUSPECT_PHI


def test_duplicate_timestamps_ignored():
    d = PhiAccrual(2000)
    d.heartbeat(100)
    d.heartbeat(100)
    d.heartbeat(50)
    assert d.samples == 0


def states(reg, t):
    reg.evaluate(t)
    return {h.id: h.state for h in reg.snapshot(t)}


def test_registry_lifecycle_left_vs_down():
    reg = HeartbeatRegistry()
    reg.join("a", "phone", "Nick's iPhone", 0)
    reg.join("b", "phone", "Other", 0)
    reg.join("c", "mirror", "Mirror", 0)  # never heartbeats
    for t in range(0, 20001, 2000):
        reg.beat("a", t)
        reg.beat("b", t)
    assert states(reg, 20500) == {"a": "alive", "b": "alive", "c": "connected"}
    reg.end("a", clean=True)  # closed the app
    assert states(reg, 20600)["a"] == "left"
    # b goes silent without closing
    assert states(reg, 24500)["b"] == "suspect"
    assert states(reg, 27000)["b"] == "down"
    for t in (28000, 30000, 32000):
        reg.beat("b", t)  # came back
    assert states(reg, 32100)["b"] == "alive"
    # left entries are evicted after their TTL
    reg.evaluate(20600 + 16_000)
    assert "a" not in reg.devices


def test_lost_connection_ends_down_then_evicted():
    reg = HeartbeatRegistry()
    reg.join("a", "phone", "P", 0)
    reg.beat("a", 0)
    reg.end("a", clean=False)
    assert states(reg, 100)["a"] == "down"
    reg.beat("a", 200)  # late frames after the end are ignored
    reg.evaluate(100 + 61_000)
    assert "a" not in reg.devices


def test_idle_source_is_not_judged_and_restarts_cleanly():
    reg = HeartbeatRegistry()
    reg.join("source", "source", "Lab", 0, expected_ms=1000)
    for t in range(0, 10001, 1000):
        reg.beat("source", t)
    reg.set_idle("source", True)
    assert states(reg, 60_000)["source"] == "idle"
    reg.set_idle("source", False)
    reg.beat("source", 60_100)
    assert states(reg, 60_200)["source"] == "alive"


def test_snapshot_fields():
    reg = HeartbeatRegistry()
    reg.join("a", "phone", "P", 0)
    for t in (0, 2000, 4000):
        reg.beat("a", t)
    reg.link("a", 3.5, -1.0)
    h = reg.snapshot(4500)[0]
    assert h.beats == 3 and h.last_heard_ms == 500
    assert h.rtt_ms == 3.5 and h.offset_ms == -1.0
    assert h.interval_ms is not None and h.phi is not None and h.phi < 1


def test_set_idle_resume_without_beats_still_goes_down():
    reg = HeartbeatRegistry()
    reg.join("s", "source", "Src", 0.0, expected_ms=1000.0)
    reg.set_idle("s", True, 0.0)
    assert reg.snapshot(5000.0)[0].state == "idle"
    reg.set_idle("s", False, 5000.0)  # playback resumed, but the sender never beats again
    assert reg.snapshot(5100.0)[0].state == "alive"
    assert reg.snapshot(5000.0 + 20_000.0)[0].state == "down"


def test_beat_while_idle_does_not_record_the_quiet_gap():
    reg = HeartbeatRegistry()
    reg.join("s", "source", "Src", 0.0, expected_ms=1000.0)
    for t in (1000.0, 2000.0, 3000.0):
        reg.beat("s", t)
    reg.set_idle("s", True, 3000.0)
    reg.beat("s", 600_000.0)  # a stray beat after ten idle minutes
    assert reg.devices["s"].detector.mean < 1500.0


def test_unjudge_shows_connected():
    reg = HeartbeatRegistry()
    reg.join("s", "source", "Src", 0.0, expected_ms=1000.0)
    reg.beat("s", 100.0)
    reg.unjudge("s")
    assert reg.snapshot(60_000.0)[0].state == "connected"
