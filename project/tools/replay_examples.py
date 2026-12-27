"""Deterministic examples for offline tests. No recorded packets or timestamps."""
from datetime import datetime, timedelta, timezone

EPOCH = datetime(2027, 1, 1, tzinfo=timezone.utc)


def stamp(offset):
    return (EPOCH + timedelta(seconds=offset)).isoformat().replace("+00:00", "Z")


def loss_example():
    """A transient interruption, a sustained interruption and a recovery."""
    steps = []
    for i, lost in enumerate([False, True, True, False, True, True, True, True, False, False], 1):
        steps.append(dict(id=i, sampled_at=stamp(10 * i), query_status="ok",
                          packets_sent=2, packets_received=0 if lost else 2,
                          ttl=1 if lost else 64, loss_pct=100 if lost else 0,
                          rtt_ms=None if lost else 1.0, error=None))
    return steps


def synthetic_schedule(*, pulse=False):
    """One hour at 15 s or one day with slower polls, a timeout and a gap."""
    if pulse:
        return EPOCH, 3600, list(range(0, 3600, 15)), set()
    times = [t for t in range(0, 86400, 60)
             if not (1200 <= t < 1800 and t % 120) and not (36000 <= t < 37020)]
    return EPOCH, 86400, times, {100}
