"""Shared, standard-library-only read contracts for nmsctl and the gateway."""
from datetime import timezone


def window_query(start, end):
    def stamp(t):
        return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {"from": stamp(start), "to": stamp(end)}


ANALYSIS = "/analysis"
MONITORING = "/monitoring"
