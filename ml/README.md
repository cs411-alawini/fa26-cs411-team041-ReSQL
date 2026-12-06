# ML risk model

The model behind the app's risk score. [`risk_model.ipynb`](risk_model.ipynb) builds the dataset from the
project database, trains and tests the model, and exports it to `backend/app/risk/model/`, where the backend
loads it (`RISK_MODEL=auto` or `ml`).

| File | What it is |
|---|---|
| `risk_model.ipynb` | The notebook, saved with its outputs (tables, plots, metrics) |
| `risk_model.py` | The same notebook as plain Python ([jupytext](https://jupytext.readthedocs.io) percent format), easier to diff and review |
| `requirements.txt` | Packages the notebook needs |
| `dataset/` | The dataset the notebook builds (gzipped CSV, described below) |

## Run it

From the repository root, on Windows PowerShell (Python 3.10 or newer):

```powershell
cd backend
.venv\Scripts\activate
pip install -r ..\ml\requirements.txt
cd ..\ml
jupyter notebook risk_model.ipynb     # then Kernel > Restart & Run All
```

The notebook reads the database settings from `backend/.env` (or `DB_*` environment variables). Point them at
a **local** copy of the data, loaded with `python scripts\load_export.py <Cloud SQL export>.sql.gz` (see SETUP.md,
section 4). The notebook only reads from the database.

A full run takes about 15 minutes on a laptop: about 1 minute to build the dataset, and the rest training and
testing. It overwrites `ml/dataset/` and `backend/app/risk/model/`. Restart the backend afterwards to load the new
model. To skip MySQL and train from the saved tables, set `BUILD_DATASET = False` in the first code cell. To also
save the flat ~2-million-row training table (`dataset/training_rows.csv.gz`), set the environment variable
`EXPORT_TRAINING_TABLE=1` before starting Jupyter.

## Model card

**What it predicts.** For each 0.1° grid cell (about 11 km), the expected number of **fatal crashes per day**,
separately for daylight and dark hours, on **dry, wet (1 mm of rain or more) and snow/ice days**. A day's weather
class comes from the cell's nearest NOAA weather station. Counting how many dry, wet and snowy days each cell had
gives the exposure, so a rare condition is not mistaken for a safe one.

**Data.** FARS fatal crashes 2022–2024 (112,975 crashes, with their vehicles and people), NOAA GHCN-Daily
readings (21,320 stations, 12.3 million station-days), and CRSS national estimates (`ConditionProfile`).
62,632 cells: every cell with a fatal crash plus the cells around them.

**Inputs (35 features).**
- **The condition:** light period and weather class.
- **One year of the cell's crash history:** crashes and deaths, by light period and by weather class, plus that year's weather-day counts.
- **The cell's crash mix:** rural share, freeway and local-road shares, speeding, motorcycles, large trucks, pedestrians and cyclists.
- **Crashes in the 8 surrounding cells** and the 16 beyond those.
- **The cell's location, station distance and climate:** the share of days that are wet or snowy.

The code that builds a feature row is
[`backend/app/risk/ml_features.py`](../backend/app/risk/ml_features.py), shared by the notebook and the backend.

**Method.** LightGBM gradient-boosted trees with a Poisson objective and `log(days)` as the offset (127 leaves,
learning rate 0.05, 600 trees). Each training row pairs one year of history with a *different* year's outcome, so
a target year never appears in its own features. A score averages the predictions from the three years of history.

**Honest test.** Trained on 2022–2023 only and scored on 2024 (35,323 fatal crashes in the test rows):

| Model | Deviance explained (D²) | Cell ranking (Spearman) | 2024 crashes in its top 1% of cells | in its top 5% |
|---|---|---|---|---|
| National rate per condition | 0.000 | 0.116 | 2.1% | 11.1% |
| Empirical Bayes (cell history shrunk to the national rate) | 0.377 | 0.433 | 25.5% | 49.3% |
| Poisson GLM, same features | 0.477 | 0.503 | 25.2% | 50.1% |
| **LightGBM (chosen)** | **0.503** | **0.508** | **25.6%** | **50.4%** |
| Stage 2 placeholder ranking | – | 0.473 | 25.5% | 48.9% |
| 2023 crash counts | – | 0.442 | 25.1% | 47.4% |

Fatal crashes are rare: last year's counts predict next year's only to a Spearman of 0.44, which bounds how well
any model can rank cells. The model's predictions are calibrated decile by decile (plot in section 7). The notebook
also compared deeper and shallower trees; all gave D² ≈ 0.50.

**What it learned about conditions.** Within the same cell, about 5% fewer fatal crashes per day on wet days and
about 24% fewer on snow/ice days than on dry days. The raw data says 7% and 28%. This matches Eisenberg & Warner
(2005, *American Journal of Public Health*), who found fewer fatal crashes on snow days but more injury and
property-damage crashes, likely because people drive less and slower. Most cells also have fewer fatal crashes
in dark hours than in daylight hours.

**The 0–100 score.**
- **Fog / low visibility:** not in the station data, so it is scored as a dry day multiplied by how much more often a fog crash is fatal than a dry-weather crash nationally (FARS ÷ CRSS: ×2.37 in daylight, ×1.70 in the dark). This is an approximation.
- **Scale:** the rate maps to 0–100 on a log scale. The 5th percentile of all (cell, condition) rates scores 0, and the 99.9th percentile scores 100.
- **Community reports:** the backend then adds recent reports exactly as the Stage 2 view does: each report from the last 30 days that isn't removed or voted down pushes the score toward 100.

**Limits.**
- **Per day, not per trip:** the rate is per day, not per vehicle-mile, because the data has no traffic volumes. Fewer people drive in snow and at night, so a cell's daily rate of fatal crashes drops even though each trip may be riskier. Adding traffic counts (for example FHWA HPMS/AADT) would allow a per-trip rate.
- **Station weather:** a day's weather class comes from a station up to 50 km away and covers the whole day, not the moment of the crash. Police reports of rain match a station wet day 64% of the time.
- **Coverage:** cells with no fatal crash within about 10 km in 2022–2024 are not scored; the app shows 0 there, apart from community reports.
- **Freshness:** the bundle is a snapshot of the data at training time. Rerun the notebook after reloading the data.

## Dataset

Written by section 4 of the notebook to `dataset/`. Cell ids are `FLOOR(lat*10)_FLOOR(lon*10)`, the same grid as
the database (`iy`, `ix` are the two parts).

**`cells.csv.gz`**: one row per grid cell (62,632)

| Column | Meaning |
|---|---|
| `cell_id`, `iy`, `ix` | The grid cell |
| `lat`, `lon` | Cell centre |
| `station_km` | Average distance to the cell's weather station (km; empty if none within 50 km) |
| `wet_share`, `snow_share` | Share of the station's days that were wet / snow-ice, 2022–2024 |

**`cell_year.csv.gz`**: one row per cell per year (187,896). The model's history features.

| Column | Meaning |
|---|---|
| `h_n`, `h_fat` | Fatal crashes and deaths in the cell that year |
| `h_p0`, `h_p1` | Crashes in daylight / dark |
| `h_b0`, `h_b1`, `h_b2` | Crashes on dry / wet / snow-ice station days |
| `days0`, `days1`, `days2` | Dry / wet / snow-ice days at the cell's station that year (empty if no station) |
| `h_rural`, `h_freeway`, `h_local` | Share of the cell's crashes in rural areas, on interstates or freeways, on local roads |
| `h_speeding`, `h_moto`, `h_truck`, `h_ped` | Share involving speeding, a motorcycle, a large truck, a pedestrian or cyclist |
| `r1_h_n`, `r1_h_p0`, `r1_h_p1`, `r1_h_b1`, `r1_h_b2` | The same counts summed over the 8 surrounding cells |
| `r2_h_n` | Crashes in the 16 cells beyond those |

**`targets.csv.gz`**: one row per cell, year, light period and weather class with any days (974,678)

| Column | Meaning |
|---|---|
| `period` | 0 = daylight, 1 = dark |
| `wbin` | 0 = dry, 1 = wet, 2 = snow/ice station day |
| `days` | Days of that weather class at the cell's station that year (the exposure) |
| `crashes` | Fatal crashes in that cell, period and weather class (the target) |

**`police_conditions.csv.gz`**: crashes per cell, year and police-reported weather × light (for the Stage 2
comparison and the fog factor). **`condition_profiles.csv.gz`**: the 8 CRSS national profiles.

**`training_rows.csv.gz`** (optional, about 2 million rows): the exact table the final model is trained on.
- **Columns:** `cell_id`, `target_year`, `history_year`, the 35 features, `days` and `crashes`.
- **To train from it:** use LightGBM's Poisson objective with `crashes` as the label and `init_score = log(days)`.
