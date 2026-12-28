import pytest

from app.collectors.ping import parse_ping


@pytest.mark.parametrize("summary", [
    "rtt min/avg/max/mdev = 0.881/1.003/1.125/0.122 ms",
    "round-trip min/avg/max/stddev = 0.881/1.003/1.125/0.122 ms",
    "round-trip min/avg/max = 0.881/1.003/1.125 ms",
])
def test_use_report_average_before_rounded_replies(summary):
    output = "icmp_seq=1 time<1 ms\nicmp_seq=2 time=1.12 ms\n2 packets transmitted, 2 received\n"
    assert parse_ping(output + summary)["rtt_ms"] == 1.003


def test_packet_times_if_all_replies_are_present():
    output = "time=1.2 ms\ntime=1.4 ms\n4 packets transmitted, 2 packets received, 50% packet loss"
    assert parse_ping(output)["rtt_ms"] == pytest.approx(1.3)
    assert parse_ping(output)["loss_pct"] == 50


@pytest.mark.parametrize("values", [
    "time=1.2 ms", "time<1 ms\ntime=1.2 ms", "time=1..5 ms\ntime=1.2 ms",
    "rtt min/avg/max/mdev = 2/1/3/0 ms", "time=1 ms\ntime=2 ms\ntime=3 ms",
])
def test_partial_times_keep_independent_packet_loss(values):
    row = parse_ping(values + "\n2 packets transmitted, 2 received")
    assert row["rtt_ms"] is None and row["loss_pct"] == 0


def test_zero_replies_cannot_produce_rtt():
    row = parse_ping("2 packets transmitted, 0 received\nrtt min/avg/max/mdev = 0/0/0/0 ms")
    assert row["rtt_ms"] is None and row["loss_pct"] == 100


@pytest.mark.parametrize("bad", [
    "0 packets transmitted, 0 received", "-2 packets transmitted, 1 received",
    "1.2 packets transmitted, 1 received", "1 packets transmitted, 2 received",
    "1 packets transmitted, 1 received\n1 packets transmitted, 1 received",
    "9" * 5000 + " packets transmitted, 1 received",
])
def test_bad_packet_counts_are_collection_errors(bad):
    row = parse_ping(bad)
    assert row["query_status"] == "error"
    assert row["rtt_ms"] is row["loss_pct"] is row["packets_received"] is None
