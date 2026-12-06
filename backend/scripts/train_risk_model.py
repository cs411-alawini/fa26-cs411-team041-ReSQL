"""Train the ML risk model and store its predictions in CellRiskML.

The model estimates, for every 0.1 degree grid cell and every one of the eight weather x light
condition profiles, the number of fatal crashes to expect there in a year under that condition.

Why a model at all? The Stage 2 view scores a cell straight from its own crash count, and the
counts are tiny: 22,084 of the 32,000-odd (cell, condition) pairs with any history have exactly
one crash in two years. One crash is not a rate, so the view's scores are mostly noise in the
tail. The model pools the evidence a single count cannot see: the crashes in the eight
neighbouring cells, what kind of roads the cell carries, whether it is urban, and how often the
nearest weather station actually records rain or snow.

Honesty of the evaluation: every feature is built from 2022-2023 only and the target is 2024,
so the model is scored on a year it never saw. The train/test split is by 1 degree block, not by
cell, because neighbouring cells share the neighbour features and a random cell-level split
would leak across the boundary.

Run it from the backend folder with the same settings the app uses (backend/.env or DB_*):

    python scripts/train_risk_model.py                 # train, evaluate, write CellRiskML
    python scripts/train_risk_model.py --dry-run       # train and evaluate, write nothing
    python scripts/train_risk_model.py --no-weather    # skip the DailyWeather features (faster)

Needs the extra packages in backend/requirements-ml.txt. The API itself does not: it reads the
predictions this script stores.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
import pymysql  # noqa: E402
from dotenv import load_dotenv  # noqa: E402
from scipy.stats import spearmanr  # noqa: E402
from sklearn.ensemble import HistGradientBoostingRegressor  # noqa: E402
from sklearn.metrics import mean_absolute_error, mean_poisson_deviance  # noqa: E402
from sklearn.neighbors import BallTree  # noqa: E402

MODEL_VERSION = "gbr-poisson-1"
HISTORY_YEARS = 2          # 2022 and 2023 make up the feature window
TARGET_YEAR = 2024
TEST_BLOCK_FRACTION = 0.2  # share of 1 degree blocks held out
RANDOM_SEED = 411

# Features the model is given. Everything here is derived from 2022-2023 only.
FEATURES = [
    # the cell's own history
    "hist_crashes", "hist_fatalities", "hist_sites", "hist_cond_crashes", "hist_cond_fatalities",
    # what is around it
    "nbr_crashes", "nbr_cond_crashes", "nbr_cells_with_crashes",
    # what kind of place it is
    "urban_share", "mean_persons", "mean_vehicles", "late_night_share",
    "fs_interstate", "fs_freeway", "fs_principal", "fs_minor_art",
    "fs_major_coll", "fs_minor_coll", "fs_local",
    "latitude", "longitude",
    # the condition being scored
    "condition_id", "is_wet", "is_snow", "is_low_vis", "is_dark",
    "national_serious_fatal_pct", "national_est_crashes",
    # how much weather the nearest station actually sees
    "wet_day_frac", "snow_day_frac", "mean_precip_mm", "mean_tmax_c", "mean_tmin_c", "mean_wind_ms",
]

CELL_HISTORY_SQL = """
SELECT s.cell_id,
       COUNT(*)                                   AS hist_crashes,
       SUM(c.fatalities)                          AS hist_fatalities,
       COUNT(DISTINCT c.latitude, c.longitude)    AS hist_sites,
       AVG(c.rural_urban = 2)                     AS urban_share,
       AVG(c.persons_involved)                    AS mean_persons,
       AVG(c.vehicles_involved)                   AS mean_vehicles,
       AVG(c.crash_hour <= 4 OR c.crash_hour BETWEEN 22 AND 23) AS late_night_share,
       AVG(c.func_sys_code = 1)                   AS fs_interstate,
       AVG(c.func_sys_code = 2)                   AS fs_freeway,
       AVG(c.func_sys_code = 3)                   AS fs_principal,
       AVG(c.func_sys_code = 4)                   AS fs_minor_art,
       AVG(c.func_sys_code = 5)                   AS fs_major_coll,
       AVG(c.func_sys_code = 6)                   AS fs_minor_coll,
       AVG(c.func_sys_code = 7)                   AS fs_local
FROM Crash c
JOIN CrashSite s ON s.latitude = c.latitude AND s.longitude = c.longitude
WHERE c.data_year < %s
GROUP BY s.cell_id
"""

# History and target in one pass. A crash counts towards a condition only when both its weather
# and its light are known, which is the same rule the CellRiskScore job uses.
CELL_CONDITION_SQL = """
SELECT s.cell_id, p.condition_id,
       SUM(c.data_year <  %(target)s)                                          AS hist_cond_crashes,
       SUM(CASE WHEN c.data_year < %(target)s THEN c.fatalities ELSE 0 END)    AS hist_cond_fatalities,
       SUM(c.data_year =  %(target)s)                                          AS target_crashes
FROM Crash c
JOIN CrashSite s        ON s.latitude = c.latitude AND s.longitude = c.longitude
JOIN WeatherCondition w ON w.weather_code = c.weather_code
JOIN LightCondition l   ON l.light_code = c.light_code
JOIN ConditionProfile p ON p.weather_group = w.weather_group AND p.light_group = l.light_group
GROUP BY s.cell_id, p.condition_id
"""

STATION_WEATHER_SQL = """
SELECT station_id,
       AVG(precipitation_mm > 0) AS wet_day_frac,
       AVG(snowfall_mm > 0)      AS snow_day_frac,
       AVG(precipitation_mm)     AS mean_precip_mm,
       AVG(temp_max_c)           AS mean_tmax_c,
       AVG(temp_min_c)           AS mean_tmin_c,
       AVG(avg_wind_ms)          AS mean_wind_ms
FROM DailyWeather
WHERE obs_date < %s
GROUP BY station_id
"""

CREATE_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS CellRiskML (
  cell_id         VARCHAR(12)   NOT NULL,
  condition_id    TINYINT       NOT NULL,
  predicted_rate  DECIMAL(10,5) NOT NULL,
  model_version   VARCHAR(32)   NOT NULL,
  computed_at     DATETIME      NOT NULL,
  PRIMARY KEY (cell_id, condition_id),
  CONSTRAINT chk_crml_rate CHECK (predicted_rate >= 0),
  CONSTRAINT fk_crml_cell FOREIGN KEY (cell_id)
    REFERENCES GridCell (cell_id) ON DELETE CASCADE,
  CONSTRAINT fk_crml_condition FOREIGN KEY (condition_id)
    REFERENCES ConditionProfile (condition_id) ON DELETE CASCADE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""

CREATE_CALIBRATION_SQL = """
CREATE TABLE IF NOT EXISTS RiskModelCalibration (
  model_version  VARCHAR(32)   NOT NULL,
  scale_k        DECIMAL(10,6) NOT NULL,
  shape_alpha    DECIMAL(10,6) NOT NULL,
  trained_at     DATETIME      NOT NULL,
  PRIMARY KEY (model_version),
  CONSTRAINT chk_cal_scale CHECK (scale_k > 0),
  CONSTRAINT chk_cal_shape CHECK (shape_alpha > 0)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4
"""


def fit_calibration(rate: np.ndarray, view_score: np.ndarray) -> tuple[float, float]:
    """Put the predicted rate on the same 0-100 scale the Stage 2 view already uses.

    The app's bands (low / moderate / high / very high) and everything users have seen so far
    are tied to that scale, so the ML model should not quietly move the goalposts: it should
    reorder the cells, not rescale them. The curve is

        score = 100 * (1 - exp(-(rate / K) ** alpha))

    and K and alpha are fitted so the two score distributions line up. Taking
    v = ln(-ln(1 - score/100)) and u = ln(rate), the curve is the straight line
    v = alpha * u - alpha * ln K, so matching quantiles is one least-squares fit.
    """
    qs = np.linspace(0.82, 0.999, 60)  # below ~0.81 the view is all zeros
    r_q = np.quantile(rate, qs)
    v_q = np.quantile(view_score, qs)
    ok = (r_q > 0) & (v_q > 0) & (v_q < 99.99)
    u = np.log(r_q[ok])
    v = np.log(-np.log1p(-v_q[ok] / 100.0))
    alpha, intercept = np.polyfit(u, v, 1)
    return float(np.exp(-intercept / alpha)), float(alpha)


def bands(score: np.ndarray) -> dict[str, int]:
    return {
        "low": int((score < 25).sum()),
        "moderate": int(((score >= 25) & (score < 50)).sum()),
        "high": int(((score >= 50) & (score < 75)).sum()),
        "very_high": int((score >= 75).sum()),
    }


def log(msg: str) -> None:
    print(msg, flush=True)


def connect() -> pymysql.connections.Connection:
    load_dotenv(os.path.join(os.path.dirname(HERE), ".env"))
    kwargs = dict(
        user=os.environ.get("DB_USER", "resql"),
        password=os.environ.get("DB_PASSWORD", ""),
        database=os.environ.get("DB_NAME", "resql"),
        charset="utf8mb4",
        cursorclass=pymysql.cursors.DictCursor,
        autocommit=False,
    )
    if os.environ.get("DB_UNIX_SOCKET"):
        kwargs["unix_socket"] = os.environ["DB_UNIX_SOCKET"]
    else:
        kwargs["host"] = os.environ.get("DB_HOST", "127.0.0.1")
        kwargs["port"] = int(os.environ.get("DB_PORT", "3306"))
    return pymysql.connect(**kwargs)


def read(conn, sql: str, params=None) -> pd.DataFrame:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        return pd.DataFrame(cur.fetchall())


def cell_coords(cell_ids: pd.Series) -> tuple[pd.Series, pd.Series]:
    """cell_id is FLOOR(lat*10)_FLOOR(lon*10); return the two integer parts."""
    parts = cell_ids.str.split("_", n=1, expand=True)
    return parts[0].astype(int), parts[1].astype(int)


def build_frame(conn, with_weather: bool) -> pd.DataFrame:
    log("Reading the grid and the condition profiles ...")
    cells = read(conn, "SELECT cell_id, min_latitude, min_longitude FROM GridCell")
    profiles = read(conn, "SELECT condition_id, weather_group, light_group, "
                          "national_est_crashes, national_serious_fatal_pct FROM ConditionProfile")
    cells["min_latitude"] = cells["min_latitude"].astype(float)
    cells["min_longitude"] = cells["min_longitude"].astype(float)
    # Score the middle of the cell, not its corner.
    cells["latitude"] = cells["min_latitude"] + 0.05
    cells["longitude"] = cells["min_longitude"] + 0.05
    lat_t, lon_t = cell_coords(cells["cell_id"])
    cells["lat_t"], cells["lon_t"] = lat_t, lon_t
    log(f"  {len(cells):,} cells x {len(profiles)} conditions = {len(cells) * len(profiles):,} rows")

    log(f"Reading per-cell crash history before {TARGET_YEAR} ...")
    hist = read(conn, CELL_HISTORY_SQL, (TARGET_YEAR,))
    for col in hist.columns:
        if col != "cell_id":
            hist[col] = hist[col].astype(float)
    cells = cells.merge(hist, on="cell_id", how="left")

    log(f"Reading per-cell-and-condition history and the {TARGET_YEAR} target ...")
    pairs = read(conn, CELL_CONDITION_SQL, {"target": TARGET_YEAR})
    for col in ("hist_cond_crashes", "hist_cond_fatalities", "target_crashes"):
        pairs[col] = pairs[col].astype(float)

    if with_weather:
        log("Reading weather exposure per station (scans DailyWeather, takes a moment) ...")
        t0 = time.time()
        wx = read(conn, STATION_WEATHER_SQL, (f"{TARGET_YEAR}-01-01",))
        stations = read(conn, "SELECT station_id, latitude, longitude FROM WeatherStation")
        log(f"  {len(wx):,} stations in {time.time() - t0:.0f}s")
        for col in wx.columns:
            if col != "station_id":
                wx[col] = pd.to_numeric(wx[col], errors="coerce")
        stations["latitude"] = stations["latitude"].astype(float)
        stations["longitude"] = stations["longitude"].astype(float)
        stations = stations.merge(wx, on="station_id", how="inner")
        # Nearest station to each cell centre, the same way the loader matches crashes.
        tree = BallTree(np.radians(stations[["latitude", "longitude"]].to_numpy()), metric="haversine")
        _, idx = tree.query(np.radians(cells[["latitude", "longitude"]].to_numpy()), k=1)
        near = stations.iloc[idx[:, 0]].reset_index(drop=True)
        for col in ("wet_day_frac", "snow_day_frac", "mean_precip_mm",
                    "mean_tmax_c", "mean_tmin_c", "mean_wind_ms"):
            cells[col] = near[col].to_numpy()
    else:
        for col in ("wet_day_frac", "snow_day_frac", "mean_precip_mm",
                    "mean_tmax_c", "mean_tmin_c", "mean_wind_ms"):
            cells[col] = np.nan

    log("Building neighbour features ...")
    own = dict(zip(zip(cells["lat_t"], cells["lon_t"]), cells["hist_crashes"].fillna(0.0)))
    offsets = [(dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if (dy, dx) != (0, 0)]
    nbr_crashes, nbr_cells = [], []
    for y, x in zip(cells["lat_t"], cells["lon_t"]):
        total, seen = 0.0, 0
        for dy, dx in offsets:
            v = own.get((y + dy, x + dx))
            if v is not None:
                total += v
                seen += 1
        nbr_crashes.append(total)
        nbr_cells.append(seen)
    cells["nbr_crashes"] = nbr_crashes
    cells["nbr_cells_with_crashes"] = nbr_cells

    # Every cell paired with every condition, so unseen combinations are scored too.
    frame = cells.merge(profiles, how="cross")
    frame = frame.merge(pairs, on=["cell_id", "condition_id"], how="left")
    for col in ("hist_cond_crashes", "hist_cond_fatalities", "target_crashes"):
        frame[col] = frame[col].fillna(0.0)
    for col in ("hist_crashes", "hist_fatalities", "hist_sites"):
        frame[col] = frame[col].fillna(0.0)

    log("Building per-condition neighbour features ...")
    cond_own = {
        (r.condition_id, lat, lon): r.hist_cond_crashes
        for r, lat, lon in zip(
            pairs.itertuples(index=False),
            *cell_coords(pairs["cell_id"]),
        )
    }
    nbr_cond = []
    for cond, y, x in zip(frame["condition_id"], frame["lat_t"], frame["lon_t"]):
        total = 0.0
        for dy, dx in offsets:
            v = cond_own.get((cond, y + dy, x + dx))
            if v is not None:
                total += v
        nbr_cond.append(total)
    frame["nbr_cond_crashes"] = nbr_cond

    frame["is_wet"] = (frame["weather_group"] == "wet").astype(int)
    frame["is_snow"] = (frame["weather_group"] == "snow_ice").astype(int)
    frame["is_low_vis"] = (frame["weather_group"] == "low_visibility").astype(int)
    frame["is_dark"] = (frame["light_group"] == "dark").astype(int)
    frame["national_est_crashes"] = frame["national_est_crashes"].astype(float)
    frame["national_serious_fatal_pct"] = frame["national_serious_fatal_pct"].astype(float)
    frame["condition_id"] = frame["condition_id"].astype(int)

    # Rates per year, so the two-year window and the one-year target are on the same scale.
    for col in ("hist_crashes", "hist_fatalities", "hist_cond_crashes",
                "hist_cond_fatalities", "nbr_crashes", "nbr_cond_crashes"):
        frame[col] = frame[col] / HISTORY_YEARS

    # 1 degree blocks: neighbouring cells stay on the same side of the split.
    frame["block"] = (frame["lat_t"] // 10).astype(str) + "_" + (frame["lon_t"] // 10).astype(str)
    return frame


def split_blocks(frame: pd.DataFrame) -> np.ndarray:
    blocks = np.sort(frame["block"].unique())
    rng = np.random.default_rng(RANDOM_SEED)
    held = set(rng.choice(blocks, size=max(1, int(len(blocks) * TEST_BLOCK_FRACTION)), replace=False))
    log(f"  {len(blocks)} one-degree blocks, {len(held)} held out")
    return frame["block"].isin(held).to_numpy()


def top_decile_capture(y_true: np.ndarray, score: np.ndarray) -> float:
    """Share of the target year's crashes that fall in the top 10% of the ranking."""
    if y_true.sum() == 0:
        return float("nan")
    cut = max(1, int(len(score) * 0.10))
    top = np.argsort(-score, kind="stable")[:cut]
    return float(y_true[top].sum() / y_true.sum())


def evaluate(name: str, y: np.ndarray, pred: np.ndarray) -> dict:
    safe = np.clip(pred, 1e-9, None)
    return {
        "model": name,
        "poisson_deviance": mean_poisson_deviance(y, safe),
        "mae": mean_absolute_error(y, pred),
        "spearman": spearmanr(pred, y).statistic,
        "top_decile_capture": top_decile_capture(y, pred),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--dry-run", action="store_true", help="train and evaluate but write nothing")
    ap.add_argument("--no-weather", action="store_true", help="skip the DailyWeather features")
    args = ap.parse_args()

    conn = connect()
    try:
        frame = build_frame(conn, with_weather=not args.no_weather)
        log(f"\n{len(frame):,} (cell, condition) rows; "
            f"{int(frame['target_crashes'].sum()):,} crashes in {TARGET_YEAR}")

        test_mask = split_blocks(frame)
        X = frame[FEATURES].to_numpy(dtype=float)
        y = frame["target_crashes"].to_numpy(dtype=float)

        log("\nTraining HistGradientBoostingRegressor (Poisson loss) ...")
        t0 = time.time()
        model = HistGradientBoostingRegressor(
            loss="poisson",
            max_iter=400,
            learning_rate=0.06,
            max_leaf_nodes=31,
            min_samples_leaf=40,
            l2_regularization=1.0,
            # condition_id is a label, not a quantity: 8 is not "more" than 1.
            categorical_features=[FEATURES.index("condition_id")],
            early_stopping=True,
            validation_fraction=0.15,
            random_state=RANDOM_SEED,
        )
        model.fit(X[~test_mask], y[~test_mask])
        log(f"  done in {time.time() - t0:.0f}s, {model.n_iter_} boosting rounds")

        # How well does it do on blocks it never saw, in a year it never saw?
        y_test = y[test_mask]
        pred_test = np.clip(model.predict(X[test_mask]), 0, None)
        naive = frame.loc[test_mask, "hist_cond_crashes"].to_numpy(dtype=float)
        cell_only = frame.loc[test_mask, "hist_crashes"].to_numpy(dtype=float)

        rows = [
            evaluate("ML model", y_test, pred_test),
            evaluate("baseline: this cell+condition's own history", y_test, naive),
            evaluate("baseline: the cell's history, any condition", y_test, cell_only),
        ]
        log(f"\nHeld-out blocks, predicting {TARGET_YEAR} ({len(y_test):,} rows, "
            f"{int(y_test.sum()):,} crashes)")
        log(f"{'model':<46}{'deviance':>10}{'MAE':>9}{'spearman':>10}{'top10%':>9}")
        for r in rows:
            log(f"{r['model']:<46}{r['poisson_deviance']:>10.4f}{r['mae']:>9.4f}"
                f"{r['spearman']:>10.3f}{r['top_decile_capture']:>9.1%}")

        log("\nMost useful features (permutation importance on the held-out blocks):")
        from sklearn.inspection import permutation_importance
        sample = np.flatnonzero(test_mask)
        rng = np.random.default_rng(RANDOM_SEED)
        if len(sample) > 40000:
            sample = rng.choice(sample, 40000, replace=False)
        imp = permutation_importance(model, X[sample], y[sample], n_repeats=3,
                                     random_state=RANDOM_SEED, scoring="neg_mean_poisson_deviance")
        order = np.argsort(-imp.importances_mean)[:10]
        for i in order:
            log(f"  {FEATURES[i]:<32}{imp.importances_mean[i]:+.4f}")

        # Refit on everything for the predictions that get stored.
        log("\nRefitting on all blocks for the stored predictions ...")
        model.fit(X, y)
        rate = np.clip(model.predict(X), 0, None)
        frame["predicted_rate"] = rate

        log(f"\nPredicted crashes per year: max {rate.max():.3f}, mean {rate.mean():.4f}, "
            f"median {np.median(rate):.4f}, 99th pct {np.percentile(rate, 99):.3f}")

        log("\nCalibrating onto the Stage 2 score scale ...")
        view = read(conn, "SELECT cell_id, condition_id, risk_score FROM CellRiskCurrent")
        view["risk_score"] = view["risk_score"].astype(float)
        merged = frame[["cell_id", "condition_id"]].merge(view, on=["cell_id", "condition_id"],
                                                          how="left")
        view_score = merged["risk_score"].fillna(0.0).to_numpy()
        k, alpha = fit_calibration(rate, view_score)
        score = 100 * (1 - np.exp(-((rate / k) ** alpha)))
        log(f"  score = 100 * (1 - exp(-(rate / {k:.4f}) ** {alpha:.4f}))")

        log(f"\n{'percentile':<12}{'Stage 2 view':>14}{'ML model':>12}")
        for q in (50, 75, 90, 95, 99, 99.9):
            log(f"  {q:<10}{np.percentile(view_score, q):>14.1f}{np.percentile(score, q):>12.1f}")
        bv, bm = bands(view_score), bands(score)
        log(f"\n{'band':<12}{'Stage 2 view':>14}{'ML model':>12}")
        for key in ("low", "moderate", "high", "very_high"):
            log(f"  {key:<10}{bv[key]:>14,}{bm[key]:>12,}")

        if args.dry_run:
            log("\n--dry-run: nothing written.")
            return 0

        log(f"\nWriting {len(frame):,} predictions to CellRiskML ...")
        with conn.cursor() as cur:
            cur.execute(CREATE_TABLE_SQL)
            cur.execute(CREATE_CALIBRATION_SQL)
            cur.execute("DELETE FROM CellRiskML")
            data = [
                (c, int(p), float(round(r, 5)), MODEL_VERSION)
                for c, p, r in zip(frame["cell_id"], frame["condition_id"], frame["predicted_rate"])
            ]
            for i in range(0, len(data), 5000):
                cur.executemany(
                    "INSERT INTO CellRiskML (cell_id, condition_id, predicted_rate, model_version, "
                    "computed_at) VALUES (%s, %s, %s, %s, NOW())",
                    data[i:i + 5000],
                )
            cur.execute(
                "REPLACE INTO RiskModelCalibration (model_version, scale_k, shape_alpha, trained_at) "
                "VALUES (%s, %s, %s, NOW())",
                (MODEL_VERSION, round(k, 6), round(alpha, 6)),
            )
        conn.commit()
        log("Done. Set RISK_MODEL=ml in backend/.env to serve these scores.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
