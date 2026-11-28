from pathlib import Path

from netmon.ifstats import U32, IfSampler, default_iface, delta, parse_dev, parse_wireless

DEV = """Inter-|   Receive                                                |  Transmit
 face |bytes    packets errs drop fifo frame compressed multicast|bytes    packets errs drop fifo colls carrier compressed
    lo:   79969      44    0    0    0     0          0         0    79969      44    0    0    0     0       0          0
 wlan0: {rx} {rxp}    1    2    0     0          0         0  {tx}    {txp}    0    3    0     0       0          0
  eth0:       0       0    0    0    0     0          0         0        0       0    0    0    0     0       0          0
"""  # noqa: E501
ROUTE = """Iface\tDestination\tGateway \tFlags\tRefCnt\tUse\tMetric\tMask\t\tMTU\tWindow\tIRTT
eth0\t00000000\t0101A8C0\t0003\t0\t0\t600\t00000000\t0\t0\t0
wlan0\t00000000\t0101A8C0\t0003\t0\t0\t100\t00000000\t0\t0\t0
wlan0\t0001A8C0\t00000000\t0001\t0\t0\t100\t00FFFFFF\t0\t0\t0
"""
WIRELESS = """Inter-| sta-|   Quality        |   Discarded packets               | Missed | WE
 face | tus | link level noise |  nwid  crypt   frag  retry   misc | beacon | 22
 wlan0: 0000   58.  -52.  -256        0      0      0      7      0        0
"""


def test_parse_dev():
    c = parse_dev(DEV.format(rx=1000, rxp=10, tx=500, txp=5))
    assert set(c) == {"lo", "wlan0", "eth0"}
    w = c["wlan0"]
    assert (w.rx_bytes, w.rx_packets, w.rx_errs, w.rx_drop) == (1000, 10, 1, 2)
    assert (w.tx_bytes, w.tx_packets, w.tx_drop) == (500, 5, 3)


def test_default_route_lowest_metric():
    assert default_iface(ROUTE) == "wlan0"
    assert default_iface("Iface\tDestination\n") is None


def test_wireless():
    w = parse_wireless(WIRELESS)["wlan0"]
    assert w.link_quality == 58 and w.signal_dbm == -52
    unsigned = WIRELESS.replace("-52.", "204.")
    assert parse_wireless(unsigned)["wlan0"].signal_dbm == -52


def test_delta_wrap_and_reset():
    assert delta(150, 100) == 50
    assert delta(10, U32 - 90) == 100  # 32-bit counter wrapped
    assert delta(10, U32 + 5) == 10  # 64-bit counter can't wrap: interface was reset


class FakeProc:
    def __init__(self, tmp: Path):
        (tmp / "net").mkdir()
        self.root = tmp
        (tmp / "net" / "route").write_text(ROUTE)
        (tmp / "net" / "wireless").write_text(WIRELESS)

    def set(self, rx, tx, rxp=0, txp=0):
        (self.root / "net" / "dev").write_text(DEV.format(rx=rx, rxp=rxp, tx=tx, txp=txp))


def test_sampler_rates_history_and_gap(tmp_path):
    proc = FakeProc(tmp_path)
    t = [100.0]
    s = IfSampler(tmp_path, clock=lambda: t[0])
    proc.set(0, 0)
    assert s.sample(1) is None  # first read is only a baseline
    proc.set(125_000, 25_000, 100, 50)
    t[0] += 1.0
    a = s.sample(2)
    assert a.iface == "wlan0"
    assert a.rx_kbps == 1000.0 and a.tx_kbps == 200.0
    assert a.rx_pps == 100 and a.wifi.signal_dbm == -52
    assert len(s.history) == 1
    t[0] += 30.0  # nobody watched for 30 s: no spike from the whole gap
    proc.set(10_000_000, 25_000)
    assert s.sample(3) is None
    t[0] += 1.0
    proc.set(10_000_000, 25_000)
    assert s.sample(4).rx_kbps == 0


def test_sampler_missing_proc(tmp_path):
    s = IfSampler(tmp_path)
    assert s.sample(1) is None and "not readable" in s.note


def test_reset_on_64bit_kernel_is_not_a_wrap():
    # interface re-created while its old counter was well below 4 GiB: not a 4 GiB spike
    assert delta(500, 1_000_000) == 500
    assert delta(10, U32 - 90) == 100  # a real wrap is still a wrap


def test_history_is_safe_to_read_while_sampling(tmp_path):
    import threading
    import time

    proc = FakeProc(tmp_path)
    t = [0.0]
    s = IfSampler(tmp_path, clock=lambda: t[0])
    proc.set(0, 0)
    s.sample(0)
    stop = threading.Event()
    errors = []

    def reader():
        while not stop.is_set():
            try:
                s.history_list()
                time.sleep(0)
            except RuntimeError as e:  # deque mutated during iteration
                errors.append(e)

    th = threading.Thread(target=reader)
    th.start()
    for i in range(1, 300):
        t[0] += 0.001
        proc.set(i * 100, i * 10)
        s.sample(i)
    stop.set()
    th.join()
    assert not errors
