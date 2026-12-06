"""Feature rows for the ML risk model, shared by training (ml/risk_model.ipynb) and the backend (ml.py).

Plain NumPy and no Flask imports, so the notebook can load this file directly. Training and the app build
their model inputs with this one function, so they cannot drift apart.

A row describes one grid cell, one year of that cell's crash history, and the condition being scored:
  period  0 = daylight, 1 = dark (the police-reported light condition)
  wbin    0 = dry day, 1 = wet day (1 mm or more of rain), 2 = snow/ice day, from the cell's weather station
"""
from __future__ import annotations

import numpy as np

# Per-cell values that do not depend on the year.
STATIC_COLS = ["lat", "lon", "station_km", "wet_share", "snow_share"]

# One year of a cell's history: crash counts, the weather-day exposure that year, the crash mix, and
# the neighbouring cells (r1 = the 8 cells around it, r2 = the 16 cells around those).
HIST_COLS = [
    "h_n", "h_fat", "h_p0", "h_p1", "h_b0", "h_b1", "h_b2", "days0", "days1", "days2",
    "h_rural", "h_freeway", "h_local", "h_speeding", "h_moto", "h_truck", "h_ped",
    "r1_h_n", "r1_h_p0", "r1_h_p1", "r1_h_b1", "r1_h_b2", "r2_h_n",
]

# Values picked out for the condition being scored.
DERIVED_COLS = ["h_same_p", "r1_same_p", "h_same_b", "h_rate_b", "r1_same_b"]

FEATURES = ["period", "wbin", *STATIC_COLS, *HIST_COLS, *DERIVED_COLS]

_H = {name: i for i, name in enumerate(HIST_COLS)}


def feature_rows(static, hist, period, wbin) -> np.ndarray:
    """Model inputs, one row per (cell, history year, condition), in FEATURES order.

    static: (m, len(STATIC_COLS)); hist: (m, len(HIST_COLS)); period and wbin: scalars or (m,) arrays.
    Missing values stay NaN; the model handles them.
    """
    s = np.asarray(static, dtype=float)
    h = np.asarray(hist, dtype=float)
    m = h.shape[0]
    p = np.broadcast_to(np.asarray(period, dtype=int), (m,))
    b = np.broadcast_to(np.asarray(wbin, dtype=int), (m,))
    col = lambda name: h[:, _H[name]]  # noqa: E731

    same_p = np.where(p == 0, col("h_p0"), col("h_p1"))
    r1_same_p = np.where(p == 0, col("r1_h_p0"), col("r1_h_p1"))
    same_b = np.choose(b, [col("h_b0"), col("h_b1"), col("h_b2")])
    days_b = np.choose(b, [col("days0"), col("days1"), col("days2")])
    with np.errstate(invalid="ignore", divide="ignore"):
        rate_b = np.where(days_b > 0, same_b / np.where(days_b > 0, days_b, 1.0), np.nan)
    r1_dry = col("r1_h_n") - col("r1_h_b1") - col("r1_h_b2")
    r1_same_b = np.choose(b, [r1_dry, col("r1_h_b1"), col("r1_h_b2")])

    return np.column_stack([p, b, s, h, same_p, r1_same_p, same_b, rate_b, r1_same_b]).astype(float)


def base_score(rate, log_lo: float, log_hi: float) -> np.ndarray:
    """Map a predicted fatal-crash rate (per day, per light period) onto 0-100 on a log scale."""
    r = np.maximum(np.asarray(rate, dtype=float), 1e-12)
    return 100.0 * np.clip((np.log(r) - log_lo) / (log_hi - log_lo), 0.0, 1.0)


def with_reports(score, recent_reports, weight: float) -> np.ndarray:
    """Add recent community reports the way the Stage 2 view does: each report pushes the score toward 100."""
    s = np.asarray(score, dtype=float)
    return 100.0 * (1.0 - (1.0 - s / 100.0) * np.exp(-weight * np.asarray(recent_reports, dtype=float)))
