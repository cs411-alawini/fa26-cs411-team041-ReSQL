# Traffic Safety Risk Analyzer

## Stage 4 Project Reflection Report

| | |
|---|---|
| **Team** | ReSQL (team041), CS411 Fall 2026 |
| **Members** | Praveen Ramesh Jayasree, Adithyaa Veerabathiran Seran, Sree Vinay Ravuru, Saravanan Rajendran |
| **Project video** | [Watch the project video](https://drive.google.com/file/d/12QMFOGuZ79QRgrYwYi7p0VioX1xXH234/view?usp=sharing) |
| **Repository** | `cs411-alawini/fa26-cs411-team041-ReSQL` |

<!-- TEAM: the per-member entries in section 7 and the table in section 10 are drafted from the
     repository. Each member should confirm or amend their own entry before submission. -->

---

## Executive Summary

Traffic Safety Risk Analyzer joins every fatal US crash from 2022 to 2024 with the weather
recorded on the day at the nearest NOAA station, scores each location under each combination of
weather and light, and uses those scores to recommend the safest route between two points.

The delivered product matches the Stage 1 proposal in purpose and scope. The principal changes
are the replacement of a formula-based risk score with a trained model, the relocation of the
database from Google Cloud SQL to a local MySQL server owing to credential issues, and the
removal of two proposed features that did not warrant development.

| Area | Outcome |
|---|---|
| Data | 112,975 fatal crashes, 21,320 weather stations and 12.3 million daily weather readings |
| Risk model | 75.4% of held-out fatal crashes fall within the 10% of locations ranked most dangerous |
| Application | Five pages with full create, read, update and delete operations on reports, locations and subscriptions |
| Advanced database programs | One stored procedure, one SERIALIZABLE transaction, one data-writing trigger and 59 declarative constraints |
| Quality assurance | 124 backend tests, 50 frontend tests and a 57-check deployment verification script |

---

## 1. Changes in Project Direction

The direction of the project did not change. The Stage 1 proposal set out to join federal crash
records to same-day weather, score locations by risk under given conditions, and recommend routes
accordingly. That is the product delivered. Three changes occurred in the course of delivery.

**The risk score became a trained model.** In Stages 2 and 3 the score was produced by the
`CellRiskCurrent` view, an arithmetic formula over the crash and fatality counts in each grid
cell. The formula could only restate history, and because most 0.1-degree cells record one or two
fatal crashes in three years, the resulting scores were dominated by noise. It was replaced by a
gradient-boosted Poisson model that predicts the expected crash rate of each (cell, condition)
pair from the cell's own history, its neighbours' history, its road mix and its degree of
urbanisation. The model is a drop-in replacement: it uses the same 0-100 scale and the same risk
bands, and it is calibrated so that the two score distributions match
(see [`risk_model.md`](risk_model.md), section 4). The original view remains in the database and
can be selected with a single environment variable.

**The database moved from Google Cloud SQL to a local MySQL 8.4 server owing to credential
issues.**

**Two proposed features were removed.** These are described in section 5.

## 2. Application Usefulness: Achievements and Limitations

### 2.1 Achievements

The question posed in the proposal, *which roads are dangerous, and under what conditions*, is
answered using full-scale data rather than a sample. The database holds 112,975 fatal crashes
from the NHTSA Fatality Analysis Reporting System (FARS) for 2022 to 2024, each joined to the
nearest of 21,320 NOAA stations across 12.3 million daily readings. 99.9% of crashes carry a
station reading.

The safest-route recommender operates as proposed. For a given origin and destination it
retrieves candidate routes, scores each grid cell a route crosses under the selected condition,
and presents fastest, safest and balanced options with the risk difference between them.

The model's performance was evaluated on a held-out year, with data split by one-degree map block
so that neighbouring-cell features cannot leak between training and test sets:

| Model | Poisson deviance | Spearman correlation | Top-10% capture |
|---|---|---|---|
| Trained model | **0.2896** | **0.427** | **75.4%** |
| Cell's own history (the logic of the earlier view) | 2.0460 | 0.381 | 65.7% |

Top-10% capture is the measure most relevant to the product: 75.4% of the held-out year's fatal
crashes fell within the 10% of (cell, condition) pairs the model ranked most dangerous. Correct
ranking of the map is what the route recommender depends on.

### 2.2 Limitations

**Spatial resolution.** A 0.1-degree cell is approximately 11 km across and contains both
interstates and residential streets. The application can identify an area as hazardous under a
given condition. It cannot identify an individual ramp or intersection.

**Absence of exposure data.** No vehicle-miles-travelled data is available. The model therefore
uses crash history, road class and urbanisation as proxies, and it under-scores roads that are
hazardous but lightly used.

**Fatal crashes only.** FARS records fatal crashes. A road that produces frequent injury crashes
but no fatalities is scored as low risk. NHTSA CRSS data, which covers crashes of every severity,
contributes only a national severity weight per condition, because CRSS does not provide usable
coordinates.

**Daily weather resolution.** NOAA GHCN-Daily records whether it rained on a given day, not at
the time of the crash. The police-reported condition in FARS determines each crash's condition
profile, and the station readings provide context.

**Interpretation of scores across conditions.** The score represents the expected number of
fatal crashes, not crashes per mile driven. Because 49,666 of the recorded crashes occurred in
dry daylight against 553 in snow at night, the same location receives a lower score under snow.
Scores are therefore comparable between locations under a single condition, which is the basis on
which the model was validated and on which routes are ranked, but they should not be compared
between conditions. This distinction was identified during demonstration preparation and is
documented in [`risk_model.md`](risk_model.md).

## 3. Changes to the Schema and Data Sources

**Data sources.** The sources are unchanged: NHTSA FARS, NHTSA CRSS and NOAA GHCN-Daily. The
change is one of scale. The proposal was based on one year of FARS data (36,297 crashes); three
years (112,975 crashes) were loaded, because a model that predicts a future year requires more
than one year of history.

**Schema.** Stage 4 added three tables. No Stage 2 table was removed or redefined.

| Table | Purpose |
|---|---|
| `CellRiskML` | The trained model's predicted rate for each (cell, condition) pair; 224,168 rows |
| `RiskModelCalibration` | The fitted parameters that map a predicted rate onto the 0-100 scale, with model version and training time |
| `ModerationLog` | One row per report status change, written by a trigger |

`CellRiskML` and `RiskModelCalibration` exist because training is performed offline in Python
while scoring must occur in SQL, within the queries that the route analyser and the alert
procedure already execute. Writing predictions back to the database avoids a second source of
truth that the rest of the application would have to call out to.

A `FULLTEXT` index was also added to `CrashReport.reason` to support keyword search.

## 4. Changes to the ER Diagram and Table Implementations

The Stage 2 conceptual design was implemented without structural change. All 23 relations in the
Stage 2 logical design exist in the final schema with the same keys. The final database comprises
26 tables, the three additions above, and the `CellRiskCurrent` view.

### 4.1 Design decisions that proved sound

**A derived grid key.** `cell_id` is computed as `FLOOR(lat*10)_FLOOR(lon*10)`, using the same
rule in Python ([`geo.py`](../backend/app/geo.py)) and in SQL (within the alert procedure). It
provides an inexpensive spatial join without a spatial index. Duplicating a two-line rule in two
languages was accepted knowingly; a generated column would have been the tidier alternative.

**A composite foreign key into `DailyWeather`.** `Crash` carries `(weather_station_id,
crash_date)` referencing `DailyWeather (station_id, obs_date)`, rather than copying the day's
measurements onto each crash row. This guarantees that the reading exists, avoids duplicating one
day's weather across every nearby crash, and allows the join to use `DailyWeather`'s primary-key
index. Across 12.3 million rows, this is the difference between an indexed join and a table scan.

**Deliberate redundancy.** `CellRiskScore` materialises an aggregate of `Crash` by cell and
condition, and `Crash.fatalities` duplicates a count obtainable from `Person`. Both are
cross-relation redundancy rather than dependencies within a relation, so Boyce-Codd normal form
is unaffected, and both avoid recomputation on every map request. `CellRiskML` applies the same
decision.

### 4.2 Design elements the team would revise

**The grid as the unit of risk.** A more suitable design would key risk on road segments, using an
OpenStreetMap way identifier or a segment identifier of the team's own, so that a score
describes a road rather than a rectangle containing several. `CellRiskScore`, `CellRiskML`,
`ReportCell` and `Subscription` are all keyed on `cell_id`, so this would be a substantial
change. The grid was selected for ease of joining, and it sets the resolution ceiling of the
entire product.

**`ReportCell`.** This is a one-to-one table holding a single column beside `CrashReport`. It was
separated so that a report's cell could be recomputed without modifying the report row. In
practice it is always read through a join, and an indexed column on `CrashReport` would have been
the simpler design.

## 5. Functionality Added and Removed

### 5.1 Added after Stage 1

| Feature | Rationale |
|---|---|
| Keyword search over report text, county and state names, and weather and light conditions | Stage 4 requirement. A matched place or condition sets the crash filters, so search leads into the data. See [`keyword_search.md`](keyword_search.md) |
| Trained risk model and a `RISK_MODEL` configuration switch | Replaces the noise-dominated formula; either scorer can be selected |
| Moderation history | Every report status change is recorded and visible to administrators |
| Batch spam moderation | Removing a report also removes the same author's other downvoted reports in the same cell, within one transaction |

### 5.2 Removed from the Stage 1 list

| Feature | Rationale |
|---|---|
| Side-by-side comparison view | The route analyser already presents three routes side by side, and the search page supports comparison by filtering to each location in turn. A separate view added no capability |
| Drive-mode assistance | Turn-by-turn navigation with live positioning is a separate product and would not have contributed to the database objectives of the project |

All other items on the Stage 1 functionality list were delivered: report verification by voting,
route history, editing and deletion of saved locations and reports, risk-score subscriptions and
alerts, and administrator moderation.

## 6. Contribution of the Advanced Database Programs

Each program replaced application code with a more robust database-side implementation.

**Stored procedure `sp_run_subscription_alerts`.** The alert job was previously a Python loop that
made three round trips per subscription. With the 391 active subscriptions in the demonstration
database, that amounted to approximately 1,200 queries per run. It is now a single `CALL`. The
scoring rule resides beside the data it scores, so the procedure and the route analyser cannot
diverge, and the procedure selects between the trained model and the earlier view within the
database rather than in two places in Python.

**SERIALIZABLE moderation transaction.** The decision to remove a report is a read followed by a
write: it reads a vote tally, determines from that tally which of the author's other reports to
remove, and then removes them. Under REPEATABLE READ, a concurrent vote is a phantom, so a second
administrator could act on a tally that was never true at any single moment. SERIALIZABLE
prevents phantoms by taking range locks on the rows read. Two administrators moderating the same
burst of spam is the ordinary case, not a hypothetical one.

**Trigger `trg_crashreport_status_log`.** A report's status can change through four paths: the
moderation endpoint, the batch sweep within that transaction, an author resolving their own
report, and direct SQL. Recording the change in application code would require the audit entry to
be written correctly in each path. A trigger enforces the rule once, for all of them.

**Constraints.** The schema declares 29 foreign keys and 30 `CHECK` constraints covering
coordinate ranges, enumerated statuses and roles, score bounds and the rule that a crash date
falls within its data year. Six further triggers enforce rules a foreign key cannot express:
a reviewer must be an administrator, a chosen route option must have been offered, and a person's
vehicle must exist within the same crash.

All database logic is hand-written SQL. The project does not use an object-relational mapper;
[`db.py`](../backend/app/db.py) manages connections only.

The complete code and reasoning are in
[`advanced_database_programs.md`](advanced_database_programs.md).

## 7. Technical Challenges

Each team member documents one challenge encountered during the project, with its cause, its
resolution and the practice adopted as a result.

### 7.1 Restoring the database on a local server (Praveen Ramesh Jayasree)

Following the move to a local MySQL server, the database was rebuilt from a Cloud SQL export. The
export contains tables and data but is not a complete description of the database, and three
discrepancies emerged in sequence.

1. **Triggers are not exported.** All six Stage 2 triggers were absent after the restore. The
   tables and data were intact and no error was raised, so the omission was detectable only when
   a rule that should have rejected a row did not. Re-running `database/triggers.sql` restored
   them.
2. **The exported view retains a definer that does not exist locally.** `CellRiskCurrent` was
   exported as `DEFINER=root@%`, and every query against it failed with error 1449. Re-running
   `database/views.sql` resolved this.
3. **Case sensitivity differs between platforms.** On macOS, MySQL runs with
   `lower_case_table_names=2` and stores view names in lowercase. The deployment verification
   script compared `information_schema` against exact-case names and reported a working view as
   missing. The comparison is now case-insensitive.

As a result, every trigger, view, procedure and index is maintained in a version-controlled SQL
file that can be re-run against a restored database, and the verification script fails, rather
than warns, if any of them is absent.

### 7.2 Full-text search behaviour in MySQL (Adithyaa Veerabathiran Seran)

Keyword search proved materially more involved than estimated, owing to three properties of MySQL
full-text search that are independent of the data.

1. **Natural-language mode discards common terms.** Any term present in more than 50% of rows is
   ignored. The report text uses a small vocabulary repeated across many rows, so the most useful
   search terms were exactly those discarded. Boolean mode applies no such threshold and was
   adopted.
2. **Boolean mode assigns meaning to operator characters and provides no escape for them.**
   Input such as `C++` produces a syntax error rather than an empty result. User text is
   therefore never passed to the parser: words are extracted and the expression is rebuilt as
   required, prefix-matched terms.
3. **Short words and stopwords are not indexed.** InnoDB omits words shorter than
   `innodb_ft_min_token_size` (3 by default) and a built-in stopword list, so a search on a
   two-letter word returns nothing and gives no indication why. A `LIKE` condition now runs
   alongside the `MATCH`, relevance retains the ordering, and the response reports which terms
   reached the index so that the fallback is visible.

### 7.3 Silent failure modes in MySQL stored programs (Sree Vinay Ravuru)

Two defects in the Stage 4 database programs produced no error, which made them harder to
diagnose than a failure would have been.

1. **`SELECT ... INTO` that matches no rows raises the `NOT FOUND` condition.** The alert
   procedure declares a `CONTINUE HANDLER FOR NOT FOUND` to terminate its cursor loop. A
   calibration lookup written as a plain `SELECT ... INTO` therefore set the loop's completion
   flag on a database without a trained model, and the sweep returned `checked = 0` having
   examined nothing. The lookup is now written as scalar subqueries, `SELECT (SELECT ...),
   (SELECT ...) INTO a, b`, which always return one row, possibly of NULLs, so the handler cannot
   fire. Any statement within a procedure that can return no rows is treated as a potential
   trigger of the handler.
2. **`FOR UPDATE` is not permitted on a grouped query.** Locking the vote tally with
   `SELECT ... GROUP BY ... FOR UPDATE` is rejected by MySQL. Raising the whole transaction to
   SERIALIZABLE provides the same locking, because InnoDB converts plain `SELECT` statements into
   locking reads at that level. The level is set with `SET TRANSACTION ISOLATION LEVEL`, without
   `SESSION` or `GLOBAL`, so that it applies to that transaction only.

### 7.4 Evaluating a model on spatial data (Saravanan Rajendran)

Training the risk model was straightforward. Evaluating it correctly required three decisions.

1. **Random splits leak spatial information.** Each cell's features include its neighbours' crash
   history, so a random cell-level split places a cell in training and its neighbour in test, and
   the neighbour features carry the answer across. Initial results appeared strong and were not
   meaningful. Data was instead split by whole one-degree blocks, 185 of 929 held out, so that a
   neighbourhood falls entirely on one side of the split.
2. **Accuracy is a poor measure for sparse counts.** Nearly every (cell, condition) pair records
   no crash in a given year, so predicting zero everywhere performs well on mean absolute error
   and has no value. The model is assessed on Poisson deviance, Spearman correlation and top-10%
   capture, the last of which corresponds directly to how the route recommender uses the map.
3. **A replacement scorer must preserve the score scale.** Changing the scorer must reorder the
   map without redefining the scale, or every subscription threshold a user has set would silently
   change meaning. The score curve was fitted so that the model's distribution matches that of
   the earlier view, which reduces to a single least-squares fit after a change of variables.

The weather-exposure features were also evaluated and found to add no measurable improvement
(deviance 0.2896 with them, 0.2893 without). They remain in the pipeline, and the result is
documented in [`risk_model.md`](risk_model.md).

## 8. Other Changes Relative to the Original Proposal

| Area | Proposal | Delivered |
|---|---|---|
| Database hosting | Google Cloud SQL | Local MySQL 8.4 server, owing to credential issues |
| Data volume | One year of FARS; one year of weather | Three years of FARS; 12.3 million weather readings |
| User interface | Low-fidelity mockup | Implemented across five pages: Analyze, Search, Saved, Reports and Profile |
| Testing | Not specified | 124 backend tests against a real MySQL database, so that constraints, triggers and the view are exercised; 50 frontend tests; and a 57-check verification script covering every trigger, procedure and index |

## 9. Future Work

1. **Score road segments rather than grid cells.** This is the single change that would most
   improve the product. It raises the resolution from approximately 11 km to an individual road
   and makes statements about specific ramps possible. It requires re-keying `CellRiskScore`,
   `CellRiskML`, `ReportCell` and `Subscription`, and map-matching each crash to a segment.
2. **Incorporate exposure data.** State DOT annual average daily traffic counts would allow crash
   rates to be modelled per vehicle-mile rather than per cell, distinguishing roads that are
   dangerous from roads that are merely busy. This is the largest source of bias in the current
   model.
3. **Use CRSS data at the location level.** All-severity data would allow roads that injure
   without killing to be scored. CRSS is a sample with coarse geography, so this requires a model
   that combines a census (FARS) with a survey (CRSS).
4. **Use hourly weather.** GHCN-Hourly or ASOS observations would replace "it rained that day"
   with "it was raining at the time", which is the join on which the project is premised and
   which is currently approximated.
5. **Automate retraining and model promotion.** Training is currently a manual script. It should
   run when a year of FARS data is loaded, record a new `model_version`, and allow a candidate
   model to be compared with the live one before promotion. `RiskModelCalibration` already stores
   a version and timestamp.
6. **Make the alert procedure incremental.** The procedure sweeps every active subscription on
   each run. It should process only subscriptions whose cell score has changed since the last
   run, which `CellRiskML.computed_at` makes possible.

## 10. Division of Labour and Teamwork

| Member | Stage 1 responsibility | Delivered |
|---|---|---|
| Praveen Ramesh Jayasree | Database and data ingestion | Schema; FARS, GHCN and CRSS loader; crash-to-station join; migration to a local server |
| Adithyaa Veerabathiran Seran | Search and lookup, end to end | Crash search backend and interface; statistical breakdowns; keyword search |
| Sree Vinay Ravuru | CRUD and records, end to end | Saved locations, crash reports, voting, accounts, subscriptions and alerts; the stored procedure, transaction and trigger |
| Saravanan Rajendran | Creative component | Safest-route recommender; route scoring and the fastest, safest and balanced comparison; the machine-learning risk model |

**Assessment.** Dividing work by feature rather than by layer was effective. Each member owned a
vertical slice from SQL to screen, so no member waited on another's API, and the author of a
query was also the person who observed its performance.

The principal difficulty arose at the boundaries between features. The risk score is consumed by
the route recommender, the map, the subscription alerts and the search page, and it was owned by
a single member. When it changed from a view to a model, four features had to change with it.
Keeping the scorer behind a single interface with both implementations selectable made the change
a matter of configuration rather than a rewrite.

For future work of this kind, the team would agree shared contracts in writing before dividing the
work: the risk score definition, the cell identifier rule and the API response shapes.

---

## Appendix: Related Documentation

| Document | Contents |
|---|---|
| [`risk_model.md`](risk_model.md) | Model design, evaluation, calibration and limitations |
| [`advanced_database_programs.md`](advanced_database_programs.md) | Source code and rationale for the stored procedure, transaction and trigger |
| [`keyword_search.md`](keyword_search.md) | Keyword search queries and design |
| [`stage2_database_design-p2.md`](stage2_database_design-p2.md) | Conceptual and logical database design |
| [`Project_Proposal.md`](Project_Proposal.md) | Stage 1 proposal |
