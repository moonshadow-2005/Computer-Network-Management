from __future__ import annotations

import ipaddress
import re
import subprocess


_NUMBER = r"([0-9]{1,12}(?:\.[0-9]{1,12})?)"
_RTT = re.compile(
    r"^(?:rtt|round-trip) min/avg/max(?:/(?:mdev|stddev))?\s*=\s*"
    + "/".join([_NUMBER] * 3) + r"(?:/" + _NUMBER + r")?\s*ms\b",
    re.MULTILINE,
)
_COUNTS = re.compile(
    r"^[ \t]*([0-9]{1,10}) packets transmitted,[ \t]*([0-9]{1,10}) (?:packets )?received\b",
    re.MULTILINE,
)


def _average_rtt(output: str, received: int) -> float | None:
    if not received:
        return None
    # iputils and BSD report an average with more precision than per-packet times.
    summary = _RTT.search(output)
    if summary:
        low, avg, high = map(float, summary.groups()[:3])
        return avg if low <= avg <= high else None
    # A bound such as time<1 ms or an incomplete list cannot give an exact mean.
    times = re.findall(r"\btime=" + _NUMBER + r"\s*ms\b", output)
    return sum(map(float, times)) / received if len(times) == received else None


def parse_ping(output: str) -> dict:
    counts = _COUNTS.findall(output)
    sent, received = map(int, counts[0]) if len(counts) == 1 else (0, 0)
    if sent == 0 or received > sent:
        return {"query_status": "error", "packets_sent": None,
                "packets_received": None, "rtt_ms": None, "loss_pct": None,
                "error": "ping output could not be parsed"}
    return {"query_status": "ok", "packets_sent": sent,
            "packets_received": received, "rtt_ms": _average_rtt(output, received),
            "loss_pct": 100 * (sent - received) / sent, "error": None}


def probe(address: str, timeout_s: int = 3) -> dict:
    ipaddress.IPv4Address(address)
    try:
        result = subprocess.run(
            ["ping", "-n", "-c", "2", "-W", "1", "-w", str(timeout_s), address],
            capture_output=True, text=True, timeout=timeout_s + 1,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C"}, check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return {"query_status": "timeout", "packets_sent": None,
                "packets_received": None, "rtt_ms": None, "loss_pct": None,
                "error": "ping command unavailable or timed out"}
    return parse_ping(result.stdout + "\n" + result.stderr)
