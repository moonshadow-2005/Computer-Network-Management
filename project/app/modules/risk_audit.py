"""Append-only audit trail for risk state transitions.

``risks`` answers "what is open now". ``risk_events`` answers "which state
changed, when, and by what kind of writer". The actor is a technical
attribution only -- ``token`` means the change came through the admin token,
``local-gateway`` through the loopback gateway, ``system`` from the collector
or the passive sensor. It is not a verified human identity.
"""

from __future__ import annotations

from app.core.db import utc_now

ACTORS = ("token", "local-gateway", "system")
ACTIONS = ("created", "acknowledged", "resolved")


def record_risk_event(db, risk_id: int, action: str, from_state: str | None,
                      to_state: str, actor: str, at: str | None = None,
                      note: str = "") -> int:
    """Append one transition row using an already-open connection.

    Callers hold the write transaction that also updated ``risks`` so the state
    table and its history can never disagree.
    """
    if action not in ACTIONS:
        raise ValueError("invalid risk event action")
    if actor not in ACTORS:
        raise ValueError("invalid risk event actor")
    return db.execute(
        """INSERT INTO risk_events(risk_id,action,from_state,to_state,actor,at,note)
           VALUES (?,?,?,?,?,?,?)""",
        (risk_id, action, from_state, to_state, actor, at or utc_now(), note[:500]),
    ).lastrowid


def risk_events(database, risk_id: int) -> list[dict]:
    return database.rows(
        "SELECT * FROM risk_events WHERE risk_id=? ORDER BY event_id", (risk_id,)
    )
