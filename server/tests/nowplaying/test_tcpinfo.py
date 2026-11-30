from nowplaying.tcpinfo import TcpSampler, parse_ss

SS = """ESTAB 0 0 192.168.1.10:7000 192.168.1.20:52345
""" + (
    "\t cubic wscale:7,7 rto:204 rtt:3.2/1.1 ato:40 mss:1448 pmtu:1500 "
    "rcvmss:1448 advmss:1448 cwnd:10 bytes_sent:2048 bytes_acked:2049 "
    "bytes_received:45678 segs_out:20 segs_in:40 data_segs_out:10 "
    "data_segs_in:30 send 36.2Mbps lastsnd:100 lastrcv:20 lastack:20 "
    "pacing_rate 72.4Mbps delivery_rate 1.5Mbps delivered:11 app_limited "
    "busy:40ms retrans:0/3 rcv_rtt:4 rcv_space:14480 rcv_ssthresh:64088 "
    "minrtt:2.1"
) + """
ESTAB 0 0 192.168.1.10:7001 192.168.1.20:52346
\t cubic rtt:9/2 bytes_received:100
"""


def test_parse_ss():
    socks = parse_ss(SS)
    assert len(socks) == 2
    a = socks[0]
    assert a.peer == "192.168.1.20:52345"
    assert a.bytes_received == 45678
    assert a.rtt_ms == 3.2 and a.rttvar_ms == 1.1
    assert a.retrans_total == 3
    assert a.delivery_bps == 1.5e6


def test_bitrate_from_byte_deltas_and_new_socket_baseline():
    s = TcpSampler(ss_path="/bin/true")
    s.ingest(parse_ss(SS), 10.0)
    assert s.bitrate_kbps is None  # first sample only sets baselines
    socks = parse_ss(SS)
    socks[0].bytes_received += 40_000  # 40 kB in 1 s = 320 kbit/s
    s.ingest(socks, 11.0)
    assert abs(s.bitrate_kbps - 320.0) < 0.01
    st = s.stats()
    assert st.rtt_ms == 3.2 and st.retrans == 3 and st.delivery_kbps == 1500


async def test_sample_rejects_non_ip():
    s = TcpSampler(ss_path="/bin/false")
    await s.sample("1.2.3.4; rm -rf /")  # never reaches the subprocess
    assert s.bitrate_kbps is None
