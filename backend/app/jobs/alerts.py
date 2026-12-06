"""The alert job (Stage 2, section 2.6).

The work is done by the `sp_run_subscription_alerts` stored procedure in
database/procedures.sql: for each active subscription it compares the location's risk score
now against the last score the user was told about, and inserts an Alert when the change has
reached that subscription's threshold.

It used to be a Python loop that made one round trip per subscription. Moving it into the
database made it a single call, and the scoring rule now lives beside the data it scores.
"""
from __future__ import annotations

from ..db import get_db, query, transaction


def run_alert_job(user_id: int | None = None) -> dict:
    """Sweep one user's subscriptions, or everyone's when user_id is None."""
    with transaction():
        db = get_db()
        with db.cursor() as cur:
            cur.execute("CALL sp_run_subscription_alerts(%s, @checked, @sent)", (user_id,))
            while cur.nextset():  # drain anything the procedure left behind
                pass
            cur.execute("SELECT @checked AS checked, @sent AS sent")
            out = cur.fetchone() or {}
    checked = int(out.get("checked") or 0)
    created = int(out.get("sent") or 0)
    return {"checked": checked, "alerts_created": created, "alerts": _recent(created, user_id)}


def _recent(created: int, user_id: int | None) -> list[dict]:
    """The alerts the call just wrote, newest first, so the caller can show them."""
    if not created:
        return []
    scope = "" if user_id is None else " AND l.user_id = %s"
    params: tuple = () if user_id is None else (user_id,)
    rows = query(
        "SELECT a.alert_id, a.subscription_id, a.risk_score_at_send, "
        "a.risk_score_at_send AS current, a.sent_at, l.label AS location_label "
        "FROM Alert a "
        "JOIN Subscription s ON s.subscription_id = a.subscription_id "
        "JOIN SavedLocation l ON l.location_id = s.location_id "
        f"WHERE 1 = 1{scope} "
        "ORDER BY a.alert_id DESC LIMIT %s",
        (*params, created))
    for r in rows:
        r["current"] = float(r["current"])
    return rows
