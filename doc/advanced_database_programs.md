# Advanced database programs

Three programs push work the application used to do in Python into the database: a **stored
procedure** that runs the whole subscription alert sweep in one call, a **transaction** that
makes an admin's moderation decision atomic and isolated, and a **trigger** that records every
status change a report goes through. Each one is reachable from the UI; the last section says
how to reach it and what it does.

Source files:

| Program | File | Called from |
|---|---|---|
| `sp_run_subscription_alerts` | [`database/procedures.sql`](../database/procedures.sql) | [`backend/app/jobs/alerts.py`](../backend/app/jobs/alerts.py) |
| Moderation transaction | [`backend/app/api/reports.py`](../backend/app/api/reports.py) (`moderate`) | `PATCH /api/reports/<id>/moderate` |
| `trg_crashreport_status_log` | [`database/triggers.sql`](../database/triggers.sql) | fires on any `UPDATE CrashReport` |

---

## 1. Stored procedure — `sp_run_subscription_alerts`

### What it does

A subscription says "tell me when the risk at this saved location, under this weather and light
condition, moves by at least N points". The job walks every active subscription, works out the
location's risk score right now, compares it against the last score that user was told about,
and inserts an `Alert` when the change has reached that user's threshold.

This used to be a Python loop in `backend/app/jobs/alerts.py`: one round trip to read the
subscriptions, then one round trip per subscription to score its cell, then another to write the
alert. With 391 subscriptions in the demo database that is close to 800 queries. As a procedure
it is a single `CALL`, and the scoring rule now lives next to the data it scores.

### Why it needs to be a procedure, not a query

The body is not expressible as one statement. It holds a cursor loop with per-row branching: the
score comes from the trained ML model when one has been trained, and from the Stage 2 view when
it has not, and the insert is conditional on a per-subscription threshold. Two advanced queries
sit inside it:

- **The cursor query** joins `Subscription` to `SavedLocation` and pulls each subscription's most
  recent alert with a correlated subquery. The subquery cannot be folded into the join: it needs
  `ORDER BY ... LIMIT 1` *per subscription*, which a plain join does not give.
- **The recent-reports query** is an aggregation over a join of `ReportCell` and `CrashReport`,
  with a correlated subquery in the `WHERE` clause. The vote total has to be a per-report
  subquery; joining `ReportVote` into the same query would multiply the rows being counted and
  make `COUNT(*)` wrong.

### Code

```sql
DELIMITER //

DROP PROCEDURE IF EXISTS sp_run_subscription_alerts//
CREATE PROCEDURE sp_run_subscription_alerts(
  IN  p_user_id     INT,
  OUT p_checked     INT,
  OUT p_alerts_sent INT
)
BEGIN
  DECLARE v_done       BOOLEAN DEFAULT FALSE;
  DECLARE v_sub_id     INT;
  DECLARE v_cond       TINYINT;
  DECLARE v_threshold  DECIMAL(5,2);
  DECLARE v_baseline   DECIMAL(5,2);
  DECLARE v_lat        DECIMAL(9,6);
  DECLARE v_lon        DECIMAL(10,6);
  DECLARE v_last       DECIMAL(5,2);
  DECLARE v_cell       VARCHAR(12);
  DECLARE v_recent     INT;
  DECLARE v_rate       DECIMAL(10,5);
  DECLARE v_previous   DECIMAL(5,2);
  DECLARE v_current    DECIMAL(5,2);
  DECLARE v_scale_k    DECIMAL(10,6);
  DECLARE v_shape      DECIMAL(10,6);

  -- Advanced query 1: joins Subscription to SavedLocation and pulls each
  -- subscription's most recent alert with a correlated subquery.
  DECLARE cur_subs CURSOR FOR
    SELECT s.subscription_id, s.condition_id, s.alert_threshold, s.baseline_score,
           l.latitude, l.longitude,
           (SELECT a.risk_score_at_send
              FROM Alert a
             WHERE a.subscription_id = s.subscription_id
             ORDER BY a.sent_at DESC, a.alert_id DESC
             LIMIT 1) AS last_sent
      FROM Subscription s
      JOIN SavedLocation l ON l.location_id = s.location_id
     WHERE s.is_active = TRUE
       AND (p_user_id IS NULL OR l.user_id = p_user_id);

  DECLARE CONTINUE HANDLER FOR NOT FOUND SET v_done = TRUE;

  SET p_checked = 0;
  SET p_alerts_sent = 0;

  -- Which curve turns a predicted crash rate into a 0-100 score. Written as
  -- scalar subqueries so the statement always returns exactly one row: a
  -- SELECT ... INTO that finds nothing would fire the NOT FOUND handler above
  -- and end the loop before it started.
  SELECT (SELECT scale_k     FROM RiskModelCalibration ORDER BY trained_at DESC LIMIT 1),
         (SELECT shape_alpha FROM RiskModelCalibration ORDER BY trained_at DESC LIMIT 1)
    INTO v_scale_k, v_shape;

  OPEN cur_subs;
  sweep: LOOP
    FETCH cur_subs INTO v_sub_id, v_cond, v_threshold, v_baseline, v_lat, v_lon, v_last;
    IF v_done THEN
      LEAVE sweep;
    END IF;

    SET p_checked = p_checked + 1;
    -- Same rule as backend/app/geo.py: cell_id = FLOOR(lat*10)_FLOOR(lon*10).
    SET v_cell = CONCAT(FLOOR(v_lat * 10), '_', FLOOR(v_lon * 10));

    -- Advanced query 2: aggregation over a join, with a correlated subquery in
    -- the WHERE clause. Counts the community reports filed in this cell in the
    -- last 30 days, ignoring removed ones and those voted below zero.
    SELECT COUNT(*)
      INTO v_recent
      FROM ReportCell rc
      JOIN CrashReport cr ON cr.report_id = rc.report_id
     WHERE rc.cell_id = v_cell
       AND cr.status <> 'removed'
       AND cr.reported_at >= NOW() - INTERVAL 30 DAY
       AND (SELECT COALESCE(SUM(v.vote), 0)
              FROM ReportVote v
             WHERE v.report_id = cr.report_id) >= 0;

    IF v_scale_k IS NOT NULL AND v_shape IS NOT NULL THEN
      -- The trained model: look up the cell's predicted crashes per year and
      -- put it on the 0-100 scale, adding today's reports in the same units.
      SELECT COALESCE((SELECT m.predicted_rate
                         FROM CellRiskML m
                        WHERE m.cell_id = v_cell
                          AND m.condition_id = v_cond), 0)
        INTO v_rate;
      SET v_current = LEAST(100, ROUND(
            100 * (1 - EXP(-POW((v_rate + 0.5 * v_recent) / v_scale_k, v_shape))), 2));
    ELSE
      -- No trained model in this database: fall back to the Stage 2 view,
      -- which already folds the recent reports into its own score.
      SELECT COALESCE((SELECT c.risk_score
                         FROM CellRiskCurrent c
                        WHERE c.cell_id = v_cell
                          AND c.condition_id = v_cond), 0)
        INTO v_current;
    END IF;

    -- What the user was last told: their newest alert, or the score when they
    -- subscribed if they have never been alerted.
    SET v_previous = COALESCE(v_last, v_baseline);

    IF ABS(v_current - v_previous) >= v_threshold THEN
      INSERT INTO Alert (subscription_id, risk_score_at_send)
      VALUES (v_sub_id, v_current);
      SET p_alerts_sent = p_alerts_sent + 1;
    END IF;
  END LOOP sweep;
  CLOSE cur_subs;
END//

DELIMITER ;
```

### A MySQL detail worth recording

`SELECT ... INTO` that matches no rows fires the `NOT FOUND` handler, which here sets `v_done`
and ends the cursor loop. The first version of the calibration lookup was a plain
`SELECT scale_k, shape_alpha FROM RiskModelCalibration ... INTO v_scale_k, v_shape`, and on a
database with no trained model it silently terminated the sweep before it started: the procedure
returned `checked = 0` and nobody got an alert. Writing it as scalar subqueries guarantees one
row (possibly of `NULL`s), so the handler never fires and the `IF` branch below does its job.

### Evidence it runs

```
$ curl -X POST 'http://127.0.0.1:5000/api/alerts/run?scope=all' -H 'Authorization: Bearer <admin>'
{"checked": 391, "alerts_created": 342, "scope": "all", "alerts": [...]}

$ # immediately again: everyone has now been told, so nothing crosses its threshold
{"checked": 391, "alerts_created": 0, "scope": "all", "alerts": []}
```

---

## 2. Transaction — admin moderation with a sweep

### What it does

`PATCH /api/reports/<id>/moderate` sets one report's status. When the new status is `removed` it
also sweeps up **the same author's other active reports in the same grid cell that the community
has voted down** (net votes `<= -2`). Spam arrives in batches: someone who files one bad report
in a place has usually filed several, and making an admin remove them one at a time is both slow
and unsafe.

### Why it needs an explicit isolation level

The decision is a read-then-write: it counts votes, decides from those counts which reports to
remove, and then removes them. Two things can go wrong under the server default of REPEATABLE
READ:

- A second admin, or an ordinary user voting, can insert a `ReportVote` row that the first
  admin's snapshot never sees. REPEATABLE READ gives a stable snapshot of rows that *existed*,
  but the sweep's predicate is `SUM(vote) <= -2` over a range — a **phantom** vote changes which
  reports qualify, and both admins can then act on a tally that was never true at any single
  moment.
- A new `CrashReport` by the same author in the same cell is likewise a phantom: it should either
  be swept or not, consistently, not "not swept because it arrived after my snapshot but before
  my `UPDATE`".

`SERIALIZABLE` is the level that forbids phantoms. Under it InnoDB converts the plain `SELECT`s
in the transaction into locking reads and takes next-key (range) locks on the index ranges they
cover, so a concurrent voter or report-writer in that range waits until this admin commits
instead of slipping in between the read and the write.

`SELECT ... FOR UPDATE` was the first thing tried and is not usable here: the tally query uses
`GROUP BY`, and MySQL rejects `FOR UPDATE` on a grouped query. Raising the whole transaction to
SERIALIZABLE gets the same locking without restructuring the queries.

The level is set with `SET TRANSACTION ISOLATION LEVEL ...` — **no `SESSION`, no `GLOBAL`** — so
it applies to the next transaction only and the rest of the request keeps REPEATABLE READ.

### Code — the transaction helper

From [`backend/app/db.py`](../backend/app/db.py):

```python
#: Isolation levels a caller may ask for. Whitelisted because the level cannot be a bound
#: parameter: MySQL only accepts it as literal SQL.
ISOLATION_LEVELS = frozenset({
    "READ UNCOMMITTED", "READ COMMITTED", "REPEATABLE READ", "SERIALIZABLE",
})


@contextmanager
def transaction(isolation: str | None = None):
    """Run a block as one transaction.

    With `isolation` the level is set for this transaction only (MySQL's `SET TRANSACTION`
    without SESSION or GLOBAL), so the rest of the request keeps the server default of
    REPEATABLE READ. The level has to be chosen before the transaction opens, so any reads
    already made in this request are rolled back first; they are only reads.
    """
    db = get_db()
    if isolation is not None:
        level = isolation.upper()
        if level not in ISOLATION_LEVELS:
            raise ValueError(f"Unknown isolation level {isolation!r}")
        db.rollback()
        with db.cursor() as cur:
            cur.execute(f"SET TRANSACTION ISOLATION LEVEL {level}")
        db.begin()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
```

### Code — the two advanced queries and the transaction

From [`backend/app/api/reports.py`](../backend/app/api/reports.py):

```sql
-- Advanced query 1: the report with its vote tally. Joining ReportVote multiplies the report
-- row, so the counts have to come from an aggregate over the join with GROUP BY.
SELECT cr.report_id, cr.user_id, cr.status, rc.cell_id,
       COALESCE(SUM(v.vote), 0) AS net_votes,
       COUNT(v.user_id)         AS vote_count
FROM CrashReport cr
LEFT JOIN ReportCell rc ON rc.report_id = cr.report_id
LEFT JOIN ReportVote v  ON v.report_id = cr.report_id
WHERE cr.report_id = %s
GROUP BY cr.report_id, cr.user_id, cr.status, rc.cell_id;

-- Advanced query 2: the same author's other active reports in the same cell that the community
-- has voted down. The vote total has to be a correlated subquery, not another join: joining
-- ReportVote again would multiply these rows and the <= test would be meaningless.
SELECT cr.report_id, cr.reason,
       (SELECT COALESCE(SUM(v.vote), 0) FROM ReportVote v WHERE v.report_id = cr.report_id) AS net_votes
FROM CrashReport cr
JOIN ReportCell rc ON rc.report_id = cr.report_id
WHERE cr.user_id = %s
  AND rc.cell_id = %s
  AND cr.report_id <> %s
  AND cr.status = 'active'
  AND (SELECT COALESCE(SUM(v.vote), 0) FROM ReportVote v WHERE v.report_id = cr.report_id) <= %s;
```

```python
#: A report this far below zero is treated as rejected by the community.
DOWNVOTED_AT = -2


@bp.patch("/reports/<int:report_id>/moderate")
@admin_required
def moderate(report_id: int):
    _load(report_id)
    status = one_of(json_body().get("status"), "status", ("active", "resolved", "removed"))
    admin_id = g.user["user_id"]
    swept: list[dict] = []

    with transaction(isolation="SERIALIZABLE"):
        tally = query_one(_MODERATE_TALLY_SQL, (report_id,))
        if tally is None:
            raise not_found("report")

        if status == "removed" and tally["cell_id"]:
            swept = query(_MODERATE_SWEEP_SQL,
                          (tally["user_id"], tally["cell_id"], report_id, DOWNVOTED_AT))
            if swept:
                ids = [r["report_id"] for r in swept]
                execute(
                    "UPDATE CrashReport SET status = 'removed', reviewed_by = %s, "
                    f"reviewed_at = CURRENT_TIMESTAMP WHERE report_id IN ({placeholders(len(ids))})",
                    (admin_id, *ids),
                )

        execute("UPDATE CrashReport SET status = %s, reviewed_by = %s, reviewed_at = CURRENT_TIMESTAMP "
                "WHERE report_id = %s", (status, admin_id, report_id))

    return jsonify({
        "report": _load(report_id),
        "net_votes": int(tally["net_votes"]),
        "also_removed": [{"report_id": r["report_id"], "reason": r["reason"],
                          "net_votes": int(r["net_votes"])} for r in swept],
    })
```

Everything inside the `with` block commits together or not at all: if the second `UPDATE` fails,
the sweep is rolled back too, so the database never ends up having removed the author's other
reports while leaving the one the admin actually picked untouched.

### Evidence it runs

One author filed three reports in cell `401_-883`; two of them were voted to −2.

```
$ curl -X PATCH .../api/reports/1506/moderate -d '{"status":"removed"}'
{
  "report":  { "report_id": 1506, "status": "removed", ... },
  "net_votes": 0,
  "also_removed": [
    { "report_id": 1507, "reason": "UI demo: already downvoted A", "net_votes": -2 },
    { "report_id": 1508, "reason": "UI demo: already downvoted B", "net_votes": -2 }
  ]
}
```

---

## 3. Trigger — `trg_crashreport_status_log`

### What it does

**Event:** `AFTER UPDATE ON CrashReport`.
**Condition:** the status actually changed (`NEW.status <> OLD.status`).
**Action:** insert a row into `ModerationLog` recording the old status, the new status, who made
the change and when.

The point is that it catches *every* path. A report's status changes from the moderation
endpoint, from the sweep inside that same transaction, from the author marking their own report
resolved, and from anyone running SQL by hand. Writing the audit row in Python would have meant
remembering to do it in four places and getting it wrong in the fifth. In the trigger it is one
rule, enforced by the database.

### Code — the table

From [`database/schema.sql`](../database/schema.sql):

```sql
CREATE TABLE ModerationLog (
  log_id     INT NOT NULL AUTO_INCREMENT,
  report_id  INT NOT NULL,
  old_status VARCHAR(20) NOT NULL,
  new_status VARCHAR(20) NOT NULL,
  changed_by INT NULL,
  changed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  PRIMARY KEY (log_id),
  CONSTRAINT fk_mlog_report FOREIGN KEY (report_id) REFERENCES CrashReport (report_id) ON DELETE CASCADE,
  CONSTRAINT fk_mlog_user   FOREIGN KEY (changed_by) REFERENCES AppUser (user_id) ON DELETE SET NULL,
  CONSTRAINT chk_mlog_old    CHECK (old_status IN ('active','resolved','removed')),
  CONSTRAINT chk_mlog_new    CHECK (new_status IN ('active','resolved','removed')),
  CONSTRAINT chk_mlog_change CHECK (old_status <> new_status),
  INDEX idx_mlog_report (report_id, changed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
```

`chk_mlog_change` is deliberate: the log must never hold a row saying nothing changed. It is a
second line of defence behind the trigger's own `IF`, and it would make a future bug in that `IF`
fail loudly instead of filling the table with noise.

### Code — the trigger

From [`database/triggers.sql`](../database/triggers.sql):

```sql
DELIMITER //

-- Record every status change a report goes through.
-- Event: AFTER UPDATE on CrashReport. Condition: the status actually changed.
-- Action: INSERT a row into ModerationLog, so admins can see the history of a report
-- whoever made the change and however it was made.
CREATE TRIGGER trg_crashreport_status_log
AFTER UPDATE ON CrashReport
FOR EACH ROW
BEGIN
  IF NEW.status <> OLD.status THEN
    INSERT INTO ModerationLog (report_id, old_status, new_status, changed_by)
    VALUES (NEW.report_id, OLD.status, NEW.status, NEW.reviewed_by);
  END IF;
END//

DELIMITER ;
```

### Evidence it runs

```
$ curl .../api/reports/1506/history -H 'Authorization: Bearer <admin>'
{"history": [{"log_id": 11, "old_status": "active", "new_status": "removed",
              "changed_at": "2026-12-06T06:37:12Z", "changed_by": "VerifyAdmin"}]}
```

Updating a report's `reason` without touching its status writes no row, and the sweep inside the
moderation transaction writes one row per report it removed — including the ones the admin never
clicked on. Both are covered by
[`backend/tests/test_api_records.py`](../backend/tests/test_api_records.py)
(`test_status_trigger_logs_every_change`,
`test_moderation_sweeps_the_author_s_other_downvoted_reports`).

---

## The other six triggers

`database/triggers.sql` also holds six constraint-enforcing triggers written for Stage 2
(section 6.3 of [`doc/stage2_database_design-p2.md`](stage2_database_design-p2.md)). They raise
`SIGNAL SQLSTATE '45000'` rather than writing anything, which is why
`trg_crashreport_status_log` was added for this stage: it is the one whose action is DML.

| Trigger | Rule it enforces |
|---|---|
| `trg_crashreport_review_bi` / `_bu` | `reviewed_by` must be an admin, and removing a report requires `reviewed_by` and `reviewed_at` |
| `trg_person_vehicle_bi` / `_bu` | a person's `veh_no` must name a vehicle in the same crash (0 means a non-motorist) |
| `trg_routerequest_choice_bi` / `_bu` | a chosen route option must be one that was actually offered |

## Constraints

The schema carries 29 foreign keys and 30 `CHECK` constraints — latitude and longitude ranges,
enumerated statuses and roles, non-negative counts, score bounds, `crash_date` matching
`data_year`, and so on. They are tested as a group in
[`backend/tests/test_schema_rules.py`](../backend/tests/test_schema_rules.py), which asserts that
each violating statement is rejected by MySQL rather than silently stored.

---

## Where to find them in the running app

| Program | Page | What to do |
|---|---|---|
| Stored procedure | **Saved → Alerts & subscriptions** | "Check my subscriptions now" runs it over your own subscriptions; admins also get "Run alert job now", which runs it for every user and reports how many were checked |
| Transaction | **Reports** (signed in as an admin) | Set a report's status to *Removed*. The banner above the list says what the sweep did: "Also removed 2 other downvoted reports by … in the same area: #1507 (−2), #1508 (−2)" |
| Trigger | **Reports** (signed in as an admin) | The **History** button on a report lists the rows `ModerationLog` holds for it: `active → removed · 6 Dec 2026, 12:37 AM · VerifyAdmin` |
