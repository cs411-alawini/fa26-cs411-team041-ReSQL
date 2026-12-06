-- Stored procedures.
-- Load with the mysql client, which understands the DELIMITER command:
--   mysql -u <user> -p <database> < database/procedures.sql

DELIMITER //

-- ---------------------------------------------------------------------------
-- sp_run_subscription_alerts
--
-- The subscription alert job (Stage 2, section 2.6). For each active
-- subscription it works out the location's risk score right now, compares it
-- against the last score the user was told about, and sends an alert when the
-- change has reached the threshold that user asked for.
--
-- This logic used to live in Python (backend/app/jobs/alerts.py), which meant
-- one round trip per subscription: read the subscription, read the cell's
-- score, maybe write an alert. Now the whole sweep is one call, and the scoring
-- rule lives next to the data it scores.
--
--   p_user_id      only this user's subscriptions, or NULL for every user
--   p_checked      OUT, how many subscriptions were looked at
--   p_alerts_sent  OUT, how many alerts were created
-- ---------------------------------------------------------------------------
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
  -- subscription's most recent alert with a correlated subquery. The subquery
  -- cannot be folded into the join: it needs ORDER BY ... LIMIT 1 per
  -- subscription, which a plain join would not give.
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
    -- last 30 days, ignoring removed ones and those the community has voted
    -- below zero. The vote total has to be a per-report subquery; joining
    -- ReportVote here would multiply the rows being counted.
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
