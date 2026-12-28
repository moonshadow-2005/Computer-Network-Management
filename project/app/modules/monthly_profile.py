"""Monthly traffic observations and sampled rates. No prices or raw rows leave this module."""
from calendar import monthrange
from datetime import datetime, timedelta
from fractions import Fraction

from app.core.db import Database
from app.modules.counter_recovery import CounterRecovery
from app.modules.perf_accounting import _seconds, check_interval


_DAY = 86400
_US = 1_000_000
_MAX_ROWS = 650_000
_BEIJING = timedelta(hours=8)


class UnknownInterface(LookupError):
    pass


def _month(end):
    local = datetime.fromisoformat(end.replace("Z", "+00:00")) + _BEIJING - timedelta(seconds=1)
    first = local.replace(day=1, hour=0, minute=0, second=0, microsecond=0) - _BEIJING
    count = monthrange(local.year, local.month)[1]
    return [(first + timedelta(days=i)).isoformat().replace("+00:00", "Z") for i in range(count + 1)]


def _rates(weights, unique, sample_time, month_time, missing):
    # Integer microseconds avoid moving an exact 95% boundary to the next rate.
    # Divide every weight by sample_time only after locating the nearest rank.
    peak = float(max(rate for rate, (seen, sampled) in weights.items()
                     if seen or (missing and sampled)) * 8)
    if unique < 20:
        return peak, None, None
    target = (month_time + missing) * sample_time * 95
    elapsed = 0
    threshold = None
    excess = Fraction()
    for rate in sorted(weights):
        seen, sampled = weights[rate]
        weight = seen * sample_time + sampled * missing
        elapsed += weight
        if threshold is None and elapsed * 100 >= target:
            threshold = rate
        elif threshold is not None:
            excess += (rate - threshold) * weight
    return peak, float(threshold * 8), float(excess / (sample_time * _US))


def monthly_profile(database: Database, interface_id: str, start: str, end: str,
                    direction: str = "both") -> dict:
    """Read both windows in one indexed pass. Only missing month time uses sample rates."""
    if direction not in ("in", "out", "both"):
        raise ValueError("direction must be in, out or both")
    if not 0 < _seconds(start, end) <= 62 * _DAY:
        raise ValueError("请选择不超过 62 天的有效样本时段。")
    boundaries = _month(end)
    month_start, month_end = boundaries[0], boundaries[-1]
    days = [{"bytes": 0, "ticks": 0, "recovered_bytes": 0, "recovered_s": 0} for _ in boundaries[1:]]
    recovery = CounterRecovery(boundaries)
    day = 0
    sample_bytes = sample_time = sample_count = 0
    month_bytes = month_time = month_count = 0
    source = None
    weights = {}
    unique = 0
    first = previous = min(start, month_start)
    with database.transaction(read_only=True) as db:
        if not db.execute("SELECT 1 FROM interfaces WHERE interface_id=?", (interface_id,)).fetchone():
            raise UnknownInterface("interface not found")
        rows = db.execute("""
            SELECT interval_start,sampled_at,valid,invalid_reason,in_delta_bytes,out_delta_bytes,data_source,
                   CASE WHEN invalid_reason='sample_gap' AND valid=0
                        AND in_delta_bytes IS NULL AND out_delta_bytes IS NULL
                        AND in_rate_bps IS NULL AND out_rate_bps IS NULL
                        AND in_util_pct IS NULL AND out_util_pct IS NULL
                        THEN source_sample_ids END AS gap_ids
            FROM metric_samples WHERE interface_id=? AND sampled_at>? AND sampled_at<=?
            ORDER BY sampled_at,metric_id LIMIT ?
        """, (interface_id, first, month_end, _MAX_ROWS + 1))
        for index, row in enumerate(rows):
            if index == _MAX_ROWS:
                raise ValueError("样本数量超过月度统计上限，请缩短所选时段。")
            begin, finish = row["interval_start"], row["sampled_at"]
            if row["invalid_reason"] == "sample_gap":
                if finish > month_start:
                    recovery.pending.append(row)
                continue
            if not begin:
                continue
            sampled = start <= begin and finish <= end
            observed = month_start <= begin
            if not sampled and not observed:
                continue
            checked = check_interval(row, first, month_end, previous)
            if isinstance(checked, str):
                continue
            if recovery.pending:
                recovery.between(previous, begin)
            previous = finish
            if source is None:
                source = row["data_source"]
            if source not in ("sample", "live") or row["data_source"] != source:
                raise ValueError("样本和月份必须来自同一来源，不能混合统计。")
            inbound, outbound, duration = checked
            amount = inbound if direction == "in" else outbound if direction == "out" else inbound + outbound
            ticks = round(duration * _US)
            rate = Fraction(amount * _US, ticks)  # bytes per second
            bucket = weights.setdefault(rate, [0, 0])
            unique += 1
            if sampled:
                sample_count += 1
                sample_bytes += amount
                sample_time += ticks
                bucket[1] += ticks
            if observed:
                month_count += 1
                month_bytes += amount
                month_time += ticks
                bucket[0] += ticks
                while begin >= boundaries[day + 1]:
                    day += 1
                # At most 60 seconds per interval. Split only at an internal
                # midnight, assigning the integer remainder to the later day.
                if finish > boundaries[day + 1]:
                    left = round(_seconds(begin, boundaries[day + 1]) * _US)
                    partial = amount * left // ticks
                    days[day]["bytes"] += partial
                    days[day]["ticks"] += left
                    day += 1
                    ticks -= left
                    amount -= partial
                days[day]["bytes"] += amount
                days[day]["ticks"] += ticks
        if not sample_count:
            raise ValueError("所选时段没有完整有效的采样区间。")
        recovery.between(previous, month_end)
        extra = recovery.resolve(db, interface_id, source, direction, days)
    # Recovered counters establish volume only. Keep the independent bandwidth
    # model based solely on intervals with measured rates.
    missing = len(days) * _DAY * _US - month_time
    contributors = unique if missing else month_count
    peak, p95, excess = _rates(weights, contributors, sample_time, month_time, missing)
    return {
        "interface_id": interface_id, "direction": direction, "data_source": source,
        "from": start, "to": end, "sample_bytes": str(sample_bytes),
        "sample_covered_s": sample_time / _US, "sample_intervals": sample_count,
        "month_from": month_start, "month_to": month_end, "month_bytes": str(month_bytes),
        "month_covered_s": month_time / _US, "month_intervals": month_count,
        "peak_bps": peak, "p95_bps": p95, "excess_bytes": excess,
        **extra,
        "days": [{"bytes": str(item["bytes"]), "covered_s": item["ticks"] / _US,
                  "recovered_bytes": str(item["recovered_bytes"]), "recovered_s": item["recovered_s"]}
                 for item in days],
    }
