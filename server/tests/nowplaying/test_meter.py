"""RtpMeter: RFC 3550 loss, sequence wrap, reordering, duplicates, jitter, playout buffer."""

from nowplaying.meter import ByteRate, RtpMeter

RATE = 48000
FRAME = 960  # 20 ms at 48 kHz


def feed(m: RtpMeter, seqs, *, start_seq=0, t0=1000.0, jitter=None):
    for i, s in enumerate(seqs):
        seq = (start_seq + s) & 0xFFFF
        arrival = t0 + s * 20.0 + (jitter(i) if jitter else 0.0)
        m.on_packet(seq, s * FRAME, 800, arrival)


def test_no_loss_constant_spacing_has_zero_jitter():
    m = RtpMeter(RATE)
    feed(m, range(100))
    r = m.report(3000.0)
    assert r.cumulative_lost == 0 and r.fraction_lost == 0
    assert r.received == 100
    assert r.jitter_ms < 1e-9


def test_loss_counted_and_fraction_per_interval():
    m = RtpMeter(RATE)
    feed(m, [s for s in range(100) if s % 10 != 3])  # 10 lost of 100
    r = m.report(3000.0)
    assert r.cumulative_lost == 10
    assert abs(r.fraction_lost - 0.10) < 1e-9
    feed(m, range(100, 150))  # next interval clean
    r2 = m.report(4000.0)
    assert r2.fraction_lost == 0
    assert r2.cumulative_lost == 10


def test_sequence_wraparound_is_not_loss():
    m = RtpMeter(RATE)
    feed(m, range(200), start_seq=65500)  # crosses 65535 -> 0
    r = m.report(6000.0)
    assert r.cumulative_lost == 0
    assert r.received == 200
    assert r.extended_max_seq == 65500 + 199


def test_reordered_and_duplicate_packets():
    m = RtpMeter(RATE)
    order = [0, 1, 2, 4, 3, 5, 5, 6]
    for s in order:
        m.on_packet(s, s * FRAME, 100, 1000 + s * 20)
    r = m.report(2000.0)
    assert r.reordered == 1
    assert r.duplicates == 1
    assert r.received == 7
    assert r.cumulative_lost == 0


def test_reordered_across_wrap():
    m = RtpMeter(RATE)
    for s in [65534, 65535, 1, 0, 2]:
        m.on_packet(s, 0, 100, 1000.0)
    r = m.report(2000.0)
    assert r.reordered == 1
    assert r.cumulative_lost == 0
    assert r.received == 5


def test_jitter_tracks_transit_variation():
    m = RtpMeter(RATE)
    feed(m, range(400), jitter=lambda i: 10.0 if i % 2 else 0.0)  # alternating 10 ms
    # |D| is always 10 ms, so J converges to 10
    assert abs(m.report(10000.0).jitter_ms - 10.0) < 0.1


def test_sender_restart_resyncs():
    m = RtpMeter(RATE)
    feed(m, range(10))
    m.on_packet(40000, 0, 100, 2000.0)  # huge jump: new sender
    r = m.report(2100.0)
    assert r.cumulative_lost == 0
    assert r.received == 1


def test_byterate_window():
    br = ByteRate(1000.0)
    for i in range(50):
        br.add(i * 20.0, 800)  # 800 B every 20 ms = 320 kbit/s
    assert abs(br.kbps(999.0) - 320.0) < 1
    assert br.kbps(5000.0) == 0


def test_playout_buffer_and_underrun():
    m = RtpMeter(RATE, playout_delay_ms=200)
    feed(m, range(50))  # 1 s of media arriving in real time from t=1000
    # 100 ms after the last packet: buffer still holds media
    assert m.buffer_ms(1000 + 49 * 20 + 100) > 0
    # nothing more arrives for a long time: underrun, counted once
    assert m.buffer_ms(10_000) == 0
    assert m.buffer_ms(10_100) == 0
    assert m.underruns == 1


def test_pause_does_not_count_underrun():
    m = RtpMeter(RATE, playout_delay_ms=200)
    feed(m, range(50))
    m.pause_playout()
    assert m.buffer_ms(60_000) is None
    assert m.underruns == 0
