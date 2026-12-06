# Project Video Script — Traffic Safety Risk Analyzer

**Target length:** ~15 minutes. **Audience:** potential users and investors, *not* the teaching
staff. The stage says it explicitly: **no code, no infrastructure, no schema diagrams.** Nobody
pitching this product would show a `CREATE TABLE`.

The feature→SQL mapping is at the end. It is for the **TA demo**, where you are asked to discuss
implementation — not for the video, where naming a stored procedure costs you.

---

## ⚠️ Read this before you record

**Do not demonstrate the risk score by switching the weather to Snow.** The score will go
*down*, and on camera that looks like a bug.

It is not a bug. The score is the expected number of fatal crashes in a place under conditions
like these, and almost nobody drives in snow: our data has 49,666 fatal crashes in dry daylight
and 553 in snow at night. Fewer people driving means fewer crashes expected, even though each
mile is more dangerous. The model has no traffic-volume data, so it cannot divide by exposure.

**So:** the score ranks *places against each other within one condition*. That is what the model
was validated on and what the route recommender uses. It is not a way to compare conditions.

Demo it the right way — **hold the condition fixed and compare two routes.** That is the product
anyway.

If a TA asks "why is snow safer?": *"That's exposure — the score is expected crashes, not
crashes per mile, and we have no traffic volume data. It's the first limitation in our model
write-up."* Knowing this makes you look good. Being surprised by it on camera does not.

---

## Pre-flight checklist

- [ ] MySQL, Flask API and Vite all running. Click through every page once so nothing is cold.
- [ ] Browser maximised, zoom 100%, **bookmarks bar and extensions hidden**.
- [ ] Terminal, editor, Slack, email all closed. Nothing but the browser on screen.
- [ ] Two accounts **already signed in on two browser profiles**, so you never type a password
      on camera: a normal user with 2–3 saved locations and a subscription, and an admin.
- [ ] A spam batch seeded for moderation: one author, three reports in the same area, two of
      them already downvoted to −2 by other accounts.
- [ ] Demo route run once already. **Chicago downtown → O'Hare, Snow, Night** gives fastest
      13.65 against safest 6.63 — risk roughly halves for two extra minutes. Do not discover on
      camera that your route is boring.
- [ ] Notifications muted.

---

## Features that must be covered

Tick every row. The timings add to about 14 minutes, leaving slack.

| # | Feature | Where | Time |
|---|---|---|---|
| 1 | The problem, stated with numbers | title card or map | 1:30 |
| 2 | The data: crashes joined to weather, three years, nationwide | Search page, one crash detail open | 1:30 |
| 3 | **Safest-route recommender** (the creative component) | Route Analyzer | 2:30 |
| 4 | Conditions: time of day, weather, season | Route Analyzer | — folded into 3 |
| 5 | Risk factors breakdown: weather, time, road type, speeding | Route Analyzer → Risk Summary | 1:00 |
| 6 | Risk over time charts: by month, by hour | Route Analyzer | 0:45 |
| 7 | **Keyword search** across reports, places and conditions | Search page | 1:15 |
| 8 | Search result → filter handoff (click a place, it filters) | Search page | 0:30 |
| 9 | Crash browsing with filters + statistics breakdowns | Search page | 1:00 |
| 10 | **Create** a community report (C of CRUD) | Reports | 0:45 |
| 11 | **Update / delete** your own report (U and D) | Reports | 0:20 |
| 12 | Voting: confirm / flag, and what it does to risk | Reports, second profile | 0:45 |
| 13 | **Admin moderation + batch sweep** | Reports, admin profile | 0:45 |
| 14 | **Moderation history** (who changed what, when) | Reports → History | 0:20 |
| 15 | Saved locations | Saved → Saved locations | 0:20 |
| 16 | **Subscriptions and alerts** | Saved → Alerts & subscriptions | 0:45 |
| 17 | Route history (past searches saved) | Saved → Route history | 0:15 |
| 18 | Limitations, honestly | talking | 1:00 |
| 19 | Close | talking | 0:30 |

Rows in **bold** are the ones a missing row costs you marks for: the creative component,
keyword search, full CRUD on a non-user table, and each advanced database program.

---

## The script

### 1 · The problem — 0:00

App not open yet. Talk over a map or a title card.

> Around 40,000 people die on US roads every year. Most of those crashes are not random. An
> on-ramp gets dangerous when it snows. A rural highway gets dangerous after dark. An
> intersection gets dangerous in heavy rain.
>
> And all of it is already written down. The federal government publishes every fatal crash —
> where, when, what the weather was, what kind of road. NOAA publishes what the weather was
> doing that day at twenty thousand stations.
>
> They are two separate datasets, and nobody joins them. So your maps app routes you by travel
> time, and never tells you that the two minutes you saved go through the worst stretch of road
> in the county on a night like tonight.
>
> That is what we built.

### 2 · What it knows — 1:30

Open the **Search** page with a state loaded, so crash dots are on the map behind you.

> Every fatal crash in the United States for 2022, 2023 and 2024 — a hundred and thirteen
> thousand of them — joined to the nearest weather station's reading for that exact day. Twelve
> million weather readings, twenty-one thousand stations. Ninety-nine point nine percent of
> crashes have the weather attached.

Click one crash dot; the detail panel opens.

> Every one of these is real. The date, the weather the police recorded, what the nearest
> station measured that day, the road type, how many vehicles.

Say "crash records" and "weather readings". Not "FARS", "GHCN", "join".

### 3 · Safest route — 3:00 *(creative component — the longest section)*

Go to **Route Analyzer**. Enter start and destination. Set Time of Day → Night, Weather → Snow.

> It is snowing and I am driving from downtown Chicago to O'Hare tonight.

Click Analyze route. Let the map draw. **Pause two seconds in silence** so the viewer sees two
different lines.

> Two ways to get there. Your maps app gives you the top one — thirty-six kilometres,
> fifty-eight minutes, the fastest.
>
> The second is eight kilometres longer and gets you there two minutes later. It has about half
> the risk.
>
> Two minutes. That is the whole pitch.

### 5 · Why — 5:30

Walk the Risk Factors panel.

> This is not a vague safety rating; we can tell you why. Crashes along this route in these
> conditions. Crashes at this time of day. The road type. How many involved speeding.

### 6 · When — 6:30

Show Risk over time, both tabs.

> And when this route goes bad. Not in the abstract — this route, by month and by hour.

Then, keeping the weather fixed, change Time of Day to Afternoon and re-analyze.

> Change the time and the picture changes. What we are confident about is the ranking: tested on
> a year the model had never seen, three quarters of that year's fatal crashes fell inside the
> ten percent of places we ranked most dangerous.

Do not say "gradient boosting", "Poisson", "Spearman".

### 7 · Keyword search — 7:30

Go to **Search crashes**. Type `rain` in the Keyword box, press Go.

> One box, searching everything we hold text for.
>
> Counties — Lorain, Grainger, Audrain. The weather conditions themselves — plain rain, and
> freezing rain, which are very different things. And what people in the app have written about
> rain, with how many reports said the same thing.

### 8 · Search is a way in — 8:45

Click **Lorain, Ohio**, then Search.

> A result is not a dead end. Click a place and it becomes a filter. Sixty-five fatal crashes,
> sixty-eight people killed.

### 9 · Browsing and patterns — 9:15

Narrow by weather, time of day, road type, season. Show the breakdown charts.

> From here, anything. Crashes on minor arterials, in the dark, in winter.
>
> This is the part a city planner or an insurer cares about — not one route, the pattern. Which
> months, which hours, which roads in their county.

### 10–12 · Community reports — 10:15

**Reports**, as a normal user. Click the map, type a reason, submit.

> The crash data is official and a year behind. Tonight's black ice is not in it. So users
> report what they see, and a report raises the risk of that area for thirty days.

Edit the reason, then mark one resolved.

> You can correct or close your own reports.

Switch to the other profile; confirm or flag someone else's report.

> Which raises the obvious question: what stops someone making things up? Other users vote. A
> report flagged more than it is confirmed stops counting toward risk.

### 13–14 · Moderation — 11:45

Switch to the admin profile. Set a spam report to Removed.

> And we have admins. Watch this.

Point at the banner.

> One removal took three reports. The same person's other reports in that area that the
> community had already voted down. Spam arrives in batches, so moderation works in batches.

Click **History**.

> And every change is on the record. Who, from what, to what, when.

### 15–17 · Saved places and alerts — 12:45

**Saved → Saved locations**, then **Alerts & subscriptions**.

> Save the places you actually go — home, work, your kid's school. Subscribe, set a threshold,
> and when risk at one of them moves by more than that, you hear about it.

Click **Check my subscriptions now**; an alert appears. Then show **Route history**.

> And every route you have analyzed is kept, so you are not retyping the same drive.

### 18 · Limitations — 13:30

Be honest. It plays better than overselling, and it is what the report says.

> Two things we would build next.
>
> We score an area about eleven kilometres across. Enough to say "this part of your drive is the
> dangerous part". Not enough to say "this ramp". Scoring roads instead of squares is the single
> biggest improvement available to us.
>
> And we score fatal crashes, because that is what is published with exact coordinates. A road
> that injures someone every week and has never killed anyone looks safe to us.

### 19 · Close — 14:30

> Every piece of this was already public. It just lived in different places and nobody put it
> together.
>
> We put it together, and now it can tell you which two minutes are worth it.

---

## Which features use the advanced SQL

**For the TA demo, not the video.** When you are asked to point at each advanced program, click
the UI control in the middle column and name what runs behind it.

| Advanced program | Click this in the app | SQL concepts it uses |
|---|---|---|
| **Stored procedure** `sp_run_subscription_alerts` | Saved → Alerts & subscriptions → **Check my subscriptions now** (your own) or **Run alert job now** (admin, everyone) | Cursor over a join of `Subscription` and `SavedLocation` with a correlated `ORDER BY … LIMIT 1` subquery for each subscription's last alert; a second query aggregating `COUNT(*)` over a join of `ReportCell` and `CrashReport` with a correlated subquery in its `WHERE`; `LOOP`/`LEAVE`/`IF` control structures; `OUT` parameters |
| **Transaction** (SERIALIZABLE) | Reports → as admin, set a report's status to **Removed** | Two advanced queries: a vote tally joining three relations with `GROUP BY` aggregation, and a sweep joining `CrashReport` to `ReportCell` with a correlated subquery in both the `SELECT` and the `WHERE`. Isolation set per transaction with `SET TRANSACTION ISOLATION LEVEL SERIALIZABLE`, because the sweep decides what to remove by counting rows and a concurrent vote is a phantom |
| **Trigger** `trg_crashreport_status_log` | Reports → **History** on any report whose status has changed | Event `AFTER UPDATE ON CrashReport`, condition `IF NEW.status <> OLD.status`, action `INSERT` into `ModerationLog`. Fires on every path: the moderation endpoint, the sweep inside it, an author resolving their own report, hand-written SQL |
| **Constraints** | any invalid input — try a bad latitude, or deleting a user with reports | 29 foreign keys, 30 `CHECK` constraints (coordinate ranges, enumerated status and role, score bounds, `YEAR(crash_date) = data_year`, `old_status <> new_status`), and six Stage 2 triggers for rules a foreign key cannot express: a reviewer must be an admin, a chosen route option must have been offered, a person's vehicle must exist in the same crash |
| **Keyword search** | Search → **Keyword** box → Go | Three statements. Reports: a CTE whose `SELECT` carries a `FULLTEXT MATCH … AGAINST … IN BOOLEAN MODE` relevance score, two window functions (`COUNT` and `ROW_NUMBER`) over one partition, then an outer aggregate over a join with `GROUP BY`. Places: aggregation over a three-table join `County`→`CrashSite`→`Crash`. Conditions: **`UNION ALL`** — the SET operator — over two grouped queries |
| **`CellRiskCurrent` view** (Stage 2 risk score, still selectable with `RISK_MODEL=stage2_view`) | Route Analyzer → analyze any route | Two `CROSS JOIN`s against scalar aggregates, `LEFT JOIN`s to `CellRiskScore` and to a `GROUP BY` subquery over recent reports, with a correlated subquery summing votes inside it |
| **Crash statistics** | Search → Search, then the breakdown charts | Four- and five-table joins (`Crash`, `CrashSite`, `WeatherCondition`, `LightCondition`, `RoadClass`, plus `DailyWeather` and `Vehicle`) with `GROUP BY` aggregation per breakdown |

The rubric asks advanced queries to use at least two of: joining multiple relations, SET
operators, `GROUP BY` aggregation, and subqueries that cannot easily be replaced by a join.
Every row above uses at least two; the keyword search uses all four across its three statements.

Full code and reasoning: [`advanced_database_programs.md`](advanced_database_programs.md) and
[`keyword_search.md`](keyword_search.md).

---

## Things that will cost you marks in the video

| Don't | Do |
|---|---|
| Show a terminal, an editor, SQL, or the ER diagram | Stay in the browser the whole time |
| Say "stored procedure", "trigger", "FULLTEXT index" | Say what it does for the user |
| Demo the weather dropdown to show risk changing | Hold conditions fixed, compare two routes |
| Read filter labels aloud ("here is the Weather dropdown") | Say why you are setting it |
| Apologise for the UI | Say nothing about the UI |
| Run over 17 minutes | Rehearse once with a timer |

## Recording notes

- Record at 1920×1080. Zoom the browser to 110% if text looks small in playback.
- One take per section — cut them together. Do not try to nail fifteen minutes live.
- Analyze the demo route once before recording that section; a cold routing call can take a few
  seconds and dead air is worse than a re-run.
- If something errors on camera, keep talking and move on. Do not debug on video.
