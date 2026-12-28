"""Verify long counter gaps for monthly volume only. No rate or metric is created."""
from bisect import bisect_right
from collections import Counter
from datetime import datetime
import json

from app.modules.perf_accounting import MAX_GAP_S, _seconds, byte_count


def _stamp(value):
    # The collector stores UTC whole seconds. Do not silently normalize a
    # damaged endpoint, offset, or fractional timestamp when joining evidence.
    if not isinstance(value, str) or len(value) != 20 or not value.endswith("Z"):
        return None
    try:
        stamp = datetime.fromisoformat(value[:-1])
    except ValueError:
        return None
    return stamp if stamp.isoformat() == value[:-1] else None


def _pair(value):
    if not isinstance(value, str) or len(value) > 128:
        return None
    try:
        ids = json.loads(value)
    except ValueError:
        return None
    if (isinstance(ids, list) and len(ids) == 2 and all(type(i) is int for i in ids)
            and 0 < ids[0] < ids[1] < 2**63):
        return ids
    return None


def _raw_pairs(db, interface_id, source, gaps):
    # Four bound parameters per pair, below SQLite's legacy 999 variable limit.
    # Check chronological adjacency (including duplicate endpoints) and insertion
    # order independently. Failed or mixed-source reads also break the chain.
    for offset in range(0, len(gaps), 200):
        batch = gaps[offset:offset + 200]
        values = ",".join("(?,?,?,?)" for _ in batch)
        params = [value for gap in batch for value in gap]
        rows = db.execute(f"""
            WITH gaps(t0,t1,i,j) AS (VALUES {values})
            SELECT g.t0, g.t1, g.i, g.j,
                   a.in_octets AS rx0, b.in_octets AS rx1,
                   a.out_octets AS tx0, b.out_octets AS tx1,
                   a.sys_uptime_ticks AS up0, b.sys_uptime_ticks AS up1,
                   a.discontinuity_ticks AS dc0, b.discontinuity_ticks AS dc1
            FROM gaps g
            JOIN counter_samples a ON a.sample_id=g.i AND a.sampled_at=g.t0
            JOIN counter_samples b ON b.sample_id=g.j AND b.sampled_at=g.t1
            WHERE a.interface_id=? AND b.interface_id=a.interface_id
              AND a.data_source=? AND b.data_source=a.data_source
              AND a.query_status='ok' AND b.query_status='ok'
              AND a.invalid_reason IS NULL AND b.invalid_reason IS NULL
              AND NOT EXISTS (
                  SELECT 1 FROM counter_samples c
                  WHERE c.interface_id=a.interface_id AND c.sampled_at BETWEEN g.t0 AND g.t1
                    AND c.sample_id NOT IN (g.i,g.j))
              AND NOT EXISTS (
                  SELECT 1 FROM counter_samples c NOT INDEXED
                  WHERE c.sample_id>a.sample_id AND c.sample_id<b.sample_id
                    AND c.interface_id=a.interface_id)
        """, (*params, interface_id, source))
        yield from rows


def _verify(row, direction):
    rx0, rx1, tx0, tx1, up0, up1, dc0, dc1 = (
        byte_count(row[k]) for k in ("rx0", "rx1", "tx0", "tx1", "up0", "up1", "dc0", "dc1"))
    if None in (rx0, rx1, tx0, tx1):
        return "invalid_counter"
    if rx1 < rx0 or tx1 < tx0:
        return "counter_reset_or_wrap"
    if None in (up0, up1, dc0, dc1) or max(up0, up1, dc0, dc1) >= 2**32:
        return "invalid_ticks"
    if dc0 != dc1 or dc0 > up0:
        return "counter_discontinuity"
    seconds = int(_seconds(row["t0"], row["t1"]))
    # sysUpTime is in hundredths of a second. Allow 5 s plus 0.05% drift.
    if up1 <= up0 or abs(up1 - up0 - 100 * seconds) * 20 > 10000 + seconds:
        return "uptime_mismatch"
    rx, tx = rx1 - rx0, tx1 - tx0
    amount = rx if direction == "in" else tx if direction == "out" else rx + tx
    return {
        "interval_start": row["t0"], "sampled_at": row["t1"], "seconds": seconds,
        "bytes": str(amount), "in_bytes": str(rx), "out_bytes": str(tx),
        "source_sample_ids": [row["i"], row["j"]], "uptime_ticks": [up0, up1],
        "discontinuity_ticks": [dc0, dc1],
    }


def _allocate(days, boundaries, gap):
    """Proportional allocation at Beijing midnights, preserving every integer byte."""
    begin, finish = gap["interval_start"], gap["sampled_at"]
    day = bisect_right(boundaries, begin) - 1
    elapsed = allocated = 0
    while begin < finish:
        right = min(finish, boundaries[day + 1])
        duration = int(_seconds(begin, right))
        elapsed += duration
        subtotal = int(gap["bytes"]) * elapsed // gap["seconds"]
        days[day]["recovered_bytes"] += subtotal - allocated
        days[day]["recovered_s"] += duration
        allocated, begin, day = subtotal, right, day + 1


class CounterRecovery:
    def __init__(self, boundaries):
        self.boundaries = boundaries
        self.pending = []
        self.candidates = []
        self.rejections = Counter()

    def between(self, left, right):
        """Only admit gaps wholly between adjacent observed intervals."""
        eligible = []
        for row in self.pending:
            start, end = row["interval_start"], row["sampled_at"]
            first, last = _stamp(start), _stamp(end)
            ids = _pair(row["gap_ids"])
            if not first or not last or (last - first).total_seconds() <= MAX_GAP_S or not ids:
                self.rejections["invalid_gap"] += 1
            elif start < self.boundaries[0] or end > self.boundaries[-1]:
                self.rejections["month_boundary"] += 1
            elif start < left or end > right:
                self.rejections["overlap"] += 1
            else:
                eligible.append((start, end, *ids, row["data_source"]))
        self.pending.clear()
        # Reject both sides of any overlap, including duplicate evidence.
        eligible.sort()
        latest = left
        for index, gap in enumerate(eligible):
            if gap[0] < latest or (index + 1 < len(eligible) and eligible[index + 1][0] < gap[1]):
                self.rejections["overlap"] += 1
            else:
                self.candidates.append(gap)
            latest = max(latest, gap[1])

    def resolve(self, db, interface_id, source, direction, days):
        gaps = [gap[:4] for gap in self.candidates if gap[4] == source]
        if len(gaps) < len(self.candidates):
            self.rejections["source_mismatch"] += len(self.candidates) - len(gaps)
        amount = duration = count = 0
        longest = []
        unmatched = len(gaps)
        for row in _raw_pairs(db, interface_id, source, gaps):
            unmatched -= 1
            gap = _verify(row, direction)
            if isinstance(gap, str):
                self.rejections[gap] += 1
                continue
            _allocate(days, self.boundaries, gap)
            amount += int(gap["bytes"])
            duration += gap["seconds"]
            count += 1
            longest.append(gap)
            longest.sort(key=lambda g: (-g["seconds"], g["interval_start"]))
            del longest[5:]
        if unmatched:
            self.rejections["unverified_pair"] += unmatched
        return {"recovered_bytes": str(amount), "recovered_s": duration, "recovered_intervals": count,
                "recovery_evidence": longest, "recovery_rejections": dict(self.rejections)}
