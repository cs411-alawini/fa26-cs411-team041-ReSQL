# The risk model

**Project:** Traffic Safety Risk Analyzer
**Team:** ReSQL (Team 041)

This document describes the machine-learning model that produces the risk score, how it is
evaluated, and what it does not do. It replaces the placeholder score that the app shipped with
through Stage 4.

---

## 1. Why a model was needed

Through Stage 4 the score came from the `CellRiskCurrent` view (Stage 2 design, section 4.3).
That view scores a grid cell straight from the crashes recorded in that cell:

```
score = 100 * (1 - EXP(-(crashes_per_year * national_severity_weight + 0.5 * recent_reports) / 2))
```

The problem is the size of the counts. The grid is 0.1 degrees, about 11 km a side, and fatal
crashes are rare:

| crashes in a cell, 2022-2024 | number of cells |
|---|---|
| 1 | 12,307 |
| 2 | 5,527 |
| 3 | 3,017 |
| 4 | 1,800 |
| 5 or more | 5,370 |

Split further by the eight weather x light condition profiles, 22,084 of the (cell, condition)
pairs with any history at all have exactly **one** crash in two years. One crash is not a rate.
The view is therefore reading noise over most of the map: a cell with one crash and a cell with
none sit far apart on the scale, although nothing meaningful separates them.

A model can do better because it sees evidence the cell's own count cannot:

- the crashes in the **eight neighbouring cells** — a quiet cell on a busy corridor is not safe
- **what kind of roads** the cell carries (the interstate / arterial / collector / local mix)
- whether it is **urban or rural**
- how often the nearest weather station actually records **rain or snow**

## 2. What the model predicts

For every one of the 28,021 grid cells and each of the 8 condition profiles — 224,168 pairs —
the model predicts **the number of fatal crashes to expect in that cell in a year under that
condition**.

- **Features:** built from **2022 and 2023 only**.
- **Target:** the crashes that actually happened there in **2024**.

The model is therefore scored on a year it never saw. Nothing in the feature set is derived
from 2024.

### Features

| Group | Features |
|---|---|
| The cell's own history | `hist_crashes`, `hist_fatalities`, `hist_sites`, `hist_cond_crashes`, `hist_cond_fatalities` |
| What is around it | `nbr_crashes`, `nbr_cond_crashes`, `nbr_cells_with_crashes` (the 8 adjacent cells) |
| What kind of place it is | `urban_share`, `mean_persons`, `mean_vehicles`, `late_night_share`, the seven `fs_*` road-class shares, `latitude`, `longitude` |
| The condition being scored | `condition_id` (categorical), `is_wet`, `is_snow`, `is_low_vis`, `is_dark`, `national_est_crashes`, `national_serious_fatal_pct` (CRSS) |
| Weather exposure | `wet_day_frac`, `snow_day_frac`, `mean_precip_mm`, `mean_tmax_c`, `mean_tmin_c`, `mean_wind_ms`, from the nearest NOAA station's 2022-2023 readings |

Counts are divided by the two years of history so they are rates, on the same scale as the
one-year target. Missing values are left as `NaN`; the model handles them natively, and "we do
not know this cell's road mix" is itself informative.

### Model

`HistGradientBoostingRegressor` with **Poisson loss** — the target is a count, so squared error
would be the wrong objective. 400 maximum iterations, learning rate 0.06, 31 leaves, minimum 40
samples per leaf, L2 regularisation 1.0, early stopping on a 15% validation split. It settles
at about 140 boosting rounds and trains in roughly one second.

## 3. How it is evaluated

**The split is by 1-degree block, not by cell.** This matters. Neighbouring cells share the
`nbr_*` features, so a random cell-level split would put a cell in training and its own
neighbour in test, and the neighbour features would leak straight across. Holding out whole
1-degree blocks (185 of 929) keeps each neighbourhood on one side of the line.

Measured on the held-out blocks, predicting 2024 (46,256 rows, 7,703 crashes):

| model | Poisson deviance | MAE | Spearman | top-10% capture |
|---|---|---|---|---|
| **ML model** | **0.2896** | **0.1522** | **0.427** | **75.4%** |
| baseline: this cell+condition's own history | 2.0460 | 0.1695 | 0.381 | 65.7% |
| baseline: the cell's history, any condition | 3.4765 | 1.4044 | 0.116 | 51.8% |

- **Poisson deviance** is the training objective: the model is about 7x better than scoring a
  cell by its own past count.
- **Top-10% capture** is the one that matters for the product: of all the fatal crashes that
  happened in 2024, **75.4% fell inside the 10% of (cell, condition) pairs the model ranked
  most dangerous**, against 65.7% for the cell's own history. Ranking the map is what the
  safest-route recommender actually does.

### What the model leans on

Permutation importance on the held-out blocks:

```
condition_id              +0.4846
nbr_cond_crashes          +0.1343
hist_cond_crashes         +0.0853
urban_share               +0.0203
hist_crashes              +0.0192
hist_sites                +0.0125
nbr_cells_with_crashes    +0.0038
nbr_crashes               +0.0036
latitude                  +0.0031
national_est_crashes      +0.0029
```

The condition profile dominates, which is expected: dry-day crashes outnumber
low-visibility-dark crashes by roughly 300 to 1, so knowing the condition sets the base rate.
The interesting result is second place — **the neighbouring cells' crashes under the same
condition matter more than the cell's own history**. That is precisely the information the
Stage 2 view throws away, and it is where the improvement comes from.

### An honest negative result

The weather-exposure features did not help. Re-running with `--no-weather`:

| | deviance | MAE | Spearman | top-10% |
|---|---|---|---|---|
| with weather features | 0.2896 | 0.1522 | 0.427 | 75.4% |
| without them | 0.2893 | 0.1519 | 0.427 | 75.4% |

The difference is noise, and none of the six features reaches the top ten by importance. The
likely reason is that the condition profile already carries the weather signal: once the model
is told it is scoring the "snow and ice, dark" profile, knowing that the nearest station sees
snow on 8% of days adds little. We kept the features in the pipeline and report the result
rather than quietly dropping them.

## 4. From a predicted rate to a 0-100 score

The model outputs a rate; the UI needs a 0-100 score with meaningful Low / Moderate / High /
Very High bands. We deliberately did **not** invent a new scale — the ML model should reorder
the cells, not move the goalposts. The curve

```
score = 100 * (1 - exp(-((rate + 0.5 * recent_reports) / K) ** alpha))
```

has `K` and `alpha` fitted so the model's score distribution matches the Stage 2 view's. Taking
`v = ln(-ln(1 - score/100))` and `u = ln(rate)` turns the curve into a straight line
`v = alpha*u - alpha*ln K`, so matching quantiles is a single least-squares fit. The fitted
values are `K = 1.4668`, `alpha = 1.0340`, stored in `RiskModelCalibration`.

The two distributions after fitting:

| percentile | Stage 2 view | ML model |
|---|---|---|
| 50th | 0.0 | 0.7 |
| 75th | 0.0 | 4.6 |
| 90th | 22.6 | 21.9 |
| 95th | 35.9 | 33.9 |
| 99th | 77.2 | 73.2 |
| 99.9th | 99.9 | 99.9 |

| band | Stage 2 view | ML model |
|---|---|---|
| low | 207,460 | 205,132 |
| moderate | 10,323 | 13,416 |
| high | 4,031 | 3,445 |
| very high | 2,354 | 2,175 |

Same scale, same bands, better ordering.

`recent_reports` is added **live at query time**, in the same crash-equivalent units the Stage 2
view used. A cell can therefore get riskier between training runs when users report a hazard,
and the subscription alerts keep working.

## 5. How it is served

Training is offline; serving is a lookup.

```
scripts/train_risk_model.py  --->  CellRiskML (224,168 rows)       --->  app/risk/ml.py
                                   RiskModelCalibration (1 row)
```

Two tables were added to the schema:

```sql
CellRiskML(cell_id, condition_id, predicted_rate, model_version, computed_at)
RiskModelCalibration(model_version, scale_k, shape_alpha, trained_at)
```

`CellRiskML` is keyed on `(cell_id, condition_id)`, so scoring a route that crosses a hundred
cells is one indexed query. The API never loads scikit-learn — `backend/requirements.txt` is
unchanged, and the training dependencies live in `backend/requirements-ml.txt`.

Everything goes through the `RiskModel` interface from the Stage 2 design, so switching models
is one setting:

```
RISK_MODEL=ml           # the trained model (default)
RISK_MODEL=stage2_view  # the placeholder, for comparison
```

To retrain:

```
cd backend
pip install -r requirements-ml.txt
python scripts/train_risk_model.py
```

## 6. Limitations

- **FARS is fatal crashes only.** The model predicts where *fatal* crashes are expected, not all
  crashes. CRSS enters only as a national per-condition severity weight, not per cell.
- **Three years of data, one year of test.** The evaluation rests on a single held-out year.
- **Exposure is not traffic volume.** We have no vehicle-miles-travelled data, so the model uses
  crash history, road class and urbanisation as proxies. A road that is dangerous per mile
  driven but lightly used will be scored low.
- **Scores are comparable within a condition, not across conditions.** This follows from the
  point above and is worth stating on its own, because it is the first thing someone tries.
  The score is the expected number of fatal crashes, and far more driving happens in dry
  daylight than in snow at night: 49,666 crashes against 553 in our three years. So the same
  place scores *lower* under snow, even though each mile driven in snow is more dangerous. The
  model ranks places against each other under one condition — which is what top-10% capture
  measures, and what the route recommender uses. It does not rank conditions.
- **The grid is coarse.** A 0.1 degree cell is about 11 km across and mixes an interstate with
  the streets beside it. A route is scored by the cells it crosses, not by its actual roads.
- **Daily weather, not weather at the moment of the crash.** GHCN-Daily says it rained that day,
  not that it was raining at 02:14. The police-reported condition in FARS is what drives the
  condition profile; the station readings are context.
- **The cell universe comes from the data.** `GridCell` holds only cells that contain a crash
  somewhere in 2022-2024, so the model never scores a stretch of road where nobody has died.
  Cells that first appear in 2024 have an all-zero history and are predicted near zero, which
  makes the evaluation conservative rather than flattering.
