"""Offline sensitivity of the normal Ping alarm to a simulated or local sampling schedule.

Run from project with python3 -m tools.reliability_audit. No live traffic or DB.
Only the evidence timing test is replayed here. See test_reliability_audit for
cross-checks with the persisted alarm state machine and the topology reader.
"""
from __future__ import annotations

import json
from bisect import bisect_left
from datetime import datetime, timedelta
from itertools import accumulate
from math import ceil
from pathlib import Path

from app.modules.alarm_status import FRESH_SECONDS, _streak
from tools.replay_examples import synthetic_schedule


def load_schedule(path=None, *, pulse=False):
    if path is None:
        return synthetic_schedule(pulse=pulse)
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    base, end = (datetime.fromisoformat(t.replace("Z", "+00:00")) for t in data["utc_window"])
    length = int((end - base).total_seconds())
    times = list(accumulate(data["gaps_s"], initial=data["first_offset_s"]))
    unknown = set(data["invalid_indices"])
    if not (0 <= times[0] <= times[-1] < length and min(data["gaps_s"]) > 0
            and unknown.issubset(range(len(times)))):
        raise ValueError("invalid sample offsets")
    return base, length, times, unknown


def triggers(base, times, unknown):
    """For each possible confirmation, record the start of its required streak.

    Assume all valid in-window probes lose every packet, no preceding failures
    and no conflicting recent online evidence. An invalid sample still breaks
    the streak. The app always checks the shortest sufficient suffix first.
    """
    recent = []
    boundaries = []
    for i, t in enumerate(times):
        at = (base + timedelta(seconds=t)).isoformat()
        sample = {"sampled_at": at, "data_source": "live",
                  "query_status": "timeout" if i in unknown else "ok"}
        recent = [sample, *recent[:3]]
        count = _streak(recent, {"last_seen": at}, lambda _: True)
        boundaries.append(times[i + 1 - count] if count else None)
    return boundaries


def first_detection(times, boundaries, start, duration, *, online_age_s=None):
    """First eligible sample. Optional last positive interface read stays on file.

    Age is measured at outage start. No newer interface observation supersedes
    that read in this scenario. Test only at sample times, not browser refresh.
    """
    earliest = start
    if online_age_s is not None:
        if type(online_age_s) is not int or online_age_s < 0:
            raise ValueError("invalid age of positive evidence")
        earliest += max(0, FRESH_SECONDS + 1 - online_age_s)
    for i in range(bisect_left(times, earliest), bisect_left(times, start + duration)):
        if boundaries[i] is not None and boundaries[i] >= start:
            return times[i] - start
    return None


def quantile(values, probability):
    return sorted(values)[ceil(probability * len(values)) - 1] if values else None


def replay(schedule, durations=(60, 180, 300, 600), *, online_age_s=None):
    base, length, times, unknown = schedule
    boundaries = triggers(base, times, unknown)
    # Same starts at every duration. Never count a truncated window as a miss.
    starts = range(length - max(durations) + 1)
    if not starts or min(durations) <= 0:
        raise ValueError("invalid outage duration")
    results = []
    for duration in durations:
        delays = []
        no_sample = 0
        for start in starts:
            delay = first_detection(times, boundaries, start, duration, online_age_s=online_age_s)
            if delay is not None:
                delays.append(delay)
            elif bisect_left(times, start) == bisect_left(times, start + duration):
                no_sample += 1
        results.append(dict(duration_s=duration, windows=len(starts), eligible=len(delays),
                            missed=len(starts) - len(delays), without_probe=no_sample,
                            eligible_pct=round(100 * len(delays) / len(starts), 2),
                            p50_s=quantile(delays, .5), p95_s=quantile(delays, .95),
                            max_s=max(delays, default=None)))
    return results


if __name__ == "__main__":
    import argparse
    parser = argparse.ArgumentParser(description=__doc__)
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--pulse", action="store_true", help="Simulate one hour at 15-second intervals")
    inputs.add_argument("--schedule", type=Path, help="Optional local JSON schedule")
    parser.add_argument("--online-age", type=int, help="Seconds since the last retained positive interface read")
    args = parser.parse_args()
    durations = (30, 60, 120, 180, 210, 300) if args.pulse else (60, 180, 300, 600)
    print(json.dumps({"scope": "Offline, hypothetical outages, evaluated at sample times",
                      "fixture": "local" if args.schedule else ("synthetic-pulse" if args.pulse else "synthetic-day"), "online_age_s": args.online_age,
                      "results": replay(load_schedule(args.schedule, pulse=args.pulse), durations,
                                        online_age_s=args.online_age)}, indent=2))
