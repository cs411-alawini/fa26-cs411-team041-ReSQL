# ---
# jupyter:
#   jupytext:
#     text_representation:
#       extension: .py
#       format_name: percent
#   kernelspec:
#     display_name: Python 3
#     language: python
#     name: python3
# ---

# %% [markdown]
# # Traffic Safety Risk Analyzer: ML risk model
#
# This notebook builds the training dataset from the project database, trains and evaluates the risk model,
# and exports it for the backend (`RISK_MODEL=ml`).
#
# **What the model predicts.** For every 0.1° grid cell (about 11 km), the expected number of fatal crashes
# **per day**, separately for daylight and dark hours, on **dry, wet and snow/ice days**. Exposure comes from
# the weather stations: we count how many dry, wet and snowy days each cell had, so a rare condition is not
# mistaken for a safe one. The app turns that rate into the 0–100 risk score.
#
# **Data.** Everything comes from the project's MySQL database (the Cloud SQL export loaded locally with
# `backend/scripts/load_export.py`): FARS fatal crashes 2022–2024 with their vehicles and people, NOAA
# GHCN-Daily station readings, and the CRSS national estimates in `ConditionProfile`.
#
# **Method.** Poisson gradient-boosted trees (LightGBM) with the number of weather days as the exposure
# offset, compared against a national-rate baseline, an empirical-Bayes baseline, and a Poisson GLM. The
# model is tested honestly: it is trained on 2022–2023 and scored on 2024, a year it never saw.
#
# Run it top to bottom. It reads the database (never writes to it), saves the dataset to `ml/dataset/`,
# and writes the model bundle to `backend/app/risk/model/`.

# %% [markdown]
# ## 1. Setup

# %%
import datetime as dt
import gzip
import importlib.util
import json
import os
import platform
import time
from pathlib import Path

import lightgbm as lgb
import matplotlib.pyplot as plt
import numpy as np
import pandas as pd
import pymysql
import sklearn
from scipy.stats import spearmanr
from sklearn.linear_model import PoissonRegressor
from sklearn.neighbors import BallTree
from IPython.display import display

REPO = Path.cwd().resolve().parent if Path.cwd().name == "ml" else Path.cwd().resolve()
DATASET_DIR = REPO / "ml" / "dataset"
BUNDLE_DIR = REPO / "backend" / "app" / "risk" / "model"
DATASET_DIR.mkdir(parents=True, exist_ok=True)
BUNDLE_DIR.mkdir(parents=True, exist_ok=True)

BUILD_DATASET = True            # False: skip MySQL and read the saved tables in ml/dataset/
EXPORT_TRAINING_TABLE = os.environ.get("EXPORT_TRAINING_TABLE") == "1"  # also save the flat training table (~2M rows)
SEED = 0
THREADS = os.cpu_count() or 4
YEARS = [2022, 2023, 2024]
TEST_YEAR = 2024

# The feature code the backend uses, loaded straight from its file so training and serving match.
_spec = importlib.util.spec_from_file_location("ml_features", REPO / "backend" / "app" / "risk" / "ml_features.py")
mf = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mf)

plt.rcParams.update({"figure.dpi": 110, "axes.spines.top": False, "axes.spines.right": False})
pd.set_option("display.width", 140)
print(f"Python {platform.python_version()}, pandas {pd.__version__}, numpy {np.__version__}, "
      f"scikit-learn {sklearn.__version__}, LightGBM {lgb.__version__}")
print("repo:", REPO)

# %% [markdown]
# The database settings come from environment variables, or from `backend/.env` (the same file the app
# uses). Point them at the local copy of the data, for example `DB_USER=root`, `DB_NAME=resql`.

# %%
def db_settings() -> dict:
    env = {}
    env_file = REPO / "backend" / ".env"
    if env_file.exists():
        for line in env_file.read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"').strip("'")
    get = lambda k, d: os.environ.get(k, env.get(k, d))  # noqa: E731
    return dict(host=get("DB_HOST", "127.0.0.1"), port=int(get("DB_PORT", "3306")), user=get("DB_USER", "root"),
                password=get("DB_PASSWORD", ""), database=get("DB_NAME", "resql"))


def query(sql: str, args=None) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, args)
        return pd.DataFrame(list(cur.fetchall()), columns=[d[0] for d in cur.description])


if BUILD_DATASET:
    cfg = db_settings()
    conn = pymysql.connect(**cfg, charset="utf8mb4", connect_timeout=10)
    print(f"connected to {cfg['database']} on MySQL {query('SELECT VERSION() AS v').v[0]} at {cfg['host']}:{cfg['port']}")

# %% [markdown]
# ## 2. Load the data from MySQL
#
# Crashes with their grid cell, date, hour and police-reported conditions; a few flags from their vehicles and
# people; and the weather stations. The 12 million daily readings are summarised in SQL, so only small tables
# come back to Python.

# %%
# Weather class of a station-day: 2 = snow/ice (snowfall, or rain at or below freezing), 1 = wet (1 mm or more),
# 0 = dry, NULL = no precipitation reading.
WBIN_SQL = """CASE WHEN COALESCE(snowfall_mm, 0) >= 1 OR (COALESCE(precipitation_mm, 0) >= 1 AND temp_max_c <= 0) THEN 2
                   WHEN precipitation_mm >= 1 THEN 1
                   WHEN precipitation_mm IS NOT NULL THEN 0 END"""

if BUILD_DATASET:
    t0 = time.time()
    crashes = query("""
        SELECT c.data_year, c.st_case, c.crash_date, c.crash_hour, c.fatalities, c.rural_urban, c.func_sys_code,
               s.cell_id, w.weather_group, l.light_group
        FROM Crash c
        JOIN CrashSite s ON s.latitude = c.latitude AND s.longitude = c.longitude
        JOIN WeatherCondition w ON w.weather_code = c.weather_code
        JOIN LightCondition l ON l.light_code = c.light_code""")
    vehicles = query("""
        SELECT data_year, st_case,
               MAX(speeding_related IN (2, 3, 4, 5)) AS speeding,
               MAX(body_type BETWEEN 80 AND 89)      AS motorcycle,
               MAX(body_type BETWEEN 60 AND 79)      AS truck
        FROM Vehicle GROUP BY data_year, st_case""")
    people = query("SELECT data_year, st_case, MAX(person_type IN (5, 6)) AS ped_bike FROM Person GROUP BY data_year, st_case")
    stations = query("SELECT station_id, latitude, longitude FROM WeatherStation")
    coverage = query("""
        SELECT station_id, YEAR(obs_date) AS year, SUM(precipitation_mm IS NOT NULL) AS n_prcp,
               SUM(snowfall_mm IS NOT NULL) AS n_snow, SUM(temp_max_c IS NOT NULL) AS n_tmax
        FROM DailyWeather GROUP BY station_id, YEAR(obs_date)""")
    station_days = query(f"""
        SELECT station_id, YEAR(obs_date) AS year, {WBIN_SQL} AS wbin, COUNT(*) AS days
        FROM DailyWeather GROUP BY station_id, YEAR(obs_date), wbin""")
    profiles = query("SELECT condition_id, weather_group, light_group, national_est_crashes, national_serious_fatal_pct "
                     "FROM ConditionProfile ORDER BY condition_id")
    print(f"{len(crashes):,} crashes, {len(stations):,} stations, {len(coverage):,} station-years "
          f"({time.time() - t0:.0f}s)")

    crashes = crashes.merge(vehicles, on=["data_year", "st_case"], how="left").merge(people, on=["data_year", "st_case"], how="left")
    for c in ("speeding", "motorcycle", "truck", "ped_bike"):
        crashes[c] = pd.to_numeric(crashes[c]).fillna(0).astype(float)
    for c in ("n_prcp", "n_snow", "n_tmax"):
        coverage[c] = pd.to_numeric(coverage[c]).astype(int)
    coverage = coverage.merge(stations, on="station_id")
    coverage[["latitude", "longitude"]] = coverage[["latitude", "longitude"]].astype(float)
    station_days = station_days.dropna(subset=["wbin"]).astype({"wbin": int, "days": int, "year": int})
    crashes["crash_date"] = pd.to_datetime(crashes.crash_date)
    cell_xy = crashes.cell_id.str.split("_", expand=True).astype(int)
    crashes["iy"], crashes["ix"] = cell_xy[0], cell_xy[1]
    display(crashes.head(3))

# %% [markdown]
# ## 3. Grid cells and their weather stations
#
# The model covers every cell that had a fatal crash in 2022–2024, plus the ring of cells around each one
# (so it also learns what quiet cells look like). Each cell, each year, gets the nearest weather station with
# at least 300 days of precipitation readings: within 30 km if that station also reports snow or temperature
# (needed to spot snow/ice days), otherwise within 50 km.

# %%
KEY = ["iy", "ix"]
EARTH_KM = 6371.0


def nearest(pool: pd.DataFrame, lat: np.ndarray, lon: np.ndarray):
    tree = BallTree(np.radians(pool[["latitude", "longitude"]].values), metric="haversine")
    d, i = tree.query(np.radians(np.column_stack([lat, lon])), k=1)
    return d[:, 0] * EARTH_KM, pool.station_id.values[i[:, 0]]


if BUILD_DATASET:
    crash_cells = crashes[KEY].drop_duplicates()
    cells = (pd.concat([crash_cells.assign(iy=crash_cells.iy + dy, ix=crash_cells.ix + dx)
                        for dy in (-1, 0, 1) for dx in (-1, 0, 1)])
             .drop_duplicates().sort_values(KEY).reset_index(drop=True))
    cells["cell_id"] = cells.iy.astype(str) + "_" + cells.ix.astype(str)
    cells["lat"] = (cells.iy + 0.5) / 10
    cells["lon"] = (cells.ix + 0.5) / 10

    assigned = []
    for year in YEARS:
        pool = coverage[(coverage.year == year) & (coverage.n_prcp >= 300)]
        good = pool[(pool.n_snow >= 300) | (pool.n_tmax >= 300)]
        d_good, s_good = nearest(good, cells.lat.values, cells.lon.values)
        d_any, s_any = nearest(pool, cells.lat.values, cells.lon.values)
        use_good = d_good <= 30
        a = cells[KEY].copy()
        a["year"] = year
        a["station_id"] = np.where(use_good, s_good, np.where(d_any <= 50, s_any, None))
        a["station_km"] = np.where(use_good, d_good, np.where(d_any <= 50, d_any, np.nan))
        assigned.append(a)
    assigned = pd.concat(assigned, ignore_index=True)
    print(f"{len(crash_cells):,} cells with a fatal crash, {len(cells):,} cells including their neighbours")
    print(f"cell-years with a station: {assigned.station_id.notna().mean():.1%}; "
          f"distinct stations used: {assigned.station_id.nunique():,}")

# %% [markdown]
# ## 4. Build the dataset
#
# Every crash gets the weather class its cell's station recorded that day, and a light period from the police
# report (daylight/dawn/dusk = day; dark = dark; unknown light falls back to the hour). Then three tables:
#
# | Table | One row per | What it holds |
# |---|---|---|
# | `cells` | grid cell | location, distance to its station, how often its days are wet or snowy |
# | `cell_year` | cell and year | that year's crashes by light period and weather class, the weather-day counts, the crash mix, and the neighbouring cells' crashes |
# | `targets` | cell, year, light period, weather class | the number of days in that weather class (exposure) and the fatal crashes on those days (target) |

# %%
if BUILD_DATASET:
    t0 = time.time()
    cr = crashes.merge(assigned[KEY + ["year", "station_id"]], left_on=KEY + ["data_year"], right_on=KEY + ["year"], how="left")
    need = cr.dropna(subset=["station_id"])[["station_id", "crash_date"]].drop_duplicates()
    pairs_needed = [(s, d.date()) for s, d in need.itertuples(index=False, name=None)]
    found = []
    for i in range(0, len(pairs_needed), 2000):
        chunk = pairs_needed[i:i + 2000]
        found.append(query(f"SELECT station_id, obs_date AS crash_date, {WBIN_SQL} AS wbin FROM DailyWeather "
                           f"WHERE (station_id, obs_date) IN ({','.join(['(%s,%s)'] * len(chunk))})",
                           [v for p in chunk for v in p]))
    day_wx = pd.concat(found, ignore_index=True)
    day_wx["crash_date"] = pd.to_datetime(day_wx.crash_date)
    cr = cr.merge(day_wx, on=["station_id", "crash_date"], how="left")
    cr["period"] = np.select(
        [cr.light_group.eq("day"), cr.light_group.eq("dark"), cr.crash_hour.between(6, 17), cr.crash_hour.le(23)],
        [0, 1, 0, 1], default=-1)
    cr["rural"] = cr.rural_urban.eq(1).astype(float)
    cr["freeway"] = cr.func_sys_code.isin([1, 2]).astype(float)
    cr["local"] = cr.func_sys_code.eq(7).astype(float)
    print(f"station reading found for {cr.wbin.notna().mean():.1%} of crashes ({time.time() - t0:.0f}s)")
    print("crashes by weather class:", cr.wbin.map({0: "dry", 1: "wet", 2: "snow/ice"}).fillna("no reading").value_counts().to_dict())

# %%
def ring_sums(df: pd.DataFrame, cols: list[str], rmin: int, rmax: int) -> pd.DataFrame:
    """Sum of `cols` over the cells at Chebyshev distance rmin..rmax around each cell, per year."""
    base = df[KEY + ["year"] + cols]
    shifted = [base.assign(iy=base.iy - dy, ix=base.ix - dx)
               for dy in range(-rmax, rmax + 1) for dx in range(-rmax, rmax + 1) if max(abs(dy), abs(dx)) >= rmin]
    return pd.concat(shifted).groupby(KEY + ["year"])[cols].sum()


if BUILD_DATASET:
    ok = cr[cr.period >= 0]
    # exposure: days in each weather class at the cell's station
    days = (assigned.dropna(subset=["station_id"]).merge(station_days, on=["station_id", "year"])
            .pivot_table(index=KEY + ["year"], columns="wbin", values="days", aggfunc="sum", fill_value=0))
    days.columns = [f"days{int(c)}" for c in days.columns]
    # one year of history per cell
    hist = ok.groupby(KEY + ["data_year"]).agg(
        h_n=("st_case", "size"), h_fat=("fatalities", "sum"), h_rural=("rural", "mean"), h_freeway=("freeway", "mean"),
        h_local=("local", "mean"), h_speeding=("speeding", "mean"), h_moto=("motorcycle", "mean"),
        h_truck=("truck", "mean"), h_ped=("ped_bike", "mean"))
    by_p = ok.pivot_table(index=KEY + ["data_year"], columns="period", values="st_case", aggfunc="size", fill_value=0)
    by_p.columns = [f"h_p{int(c)}" for c in by_p.columns]
    by_b = ok.dropna(subset=["wbin"]).pivot_table(index=KEY + ["data_year"], columns="wbin", values="st_case", aggfunc="size", fill_value=0)
    by_b.columns = [f"h_b{int(c)}" for c in by_b.columns]
    h = pd.concat([hist, by_p, by_b], axis=1)
    h.index = h.index.set_names(KEY + ["year"])
    cell_year = (pd.concat([cells[KEY].assign(year=y) for y in YEARS], ignore_index=True)
                 .merge(h, left_on=KEY + ["year"], right_index=True, how="left")
                 .merge(days, left_on=KEY + ["year"], right_index=True, how="left"))
    counts = ["h_n", "h_fat", "h_p0", "h_p1", "h_b0", "h_b1", "h_b2"]
    cell_year[counts] = cell_year[counts].fillna(0)
    r1 = ring_sums(cell_year, ["h_n", "h_p0", "h_p1", "h_b1", "h_b2"], 1, 1).add_prefix("r1_")
    r2 = ring_sums(cell_year, ["h_n"], 2, 2).add_prefix("r2_")
    cell_year = cell_year.merge(r1, left_on=KEY + ["year"], right_index=True, how="left").merge(r2, left_on=KEY + ["year"], right_index=True, how="left")
    ring_cols = [c for c in cell_year.columns if c.startswith(("r1_", "r2_"))]
    cell_year[ring_cols] = cell_year[ring_cols].fillna(0)
    cell_year = cell_year.merge(cells[KEY + ["cell_id"]], on=KEY)[["cell_id", *KEY, "year", *mf.HIST_COLS]]

    # static cell features: station distance and climate (share of days that are wet or snowy, all years)
    tot = days.groupby(level=KEY)[["days0", "days1", "days2"]].sum()
    climate = pd.DataFrame({"wet_share": tot.days1 / tot.sum(axis=1), "snow_share": tot.days2 / tot.sum(axis=1)})
    cells = (cells.drop(columns=[c for c in ("station_km", "wet_share", "snow_share") if c in cells])
             .merge(assigned.groupby(KEY).station_km.mean(), left_on=KEY, right_index=True, how="left")
             .merge(climate, left_on=KEY, right_index=True, how="left"))[["cell_id", *KEY, *mf.STATIC_COLS]]

    # targets: fatal crashes per cell, year, light period and weather class, with the days of that class
    y = (ok.dropna(subset=["wbin"]).astype({"wbin": int})
         .groupby(KEY + ["data_year", "period", "wbin"]).size().rename("crashes").reset_index().rename(columns={"data_year": "year"}))
    expo = days.reset_index().melt(id_vars=KEY + ["year"], value_vars=["days0", "days1", "days2"], var_name="wbin", value_name="days")
    expo["wbin"] = expo.wbin.str[-1].astype(int)
    expo = expo[expo.days > 0]
    targets = (pd.concat([expo.assign(period=p) for p in (0, 1)], ignore_index=True)
               .merge(y, on=KEY + ["year", "period", "wbin"], how="left"))
    targets["crashes"] = targets.crashes.fillna(0).astype(int)
    targets = targets.merge(cells[KEY + ["cell_id"]], on=KEY)[["cell_id", *KEY, "year", "period", "wbin", "days", "crashes"]]
    targets = targets.sort_values(["year", *KEY, "period", "wbin"]).reset_index(drop=True)

    # police-reported conditions per cell and year (used only for the Stage 2 comparison below)
    police = ok.groupby(KEY + ["data_year", "weather_group", "light_group"]).size().rename("n").reset_index()

    for name, df in (("cells", cells), ("cell_year", cell_year), ("targets", targets), ("police_conditions", police),
                     ("condition_profiles", profiles)):
        df.to_csv(DATASET_DIR / f"{name}.csv.gz", index=False)
    print(f"saved to {DATASET_DIR}: cells {len(cells):,} rows, cell_year {len(cell_year):,}, "
          f"targets {len(targets):,} ({targets.crashes.sum():,} crashes)")
else:
    cells = pd.read_csv(DATASET_DIR / "cells.csv.gz")
    cell_year = pd.read_csv(DATASET_DIR / "cell_year.csv.gz")
    targets = pd.read_csv(DATASET_DIR / "targets.csv.gz")
    police = pd.read_csv(DATASET_DIR / "police_conditions.csv.gz")
    profiles = pd.read_csv(DATASET_DIR / "condition_profiles.csv.gz")
    print(f"loaded from {DATASET_DIR}: cells {len(cells):,}, cell_year {len(cell_year):,}, targets {len(targets):,}")

targets.head()

# %% [markdown]
# ## 5. A first look at the data

# %%
if BUILD_DATASET:
    known = cr[cr.weather_group.ne("unknown") & cr.light_group.ne("unknown")]
    print("Fatal crashes 2022-2024 by police-reported weather and light:")
    display(known.pivot_table(index="weather_group", columns="light_group", values="st_case", aggfunc="size", fill_value=0))
    print("How often the station's weather class agrees with the police report (row %):")
    display((pd.crosstab(cr.weather_group, cr.wbin.map({0: "dry", 1: "wet", 2: "snow/ice"}).fillna("no reading"),
                         normalize="index") * 100).round(1))

# %%
fig, axes = plt.subplots(1, 2, figsize=(12, 4.2), gridspec_kw={"width_ratios": [1.6, 1]})
per_cell = targets.groupby("cell_id").crashes.sum()
c = cells.set_index("cell_id").join(per_cell).fillna({"crashes": 0})
c = c[(c.lon > -125) & (c.lon < -66) & (c.lat > 24) & (c.lat < 50) & (c.crashes > 0)]
sc = axes[0].scatter(c.lon, c.lat, c=np.log10(c.crashes), s=1.2, cmap="inferno_r")
axes[0].set_title("Fatal crashes per cell, 2022-2024 (log10)")
axes[0].set_aspect(1.25)
axes[0].set_xticks([]); axes[0].set_yticks([])
plt.colorbar(sc, ax=axes[0], shrink=0.8)
vc = per_cell.reindex(cells.cell_id, fill_value=0).clip(upper=20).value_counts().sort_index()
axes[1].bar(vc.index, vc.values, color="#3b6ea5")
axes[1].set_yscale("log"); axes[1].set_xlabel("fatal crashes in 3 years (20 = 20 or more)"); axes[1].set_ylabel("cells")
axes[1].set_title("Most cells have very few fatal crashes")
plt.tight_layout(); plt.show()

# %% [markdown]
# **Is a wet or snowy day more dangerous?** The raw national rates mix up places: snow falls mostly in quieter
# northern areas. Comparing days *within the same cell* (a Mantel–Haenszel rate ratio) removes that.

# %%
def rate_ratio(t: pd.DataFrame, b: int, period=None) -> float:
    """Within-cell Mantel-Haenszel ratio of the fatal-crash rate per day: weather class b vs dry days."""
    d = t if period is None else t[t.period == period]
    g = d.groupby(["cell_id", "wbin"])[["days", "crashes"]].sum().unstack("wbin")
    if period is None:  # both light periods share the same days
        g["days"] = g["days"] / 2
    T0, T1, a0, a1 = g["days"][0], g["days"][b], g["crashes"][0], g["crashes"][b]
    m = (T0 > 0) & (T1 > 0)
    Tt = T0 + T1
    return float((a1[m] * T0[m] / Tt[m]).sum() / (a0[m] * T1[m] / Tt[m]).sum())


nat = targets.groupby(["period", "wbin"])[["crashes", "days"]].sum()
nat["per_1000_cell_days"] = 1000 * nat.crashes / nat.days
display(nat.unstack("period").round(3))
mh = pd.DataFrame({p: {w: rate_ratio(targets, b, None if p == "all" else (0 if p == "day" else 1))
                       for w, b in (("wet vs dry", 1), ("snow/ice vs dry", 2))} for p in ("day", "dark", "all")})
print("Within-cell rate ratio of fatal crashes per day:")
display(mh.round(3))

# %% [markdown]
# Within the same place, wet and snowy days have *fewer* fatal crashes per day than dry days. Traffic-safety
# research finds the same: linking 1.4 million US fatal crashes to daily weather, Eisenberg & Warner (2005,
# *American Journal of Public Health*) found fewer fatal crashes on snow days than dry days, but more injury and
# property-damage crashes, likely because people drive less and slower. The model learns these effects from the
# data rather than assuming bad weather is worse.

# %% [markdown]
# ## 6. Training rows
#
# Each row pairs **one year of a cell's history** (features) with **a different year's outcome** (target)
# for one light period and weather class. The target year never appears in its own features. When scoring,
# the model is applied to each year of history and the predictions are averaged.
#
# The exposure enters as an offset: LightGBM's Poisson objective with `init_score = log(days)`, so the model
# learns the log of the crash rate *per day*.

# %%
cells = cells.sort_values(KEY).reset_index(drop=True)
cell_index = pd.Series(np.arange(len(cells)), index=cells.cell_id)
# Stored as 32-bit floats in the bundle, so the model is trained on exactly those values.
STATIC = cells[mf.STATIC_COLS].to_numpy(np.float32).astype(float)
HIST = np.full((len(cells), len(YEARS), len(mf.HIST_COLS)), np.nan)
for yi, year in enumerate(YEARS):
    cy = cell_year[cell_year.year == year]
    HIST[cell_index[cy.cell_id].values, yi] = cy[mf.HIST_COLS].to_numpy(np.float32).astype(float)
T_ci = cell_index[targets.cell_id].values
print(f"static {STATIC.shape}, history {HIST.shape}, target rows {len(targets):,}")


def training_rows(target_years, history_years):
    """Feature matrix, target, exposure and row ids for every (target row, history year) pair."""
    sel = np.flatnonzero(targets.year.isin(target_years).values)
    parts = []
    for hy in history_years:
        hi = YEARS.index(hy)
        s = sel[targets.year.values[sel] != hy]
        parts.append((s, np.full(len(s), hi)))
    rows = np.concatenate([p[0] for p in parts]); hist_i = np.concatenate([p[1] for p in parts])
    X = mf.feature_rows(STATIC[T_ci[rows]], HIST[T_ci[rows], hist_i],
                        targets.period.values[rows], targets.wbin.values[rows])
    return X, targets.crashes.values[rows].astype(float), targets.days.values[rows].astype(float), rows, hist_i


def poisson_deviance(y, mu) -> float:
    y = np.asarray(y, float); mu = np.maximum(np.asarray(mu, float), 1e-12)
    return float(2 * np.mean(np.where(y > 0, y * np.log(np.where(y > 0, y, 1) / mu), 0) - (y - mu)))


train_years = [y for y in YEARS if y != TEST_YEAR]
X_tr, y_tr, d_tr, rows_tr, h_tr = training_rows(train_years, train_years)
X_te, y_te, d_te, rows_te, h_te = training_rows([TEST_YEAR], train_years)
print(f"train: {len(y_tr):,} rows ({y_tr.sum():,.0f} crashes, targets {train_years}); "
      f"test: {len(y_te):,} rows (target {TEST_YEAR}, history {train_years})")
pd.DataFrame(X_tr[:5], columns=mf.FEATURES)

# %% [markdown]
# ## 7. Train and compare models on 2024
#
# Early stopping uses 10% of the training cells, held out as a group so neighbouring rows of one cell never
# straddle the split. All models below are scored on the same 2024 rows.

# %%
rng = np.random.default_rng(SEED)
train_cells = np.unique(T_ci[rows_tr])
val_cells = rng.choice(train_cells, size=len(train_cells) // 10, replace=False)
is_val = np.isin(T_ci[rows_tr], val_cells)

PARAMS = dict(objective="poisson", learning_rate=0.05, num_leaves=127, min_data_in_leaf=400, feature_fraction=0.8,
              bagging_fraction=0.8, bagging_freq=1, lambda_l2=1.0, seed=SEED, deterministic=True,
              force_row_wise=True, num_threads=THREADS, verbose=-1)


def lgb_data(X, y, d, ref=None):
    return lgb.Dataset(X, y, init_score=np.log(d), feature_name=mf.FEATURES, reference=ref)


t0 = time.time()
dtrain = lgb_data(X_tr[~is_val], y_tr[~is_val], d_tr[~is_val])
dvalid = lgb_data(X_tr[is_val], y_tr[is_val], d_tr[is_val], ref=dtrain)
model_eval = lgb.train(PARAMS, dtrain, num_boost_round=4000, valid_sets=[dvalid],
                       callbacks=[lgb.early_stopping(100, verbose=False)])
BEST_ITER = model_eval.best_iteration
print(f"LightGBM: best iteration {BEST_ITER}, validation Poisson loss {model_eval.best_score['valid_0']['poisson']:.5f} "
      f"({time.time() - t0:.0f}s)")

# %%
# The test rows have one entry per history year; average the predictions per 2024 target row.
test_frame = targets.iloc[rows_te][["cell_id", "period", "wbin", "days", "crashes"]].copy()
test_frame["row"] = rows_te
test_frame["lgb"] = np.exp(model_eval.predict(X_te, raw_score=True)) * d_te

# National rate per light period and weather class (training years only)
tr_t = targets[targets.year.isin(train_years)]
r0 = (tr_t.groupby(["period", "wbin"]).crashes.sum() / tr_t.groupby(["period", "wbin"]).days.sum()).rename("r0")
R0 = np.zeros((2, 3))
for (p, b), v in r0.items():
    R0[int(p), int(b)] = v
test_frame["r0"] = R0[test_frame.period.values, test_frame.wbin.values]

# Empirical-Bayes baseline: the cell's own rate in that history year, shrunk toward the national rate.
F = {name: i for i, name in enumerate(mf.FEATURES)}
def eb_rate(X, r0v, m):
    k = X[:, F["h_same_b"]] * np.where(X[:, F["h_n"]] > 0, X[:, F["h_same_p"]] / np.maximum(X[:, F["h_n"]], 1), 0.5)
    days_b = np.choose(X[:, F["wbin"]].astype(int), [X[:, F["days0"]], X[:, F["days1"]], X[:, F["days2"]]])
    days_b = np.nan_to_num(days_b, nan=0.0)
    return (k + m * r0v) / (days_b + m)

r0_tr = R0[X_tr[:, F["period"]].astype(int), X_tr[:, F["wbin"]].astype(int)]
eb_grid = {m: poisson_deviance(y_tr, eb_rate(X_tr, r0_tr, m) * d_tr) for m in (25, 50, 100, 200, 400, 800, 1600, 3200, 6400)}
EB_M = min(eb_grid, key=eb_grid.get)
test_frame["eb"] = eb_rate(X_te, test_frame.r0.values, EB_M) * d_te
print("empirical-Bayes pseudo-days chosen on the training years:", EB_M)

# Poisson GLM on the same features (log counts, shares with missing-value flags), fitted to the rate with day weights
count_like = [c for c in mf.FEATURES if c not in ("period", "wbin", "lat", "lon", "wet_share", "snow_share", "h_rate_b")
              and not c.startswith(("h_rural", "h_freeway", "h_local", "h_speeding", "h_moto", "h_truck", "h_ped"))]
def glm_matrix(X):
    cols = []
    for name in mf.FEATURES:
        v = X[:, F[name]]
        if name == "wbin":
            cols += [(v == 1).astype(float), (v == 2).astype(float)]
        elif name in count_like:
            cols.append(np.log1p(np.nan_to_num(np.maximum(v, 0), nan=0.0)))
        elif name == "h_rate_b":
            cols += [np.log1p(1000 * np.nan_to_num(v, nan=0.0)), np.isnan(v).astype(float)]
        else:
            cols += [np.nan_to_num(v, nan=0.0), np.isnan(v).astype(float)]
    return np.column_stack(cols)

G_tr = glm_matrix(X_tr); g_mu, g_sd = G_tr.mean(0), G_tr.std(0); g_sd[g_sd == 0] = 1
t0 = time.time()
glm = PoissonRegressor(alpha=1e-4, max_iter=300).fit((G_tr - g_mu) / g_sd, y_tr / d_tr, sample_weight=d_tr)
test_frame["glm"] = glm.predict((glm_matrix(X_te) - g_mu) / g_sd) * d_te
print(f"Poisson GLM fitted ({time.time() - t0:.0f}s)")

per_row = test_frame.groupby("row").agg(cell_id=("cell_id", "first"), period=("period", "first"), wbin=("wbin", "first"),
                                        crashes=("crashes", "first"), days=("days", "first"), r0=("r0", "first"),
                                        eb=("eb", "mean"), glm=("glm", "mean"), lgb=("lgb", "mean"))
per_row["national"] = per_row.r0 * per_row.days
latest = test_frame[h_te == YEARS.index(max(train_years))]
print(f"{len(per_row):,} test rows, {per_row.crashes.sum():,} fatal crashes in {TEST_YEAR}")

# %%
# Cell-level ranking: how well each method ranks cells by their 2024 fatal crashes.
cell_eval = per_row.groupby("cell_id")[["crashes", "national", "eb", "glm", "lgb"]].sum()
# What the Stage 2 placeholder ranks by: 2022-2023 crash counts per police-reported condition, weighted by CRSS severity
sev = profiles.set_index(["weather_group", "light_group"]).national_serious_fatal_pct.astype(float)
sev = sev / sev.mean()
p_hist = police[police.data_year.isin(train_years)].merge(sev.rename("w").reset_index(), on=["weather_group", "light_group"])
p_hist["cell_id"] = p_hist.iy.astype(str) + "_" + p_hist.ix.astype(str)
cell_eval["stage2"] = (p_hist.n * p_hist.w).groupby(p_hist.cell_id).sum().reindex(cell_eval.index, fill_value=0) / len(train_years)
last_year = targets[targets.year == max(train_years)].groupby("cell_id").crashes.sum()
cell_eval["last_year"] = last_year.reindex(cell_eval.index, fill_value=0)


def capture(col: str, frac: float) -> float:
    k = int(round(len(cell_eval) * frac))
    return float(cell_eval.sort_values(col, ascending=False, kind="stable").head(k).crashes.sum() / cell_eval.crashes.sum())


null_dev = poisson_deviance(per_row.crashes, per_row.national)
names = {"national": "National rate (baseline)", "eb": "Empirical Bayes", "glm": "Poisson GLM", "lgb": "LightGBM (chosen)",
         "stage2": "Stage 2 placeholder ranking", "last_year": f"{max(train_years)} crash counts"}
results = []
for col in ("national", "eb", "glm", "lgb", "stage2", "last_year"):
    row = {"model": names[col]}
    if col in per_row:
        dv = poisson_deviance(per_row.crashes, per_row[col])
        row.update({"Poisson deviance": dv, "D² (deviance explained)": 1 - dv / null_dev,
                    f"predicted {TEST_YEAR} crashes": per_row[col].sum()})
    row.update({"cell Spearman": spearmanr(cell_eval.crashes, cell_eval[col]).statistic,
                "top 1% cells capture": capture(col, 0.01), "top 5% cells capture": capture(col, 0.05)})
    results.append(row)
results = pd.DataFrame(results).set_index("model")
print(f"Actual {TEST_YEAR} fatal crashes in these rows: {per_row.crashes.sum():,}")
print(f"LightGBM using only the most recent history year: D² {1 - poisson_deviance(latest.crashes, latest.lgb) / poisson_deviance(latest.crashes, latest.r0 * latest.days):.4f}")
results.style.format(precision=4, na_rep="–")

# %% [markdown]
# LightGBM is best on every measure. The "crash counts" row is a useful ceiling check: last year's counts rank
# cells only so well because fatal crashes are rare and noisy, and the model beats it by pooling a cell's
# history with its neighbours, road types and climate.

# %%
fig, axes = plt.subplots(1, 3, figsize=(14, 4))
per_row["decile"] = pd.qcut(per_row.lgb.rank(method="first"), 10, labels=False) + 1
cal = per_row.groupby("decile")[["crashes", "lgb"]].sum()
axes[0].plot(cal.index, cal.crashes, "o-", label=f"actual {TEST_YEAR}")
axes[0].plot(cal.index, cal.lgb, "s--", label="predicted")
axes[0].set_yscale("log"); axes[0].set_xlabel("decile of predicted risk"); axes[0].set_ylabel("fatal crashes")
axes[0].set_title("Calibration on 2024"); axes[0].legend()
for col, style in (("lgb", "-"), ("glm", "--"), ("stage2", ":"), ("last_year", "-.")):
    s = cell_eval.sort_values(col, ascending=False, kind="stable").crashes.cumsum() / cell_eval.crashes.sum()
    axes[1].plot(np.arange(1, len(s) + 1) / len(s) * 100, s.values * 100, style, label=names[col])
axes[1].set_xlim(0, 20); axes[1].set_xlabel("% of cells, highest predicted first"); axes[1].set_ylabel("% of 2024 fatal crashes")
axes[1].set_title("Hotspot capture"); axes[1].legend(fontsize=8)
sample = rng.choice(len(X_te), size=min(len(X_te), 50_000), replace=False)
contrib = model_eval.predict(X_te[sample], pred_contrib=True)[:, :-1]
imp = pd.Series(np.abs(contrib).mean(0), index=mf.FEATURES).sort_values().tail(15)
axes[2].barh(imp.index, imp.values, color="#3b6ea5")
axes[2].set_title("Mean |SHAP value| (top 15)"); axes[2].set_xlabel("effect on log rate")
plt.tight_layout(); plt.show()

# %% [markdown]
# **What the model learned about conditions.** The median, across cells, of the predicted 2024 rate on wet or
# snowy days divided by the same cell's dry-day rate, and dark periods divided by daylight:

# %%
pr = per_row.assign(rate=per_row.lgb / per_row.days)
piv = pr.pivot_table(index=["cell_id", "period"], columns="wbin", values="rate")
light = pr[pr.wbin == 0].pivot_table(index="cell_id", columns="period", values="rate").dropna()
effects = pd.DataFrame({
    "model (median within-cell ratio)": [np.nanmedian(piv[1] / piv[0]), np.nanmedian(piv[2] / piv[0]), np.median(light[1] / light[0])],
    "data (Mantel-Haenszel, section 5)": [mh.loc["wet vs dry", "all"], mh.loc["snow/ice vs dry", "all"], np.nan]},
    index=["wet day vs dry day", "snow/ice day vs dry day", "dark period vs daylight (dry days)"])
effects.round(3)

# %% [markdown]
# ## 8. Final model on all three years
#
# Same settings, trained on every (target year, history year) pair. Early stopping on held-out cells picks the
# number of trees; then the model is refitted on all rows with that number.

# %%
del X_tr, X_te, G_tr, dtrain, dvalid   # free memory before the larger final fit
t0 = time.time()
X_all, y_all, d_all, rows_all, h_all = training_rows(YEARS, YEARS)
all_cells = np.unique(T_ci[rows_all])
val_cells = rng.choice(all_cells, size=len(all_cells) // 10, replace=False)
is_val = np.isin(T_ci[rows_all], val_cells)
d1 = lgb_data(X_all[~is_val], y_all[~is_val], d_all[~is_val])
d2 = lgb_data(X_all[is_val], y_all[is_val], d_all[is_val], ref=d1)
probe = lgb.train(PARAMS, d1, num_boost_round=4000, valid_sets=[d2], callbacks=[lgb.early_stopping(100, verbose=False)])
FINAL_ITER = probe.best_iteration
model = lgb.train(PARAMS, lgb_data(X_all, y_all, d_all), num_boost_round=FINAL_ITER)
print(f"final model: {len(y_all):,} rows, {FINAL_ITER} trees ({time.time() - t0:.0f}s)")

if EXPORT_TRAINING_TABLE:
    flat = pd.DataFrame(X_all, columns=mf.FEATURES)
    flat.insert(0, "cell_id", targets.cell_id.values[rows_all])
    flat.insert(1, "target_year", targets.year.values[rows_all])
    flat.insert(2, "history_year", np.array(YEARS)[h_all])
    flat["days"] = d_all
    flat["crashes"] = y_all.astype(int)
    flat.to_csv(DATASET_DIR / "training_rows.csv.gz", index=False, float_format="%.6g")
    print(f"saved the flat training table: {len(flat):,} rows")

# %% [markdown]
# ## 9. From predicted rate to the 0–100 risk score
#
# For each cell and each of the app's 8 conditions (weather × light), the score uses the predicted fatal-crash
# rate per day, averaged over the three years of history:
#
# * **dry, wet, snow/ice** map to the station weather classes 0, 1, 2; **day/dark** to the light period.
# * **Fog / low visibility** is not in the station data, so it is scored as a dry day multiplied by how much more
#   often a fog crash is fatal than a dry-weather crash nationally (FARS fatal crashes ÷ CRSS police-reported
#   crashes, from `ConditionProfile`). This is an approximation, flagged as such in the bundle.
# * The rate is mapped to 0–100 on a log scale between two anchors: the 5th percentile of all (cell, condition)
#   rates scores 0 and the 99.9th percentile scores 100, so only the worst 0.1% of hotspots reach the top.
# * In the app, recent community reports then push the score up exactly as the Stage 2 view does.

# %%
WEATHER_BIN = {"dry": 0, "wet": 1, "snow_ice": 2, "low_visibility": 0}
LIGHT_PERIOD = {"day": 0, "dark": 1}
REPORT_WEIGHT = 0.25   # the Stage 2 view adds 0.5 * reports inside exp(-x / 2)

prof = profiles.set_index(["weather_group", "light_group"])
fars = police.groupby(["weather_group", "light_group"]).n.sum()
fog_factor = {}
for lg in ("day", "dark"):
    fog = fars[("low_visibility", lg)] / float(prof.loc[("low_visibility", lg), "national_est_crashes"])
    dry = fars[("dry", lg)] / float(prof.loc[("dry", lg), "national_est_crashes"])
    fog_factor[lg] = float(fog / dry)
print("fog factor (how much more often a fog crash is fatal than a dry one):", {k: round(v, 3) for k, v in fog_factor.items()})


def predict_rates(model, ci: np.ndarray, weather_group: str, light_group: str) -> np.ndarray:
    """Predicted fatal crashes per day for cells `ci` under one condition (mean over history years)."""
    n, ny = len(ci), len(YEARS)
    X = mf.feature_rows(np.repeat(STATIC[ci], ny, axis=0), HIST[ci].reshape(n * ny, -1),
                        LIGHT_PERIOD[light_group], WEATHER_BIN[weather_group])
    rate = np.exp(model.predict(X, raw_score=True)).reshape(n, ny).mean(axis=1)
    return rate * (fog_factor[light_group] if weather_group == "low_visibility" else 1.0)


all_ci = np.arange(len(cells))
CONDITIONS = [(w, l) for w in ("dry", "wet", "snow_ice", "low_visibility") for l in ("day", "dark")]
rates = pd.DataFrame({f"{w}/{l}": predict_rates(model, all_ci, w, l) for w, l in CONDITIONS}, index=cells.cell_id)
log_rates = np.log(rates.values.ravel())
LOG_LO, LOG_HI = float(np.quantile(log_rates, 0.05)), float(np.quantile(log_rates, 0.999))
scores = pd.DataFrame(mf.base_score(rates.values, LOG_LO, LOG_HI), index=rates.index, columns=rates.columns)
print(f"score anchors: rate {np.exp(LOG_LO):.2e}/day -> 0, {np.exp(LOG_HI):.2e}/day -> 100")
levels = pd.cut(scores.values.ravel(), [-0.1, 25, 50, 75, 100.1], labels=["low", "moderate", "high", "very high"])
print("share of (cell, condition) pairs by risk level:", (pd.Series(levels).value_counts(normalize=True).sort_index() * 100).round(1).to_dict())
scores.describe().T.round(1)

# %%
def cell_of(lat: float, lon: float) -> str:
    return f"{int(np.floor(lat * 10))}_{int(np.floor(lon * 10))}"


places = {"Chicago Loop": (41.88, -87.63), "Downtown Los Angeles": (34.05, -118.25), "Phoenix (I-10)": (33.45, -112.07),
          "Champaign-Urbana": (40.11, -88.24), "Lewistown, MT": (47.06, -109.43), "Duluth, MN": (46.79, -92.11)}
places = {name: cell_of(*ll) for name, ll in places.items() if cell_of(*ll) in scores.index}
example = scores.loc[list(places.values())].round(1)
example.index = [f"{k} ({v})" for k, v in places.items()]
example

# %%
fig, axes = plt.subplots(1, 2, figsize=(12, 4))
axes[0].hist(scores["dry/day"], bins=50, color="#3b6ea5")
axes[0].set_title("Risk scores, clear weather in daylight"); axes[0].set_xlabel("score"); axes[0].set_ylabel("cells")
m = scores.reset_index().merge(cells[["cell_id", "lat", "lon"]], on="cell_id")
m = m[(m.lon > -125) & (m.lon < -66) & (m.lat > 24) & (m.lat < 50)].sort_values("dry/day")
s = axes[1].scatter(m.lon, m.lat, c=m["dry/day"], s=1, cmap="RdYlGn_r", vmin=0, vmax=100)
axes[1].set_aspect(1.25); axes[1].set_xticks([]); axes[1].set_yticks([])
axes[1].set_title("Risk score map (clear, daylight)")
plt.colorbar(s, ax=axes[1], shrink=0.8)
plt.tight_layout(); plt.show()

# %% [markdown]
# ## 10. Export the model bundle for the backend
#
# `backend/app/risk/model/` gets four files:
#
# | File | Contents |
# |---|---|
# | `model.txt.gz` | the LightGBM model |
# | `features.npz` | each cell's static values and its three years of history (the model's inputs) |
# | `metadata.json` | feature order, condition mapping, fog factor, score anchors, report weight, metrics, data snapshot |
# | `golden.json` | scores computed here for sample cells; a backend test checks the app reproduces them |

# %%
with gzip.open(BUNDLE_DIR / "model.txt.gz", "wt", encoding="utf-8") as fh:
    fh.write(model.model_to_string())
np.savez_compressed(BUNDLE_DIR / "features.npz", iy=cells.iy.to_numpy(np.int16), ix=cells.ix.to_numpy(np.int16),
                    static=STATIC.astype(np.float32), hist=HIST.astype(np.float32), years=np.array(YEARS, dtype=np.int16))

metrics = results.drop(columns=[c for c in results.columns if c.startswith("predicted")]).round(4)
metadata = {
    "name": "LightGBM fatal-crash rate model",
    "version": dt.date.today().isoformat(),
    "created_at": dt.datetime.now().isoformat(timespec="seconds"),
    "target": "expected fatal crashes per day in a 0.1-degree grid cell, by light period and station weather class",
    "features": mf.FEATURES, "static_cols": mf.STATIC_COLS, "hist_cols": mf.HIST_COLS, "years": YEARS,
    "weather_bin": WEATHER_BIN, "light_period": LIGHT_PERIOD,
    "fog_factor": fog_factor, "fog_note": "Fog is not in the station data: scored as a dry day times the CRSS/FARS fatality ratio.",
    "score": {"log_rate_lo": LOG_LO, "log_rate_hi": LOG_HI, "report_weight": REPORT_WEIGHT,
              "anchors": "5th and 99.9th percentile of predicted rates over all cells and conditions"},
    "training": {"params": PARAMS, "trees": FINAL_ITER, "rows": int(len(y_all)), "crashes": int(y_all.sum() / (len(YEARS) - 1)),
                 "cells": int(len(cells)), "test_year": TEST_YEAR, "eval_trees": BEST_ITER,
                 "lightgbm": lgb.__version__, "python": platform.python_version()},
    "metrics_test_year": {k: {m: (None if pd.isna(v) else float(v)) for m, v in row.items()} for k, row in metrics.iterrows()},
    "condition_effects": effects.round(4).to_dict(),
}
(BUNDLE_DIR / "metadata.json").write_text(json.dumps(metadata, indent=2), encoding="utf-8")

# golden examples: a spread of cells, every condition
order = rates["dry/day"].sort_values()
pick = list(places.values()) + list(order.index[np.linspace(0, len(order) - 1, 34).astype(int)])
golden = [{"cell_id": c, "weather_group": w, "light_group": l, "rate": float(rates.loc[c, f"{w}/{l}"]),
           "base_score": float(scores.loc[c, f"{w}/{l}"])} for c in dict.fromkeys(pick) for w, l in CONDITIONS]
(BUNDLE_DIR / "golden.json").write_text(json.dumps(golden, indent=1), encoding="utf-8")
for f in sorted(BUNDLE_DIR.iterdir()):
    print(f"{f.name:15s} {f.stat().st_size / 1e6:6.2f} MB")

# %% [markdown]
# **Check the bundle.** Reload the files the way the backend does, rebuild the inputs with the shared feature
# code, and confirm the scores match the ones computed above.

# %%
reloaded = lgb.Booster(model_str=gzip.open(BUNDLE_DIR / "model.txt.gz", "rt", encoding="utf-8").read())
z = np.load(BUNDLE_DIR / "features.npz")
meta = json.loads((BUNDLE_DIR / "metadata.json").read_text(encoding="utf-8"))
idx = {f"{a}_{b}": i for i, (a, b) in enumerate(zip(z["iy"], z["ix"]))}
worst = 0.0
for g in golden:
    i = idx[g["cell_id"]]
    ny = len(meta["years"])
    X = mf.feature_rows(np.repeat(z["static"][[i]], ny, axis=0), z["hist"][i],
                        meta["light_period"][g["light_group"]], meta["weather_bin"][g["weather_group"]])
    rate = np.exp(reloaded.predict(X, raw_score=True)).mean()
    if g["weather_group"] == "low_visibility":
        rate *= meta["fog_factor"][g["light_group"]]
    s = float(mf.base_score(rate, meta["score"]["log_rate_lo"], meta["score"]["log_rate_hi"]))
    worst = max(worst, abs(s - g["base_score"]))
print(f"{len(golden)} golden scores reproduced from the bundle; largest difference {worst:.2e}")
assert worst < 0.05, "the reloaded bundle does not reproduce the notebook's scores"

# %% [markdown]
# ## 11. Summary
#
# * **Model:** LightGBM Poisson regression of fatal crashes per grid cell, light period and weather class, with
#   weather-station days as exposure. Trained on 2022–2024 FARS crashes joined to GHCN-Daily readings.
# * **Honest test (trained on 2022–2023, scored on 2024; table in section 7):** LightGBM explains about 50% of the
#   Poisson deviance (GLM 48%, empirical Bayes 38%). It ranks cells by their 2024 fatal crashes better than the
#   Stage 2 placeholder (Spearman about 0.51 vs 0.47) and than the previous year's counts (0.44), and the 5% of cells
#   it rates highest held about half of 2024's fatal crashes. Its decile calibration is close.
# * **Conditions:** within the same cell, the model predicts about 5% fewer fatal crashes per day on wet days and about
#   24% fewer on snow/ice days than on dry days, in line with the raw data and with published research.
# * **Using it:** set `RISK_MODEL=ml` for the backend (the default once this bundle exists). The backend loads
#   `backend/app/risk/model/` once and scores cells with `backend/app/risk/ml_features.py`, the same code
#   used here.
# * **Limits:** the rate is per day, not per vehicle-mile, because the data has no traffic volumes. Fewer people
#   drive in snow, so the daily rate of fatal crashes falls; per trip, snow is likely riskier. Fog is an
#   approximation. Retrain after reloading data: rerun this notebook.
