# Project Report — Traffic Safety Risk Analyzer

**Team:** ReSQL (team041)
**Members:** Praveen Ramesh Jayasree, Adithyaa Veerabathiran Seran, Sree Vinay Ravuru, Saravanan Rajendran

---

## 1. Changes in the direction of the project

The direction did not change. What we proposed in Stage 1 — join federal crash records to the
weather on the day of the crash, score places by how dangerous they are under a given
condition, and use those scores to recommend a route — is what we built.

Three things changed in how we got there.

**The risk score became a learned model.** Stage 1 described "a computed risk score" without
saying how it was computed. Through Stage 3 that was the `CellRiskCurrent` view: an arithmetic
formula over the crash and fatality counts already in a cell. It worked, but it could only ever
repeat history back at the user, and in a 0.1-degree grid most cells have seen one or two fatal
crashes in three years, so the score was mostly noise. We replaced it with a gradient-boosted
Poisson model that predicts next year's crash rate for each (cell, condition) pair from the
cell's own history, its neighbours', the road mix and urbanisation. It is a drop-in: same
0-100 scale, same bands, calibrated so the two distributions match (section 4 of
[`doc/risk_model.md`](risk_model.md)). The old view is still in the database and still
selectable with one environment variable, which is how we compared them.

**The database moved from Google Cloud SQL to a local MySQL 8.4 server.** We lost access to the
GCP project late in the semester, and our TA asked us to stand the same database up locally.
We did, from the Cloud SQL export, with no data loss. This cost us the GCP extra credit, which
requires both the application and the database to be hosted there.

**Two proposal features were dropped.** See section 5.

## 2. What the application achieved, and what it did not

### Achieved

The core question the proposal set out to answer — *which roads are dangerous, and under what
conditions* — is answered, and answered with real data rather than a demo subset: 112,975 fatal
crashes from FARS 2022–2024, every one of them joined to the nearest of 21,320 NOAA weather
stations across 12.3 million daily readings. 99.9% of crashes carry a station reading.

The safest-route recommender works and is the part we would show first. Given A and B it
fetches route candidates, scores every 0.1-degree cell each one crosses under the chosen
condition, and presents fastest / safest / balanced with the risk difference between them.

The model is measurably better than what it replaced. On a held-out year, split by 1-degree
block so that neighbour features cannot leak:

| model | Poisson deviance | Spearman | top-10% capture |
|---|---|---|---|
| ML model | **0.2896** | **0.427** | **75.4%** |
| the cell's own history (the Stage 2 view's logic) | 2.0460 | 0.381 | 65.7% |

Top-10% capture is the number that matters for the product: 75.4% of 2024's fatal crashes fell
inside the 10% of (cell, condition) pairs the model ranked most dangerous. Ranking the map
correctly is exactly what the route recommender depends on.

### Not achieved

**The grid is too coarse to be advice.** A 0.1-degree cell is about 11 km across and mixes an
interstate with the residential streets beside it. The application can honestly say "this area
is dangerous in snow at night"; it cannot say "this ramp is". A user would want the latter.

**We have no exposure data.** Without vehicle-miles-travelled we cannot distinguish a road that
is dangerous per mile driven from one that is merely busy. The model uses crash history, road
class and urbanisation as proxies, which systematically under-scores dangerous roads that few
people use.

**Fatal crashes only.** FARS records deaths. A road that produces constant injury crashes and no
fatalities looks safe to us. CRSS enters only as a national per-condition severity weight, not
per cell, because CRSS is a sample without usable coordinates.

**Daily weather, not weather at the moment.** GHCN-Daily says it rained that day, not that it
was raining at 02:14. The police-reported condition in FARS is what actually drives the
condition profile; the station readings are context around it.

**A score means less than it looks like it means across conditions.** Because the score is
expected crashes and not crashes per mile, and because 49,666 of our crashes happened in dry
daylight against 553 in snow at night, the same place scores *lower* under snow. The model
ranks places against each other under one condition — which is what top-10% capture measures
and what the route recommender uses — and does not rank conditions against each other. We only
noticed how readily this misleads when preparing the demo, which is itself a lesson: we should
have asked what the number means to a user much earlier than we did.

These are limits of the data, and we would rather state them than let the interface imply a
precision the numbers do not have.

## 3. Did we change the schema or the source of the data?

**The sources did not change.** NHTSA FARS, NHTSA CRSS and NOAA GHCN-Daily, exactly as proposed.
What changed is scale: the proposal costed one year of FARS (36,297 crashes), and we loaded
three (112,975), because a model that predicts next year needs more than one year to learn from.

**The schema changed in Stage 4**, by three tables, all additions — nothing from Stage 2 was
removed or redefined:

| Table | Why |
|---|---|
| `CellRiskML` | the trained model's prediction per (cell, condition); 224,168 rows |
| `RiskModelCalibration` | the fitted `K` and `alpha` that map a predicted rate onto the 0-100 scale, plus the model version and when it was trained |
| `ModerationLog` | one row per report status change, written by a trigger |

`CellRiskML` and `RiskModelCalibration` exist because training happens offline in Python but
scoring has to happen in SQL, inside the same queries the route analyser and the alert procedure
already run. Writing predictions back into the database was the only way to keep the model from
becoming a second source of truth the rest of the application had to call out to.

We also added a `FULLTEXT` index on `CrashReport.reason` for keyword search.

## 4. Changes to the ER diagram and the table implementations

The Stage 2 conceptual design survived implementation intact. All 23 relations in the Stage 2
logical design exist in the final schema with the same keys; the final database has 26 tables,
the three above being the additions, plus the `CellRiskCurrent` view.

The design decisions we would defend, and the one we would change:

**`GridCell` as a derived key was right.** `cell_id = FLOOR(lat*10)_FLOOR(lon*10)` is computed
identically in Python ([`backend/app/geo.py`](../backend/app/geo.py)) and in SQL (inside
`sp_run_subscription_alerts`). It gave us a cheap spatial join without a spatial index and
without PostGIS. Having the same two-line rule in two languages is a duplication we accepted
knowingly; a generated column would have been tidier.

**The composite foreign key into `DailyWeather` was right.** `Crash` carries
`(weather_station_id, crash_date)` referencing `DailyWeather (station_id, obs_date)` rather than
copying the day's rainfall onto the crash row. That guarantees the reading exists, avoids
duplicating one day's weather across every crash near a station, and the join uses
`DailyWeather`'s primary key. Across 12.3 million weather rows this is the difference between a
join and a table scan.

**The deliberate redundancy was right.** `CellRiskScore` materialises an aggregate of `Crash`
grouped by cell and condition, and `Crash.fatalities` duplicates a count obtainable from
`Person`. Both are cross-relation redundancy, not a dependency inside a relation, so BCNF is
unaffected; both exist because recomputing them per map request is too slow. `CellRiskML` is the
same decision made a second time, for the same reason.

**What we would change: the grid.** If we started again we would not key risk on a fixed
0.1-degree square. We would key it on road segments — an OSM way id, or a segment id of our own
— so that a score describes a road rather than a box containing several. Everything downstream
(`CellRiskScore`, `CellRiskML`, `ReportCell`, `Subscription`) is keyed on `cell_id`, so this is
not a small change, which is exactly why it is worth saying: the grid was chosen in week three
for ease of joining and it set the resolution ceiling of the entire product.

**What we would also change: `ReportCell`.** It is a 1:1 table holding one column beside
`CrashReport`. We separated it so that a report's cell could be recomputed without touching the
report row, but in practice it is always read with a join, and it should have been a column on
`CrashReport` with an index.

## 5. Functionalities added and removed

### Added after Stage 1

- **Keyword search** (a Stage 4 requirement): one box searching report text with FULLTEXT
  relevance ranking, county and state names, and the weather and light vocabularies. A matched
  place or condition is clickable and sets the crash filters, so search is a way into the data
  rather than a list. [`doc/keyword_search.md`](keyword_search.md)
- **The ML risk model** and the `RISK_MODEL` switch that lets either scorer be selected.
- **Moderation history.** Every status change a report goes through is recorded and visible to
  admins.
- **Bulk spam moderation.** Removing a report also removes that author's other downvoted reports
  in the same cell, in one transaction.

### Removed from Stage 1

- **The side-by-side comparison view.** Stage 2 noted it needed no schema of its own; it also
  turned out to need no page of its own. The search page already answers "is A worse than B" by
  filtering to each in turn, and the route analyser compares three routes side by side already,
  which is the comparison users actually wanted.
- **Drive-mode assistance** ("similar to Google Maps"). This was out of scope the moment we
  looked at it honestly: turn-by-turn navigation with live positioning is a product, not a
  feature, and it would have added nothing to the database work this course is about. We should
  not have put it in the proposal.

Everything else on the Stage 1 functionality list shipped: report verification by voting, route
history, edit and delete of saved locations and reports, risk-score subscriptions and alerts,
and the admin moderation view.

## 6. How the advanced database programs complement the application

They are not demonstrations bolted on for the rubric; each one replaced application code that
was worse.

**`sp_run_subscription_alerts`** was a Python loop making three round trips per subscription:
read the subscription, score its cell, maybe write an alert. With the 391 active subscriptions
in our demo database that is close to 1,200 queries. It is now one `CALL`. More importantly the scoring rule lives beside the
data it scores, so the procedure and the route analyser cannot drift apart, and the procedure
branches on whether a trained model exists — the fallback to the Stage 2 view is in the
database, not in two places in Python.

**The moderation transaction** exists because the decision it makes is a read-then-write over a
count. It reads a vote tally, decides from that tally which of an author's other reports to
remove, and then removes them. At REPEATABLE READ a concurrent vote is a phantom: a second admin
can act on a tally that was never true at any single moment. `SERIALIZABLE` is the level that
forbids phantoms, and under it InnoDB takes range locks on what the reads cover. This is not a
hypothetical — two admins moderating the same spam burst is the ordinary case.

**`trg_crashreport_status_log`** exists because a report's status changes from four places: the
moderation endpoint, the sweep inside that transaction, an author resolving their own report,
and hand-written SQL. Writing the audit row in Python would have meant remembering it in four
places and getting it wrong in the fifth. In the trigger it is one rule.

**The constraints** carry the rules the application would otherwise have to re-check on every
path: 29 foreign keys, 30 `CHECK` constraints covering coordinate ranges, enumerated statuses
and roles, score bounds and `YEAR(crash_date) = data_year`, and six Stage 2 triggers for the
rules a foreign key cannot express (a reviewer must be an admin; a chosen route option must have
been one that was offered; a person's vehicle must exist in the same crash).

All of it is hand-written SQL. There is no ORM in the project —
[`backend/app/db.py`](../backend/app/db.py) is a connection manager and nothing else.

Full code and reasoning: [`doc/advanced_database_programs.md`](advanced_database_programs.md).

## 7. Technical challenges, one per member

> **TEAM: each member must confirm, correct or replace their own entry below in their own
> words.** These are drafted from the work as it stands in the repository. The technical content
> is accurate; who hit which problem is for each of you to set.

### Praveen Ramesh Jayasree — restoring a Cloud SQL database onto a local MySQL

Losing the GCP project meant rebuilding the database from a Cloud SQL export, and the export is
not a complete description of the database. Three things bit us, in this order:

1. **Triggers are not exported.** All six Stage 2 triggers were simply absent after the restore,
   silently — the tables and data were perfect, and nothing complained until a constraint that
   should have been rejected went through. Re-running `database/triggers.sql` fixed it.
2. **The exported view carries a definer that does not exist locally.** `CellRiskCurrent` came
   back as `DEFINER=root@%`, and every query against it failed with
   `ERROR 1449: The user specified as a definer ('root'@'%') does not exist`. Re-running
   `database/views.sql` fixed it.
3. **macOS is case-insensitive and MySQL knows it.** With `lower_case_table_names=2`, MySQL
   stores view names in lowercase. Our smoke test compared `information_schema.views` against a
   Python set of exact names and reported the view missing while the view demonstrably worked.

**Advice for a future team:** treat a managed-database export as data plus tables and nothing
else. Keep every trigger, view, procedure and index in version-controlled `.sql` files that can
be re-run against a restored database, and write a check that asserts they are all present —
ours now fails rather than warns. Do not find out from a missing constraint.

### Adithyaa Veerabathiran Seran — MySQL full-text search does not do what you assume

Keyword search looked like an afternoon's work and was not, for three reasons that are
properties of MySQL rather than of our data:

1. **Natural-language mode discards common words.** It drops any term appearing in more than 50%
   of rows. Our reports use a small vocabulary repeated across many rows, so the most useful
   search terms were exactly the ones it threw away. Boolean mode has no such threshold.
2. **Boolean mode gives `+ - > < ( ) ~ * "` meaning, and there is no escape for them.** A user
   typing `C++` produces a syntax error, not zero results. The fix is not escaping; it is
   refusing to pass user text through at all — extract the words and rebuild the expression.
3. **InnoDB does not index words shorter than `innodb_ft_min_token_size` (3), and drops a
   stopword list.** A search for a two-letter word finds nothing, with no error to explain it.

**Advice for a future team:** budget a day for full-text search, not an hour. Use boolean mode,
build the expression from extracted words rather than escaping the user's, and run a `LIKE`
alongside the `MATCH` so short and stopworded words still work — then say in the response which
words actually reached the index, so the fallback is visible instead of mysterious.

### Sree Vinay Ravuru — two MySQL behaviours that fail silently

Two problems in the Stage 4 database programs produced no error at all, which made them far
harder than anything that crashed.

1. **`SELECT ... INTO` that matches no rows fires the `NOT FOUND` handler.** Our procedure
   declares `CONTINUE HANDLER FOR NOT FOUND` for the cursor. A calibration lookup written as a
   plain `SELECT ... INTO` therefore set the loop's done-flag on a database with no trained
   model, and the sweep returned `checked = 0` having examined nothing. No error, no warning.
   Writing it as scalar subqueries — `SELECT (SELECT ...), (SELECT ...) INTO a, b` — guarantees
   one row, possibly of NULLs, so the handler never fires.
2. **`FOR UPDATE` is illegal on a grouped query.** The obvious way to lock a vote tally is
   `SELECT ... GROUP BY ... FOR UPDATE`, and MySQL rejects it. Raising the whole transaction to
   `SERIALIZABLE` gets the same locking — InnoDB converts plain `SELECT`s to locking reads —
   without restructuring the query. Set it with `SET TRANSACTION ISOLATION LEVEL`, with neither
   `SESSION` nor `GLOBAL`, so it applies to that transaction only.

**Advice for a future team:** inside a stored procedure, assume any statement that can return no
rows will trip your `NOT FOUND` handler, and write it so it cannot. And when you reach for
`FOR UPDATE`, check it is legal on the shape of query you have before designing around it.

### Saravanan Rajendran — evaluating a model on spatial data

The risk model was easy to train and easy to fool ourselves about.

1. **A random train/test split leaks.** Each cell's features include its neighbours' crash
   history, so splitting cells at random puts a cell in training and its own neighbour in test,
   and the neighbour features carry the answer straight across. Scores looked excellent and
   meant nothing. We split by whole 1-degree blocks (185 held out of 929) so a neighbourhood
   falls entirely on one side.
2. **Accuracy was the wrong metric.** Nearly every (cell, condition) pair has zero crashes in a
   given year, so predicting zero everywhere scores well on MAE and is useless. We report
   Poisson deviance, Spearman correlation and top-10% capture — of 2024's fatal crashes, what
   share fell in the 10% of pairs we ranked most dangerous. That last one is the product metric:
   it is what the route recommender depends on.
3. **A better model must not change the scale.** Swapping the scorer must reorder the map, not
   move the goalposts, or every subscription threshold a user has set silently changes meaning.
   We fitted the score curve so the model's distribution matches the old view's, which reduces
   to a single least-squares fit after the right change of variables.

**Advice for a future team:** if your features describe a thing's neighbours, split your data
geographically, not randomly — and decide what metric represents the product before you look at
any numbers. Also report what did not work: our weather-exposure features turned out to add
nothing measurable, and we left that result in the documentation rather than quietly removing
the features.

## 8. Other differences from the original proposal

- **Hosting.** Proposed on GCP, delivered on a local MySQL 8.4 server, for the reason in
  section 1. The application is otherwise unchanged by this; the connection details are
  configuration.
- **Scale of data.** Three years of FARS instead of one, 12.3 million weather readings instead
  of a single year's.
- **The UI follows the Stage 1 mockup** (`images/ui-mockup.png`) more closely than we expected
  to manage, across five pages: Analyze, Search, Saved, Reports and Profile.
- **Testing was not in the proposal and became a large part of the work:** 124 backend tests
  against a real MySQL database (not a mock, so constraints, triggers and the view are
  exercised), 50 frontend tests, and a 57-check smoke test that verifies a deployment end to
  end, including that every trigger, procedure and index is present.

## 9. Future work, other than the interface

**Score road segments, not grid squares.** The single change that would most improve the product.
It raises the resolution from 11 km to a road, and it makes "this ramp is dangerous in snow"
expressible. It requires re-keying `CellRiskScore`, `CellRiskML`, `ReportCell` and
`Subscription`, and map-matching every crash to a segment.

**Find exposure data.** State DOT annual-average-daily-traffic counts would let us model crashes
per vehicle-mile instead of crashes per cell, which is the difference between "dangerous" and
"busy". This is the largest single source of bias in the current model.

**Use CRSS per location, not just nationally.** All-severity data would let us score roads that
injure people without killing them. CRSS is a sample and its geography is coarse, so this means
a model that mixes a census (FARS) with a survey (CRSS) — statistically interesting and not
trivial.

**Hourly weather.** GHCN-Hourly or ASOS would replace "it rained that day" with "it was raining
at the time", which is the join the whole project is premised on and currently approximates.

**Retrain on a schedule and track drift.** Training is a manual script today. It should run when
a year of FARS is loaded, write a new `model_version`, and the application should be able to
compare a new model against the live one before promoting it. `RiskModelCalibration` already
stores a version and a timestamp, so the table is ready for this.

**Make the alert procedure incremental.** It sweeps every active subscription on every run. It
should process only subscriptions whose cell's score has changed since the last sweep, which
`CellRiskML.computed_at` makes possible.

## 10. Division of labour and teamwork

> **TEAM: confirm this section — only you can say how the work actually divided.** The table
> records the Stage 1 plan against what is in the repository.

| Member | Stage 1 responsibility | Delivered |
|---|---|---|
| Praveen Ramesh Jayasree | Database and data ingestion | Schema, FARS + GHCN + CRSS loader, the crash-to-station join, the Cloud SQL → local migration |
| Adithyaa Veerabathiran Seran | Search & Lookup, end to end | Crash search backend and UI, statistics breakdowns, keyword search |
| Sree Vinay Ravuru | CRUD & Records, end to end | Saved locations, crash reports, voting, accounts, subscriptions and alerts; the Stage 4 stored procedure, transaction and trigger |
| Saravanan Rajendran | Creative component | Safest-route recommender, route scoring and the fastest/safest/balanced comparison; the ML risk model |

The split by feature rather than by layer worked. Each member owned a vertical slice from SQL to
screen, which meant nobody waited on anybody else's API, and the person who designed a query was
the person who saw it be slow.

Where it cost us was at the seams. The risk score is used by the route recommender, the map, the
subscription alerts and the search page, and it was owned by one person — when it changed from a
view to a model, four features had to change with it. We handled that by keeping the scorer
behind a single interface with both implementations selectable, which is why swapping them was a
configuration change rather than a rewrite, but we only did that because we had already been
bitten once.

**What we would do differently:** agree the shared contracts — the risk score, the cell id rule,
the API response shapes — in writing before splitting up, rather than discovering them at the
seams.
