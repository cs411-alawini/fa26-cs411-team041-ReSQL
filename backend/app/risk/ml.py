"""The ML risk model (RISK_MODEL=ml, or the default `auto` when its files are present).

Trained in ml/risk_model.ipynb: LightGBM predicts the expected number of fatal crashes per day in each
0.1-degree grid cell, for daylight or dark hours, on dry, wet or snow/ice days, from three years of each
cell's crash history, its neighbours, its road and crash mix, and its weather-station climate.

The notebook writes the bundle in backend/app/risk/model/ (or the folder in RISK_MODEL_PATH):
  model.txt.gz   the LightGBM model
  features.npz   each cell's inputs (static values and three years of history)
  metadata.json  feature order, condition mapping, fog factor, score anchors, report weight, metrics
  golden.json    reference scores; tests/test_ml_model.py checks the backend reproduces them

Model inputs are built by ml_features.feature_rows(), the same code the notebook trains with. Cells outside
the model's grid (no fatal crash within about 10 km in 2022-2024) score 0 apart from community reports.
"""
from __future__ import annotations

import gzip
import json
import os
import threading
from pathlib import Path

import numpy as np

from ..db import placeholders, query
from . import ml_features as mf
from .base import CellScore, RiskModel

DEFAULT_DIR = Path(__file__).resolve().parent / "model"
_CHUNK = 500

# Same rule as the Stage 2 view: not removed, from the last 30 days, and not voted down.
_REPORTS_SQL = """
SELECT rc.cell_id, COUNT(*) AS n
FROM ReportCell rc
JOIN CrashReport cr ON cr.report_id = rc.report_id
WHERE rc.cell_id IN ({ph})
  AND cr.status <> 'removed'
  AND cr.reported_at >= NOW() - INTERVAL 30 DAY
  AND (SELECT COALESCE(SUM(v.vote), 0) FROM ReportVote v WHERE v.report_id = cr.report_id) >= 0
GROUP BY rc.cell_id
"""


class ModelBundleError(RuntimeError):
    """The model files are missing, unreadable, or do not match ml_features.py."""


class MLRiskModel(RiskModel):
    name = "ml"
    is_placeholder = False

    def __init__(self, model_dir: str | os.PathLike | None = None) -> None:
        folder = Path(model_dir or os.environ.get("RISK_MODEL_PATH") or DEFAULT_DIR)
        try:
            import lightgbm
        except ImportError as exc:
            raise ModelBundleError("RISK_MODEL=ml needs LightGBM: run pip install -r requirements.txt") from exc
        try:
            meta = json.loads((folder / "metadata.json").read_text(encoding="utf-8"))
            with gzip.open(folder / "model.txt.gz", "rt", encoding="utf-8") as fh:
                booster = lightgbm.Booster(model_str=fh.read())
            with np.load(folder / "features.npz") as z:
                iy, ix = z["iy"].astype(int), z["ix"].astype(int)
                static, hist = z["static"].astype(float), z["hist"].astype(float)
        except FileNotFoundError as exc:
            raise ModelBundleError(f"No ML model in {folder}. Run ml/risk_model.ipynb, "
                                   "or set RISK_MODEL=stage2_view to use the placeholder.") from exc
        if meta.get("features") != mf.FEATURES or booster.feature_name() != mf.FEATURES:
            raise ModelBundleError("The model bundle was built with different features than ml_features.py; "
                                   "rerun ml/risk_model.ipynb.")
        self.folder = folder
        self.meta = meta
        self.version = meta.get("version", "")
        self.label = meta.get("name", "ML model")
        self._booster = booster
        self._index = {f"{a}_{b}": i for i, (a, b) in enumerate(zip(iy.tolist(), ix.tolist()))}
        self._static, self._hist = static, hist
        self._years = hist.shape[1]
        self._score = meta["score"]
        self._cache: dict[tuple[str, str], dict[str, float]] = {}
        self._profiles: dict[int, tuple[str, str]] | None = None
        self._lock = threading.Lock()

    # -- model only (no database) -------------------------------------------------------------
    def knows(self, cell_id: str) -> bool:
        return cell_id in self._index

    def rates(self, cell_ids: list[str], weather_group: str, light_group: str) -> dict[str, float]:
        """Predicted fatal crashes per day for the cells in the model's grid, under one condition."""
        known = [c for c in dict.fromkeys(cell_ids) if c in self._index]
        if not known:
            return {}
        try:
            period = self.meta["light_period"][light_group]
            wbin = self.meta["weather_bin"][weather_group]
        except KeyError:
            raise ValueError(f"The model has no condition {weather_group}/{light_group}") from None
        rows = np.array([self._index[c] for c in known])
        n, ny = len(rows), self._years
        X = mf.feature_rows(np.repeat(self._static[rows], ny, axis=0), self._hist[rows].reshape(n * ny, -1), period, wbin)
        rate = np.exp(self._booster.predict(X, raw_score=True)).reshape(n, ny).mean(axis=1)
        if weather_group == "low_visibility":
            rate = rate * self.meta["fog_factor"][light_group]
        return dict(zip(known, rate.tolist()))

    def base_scores(self, cell_ids: list[str], weather_group: str, light_group: str) -> dict[str, float]:
        """0-100 scores from the model alone (no community reports), cached per condition."""
        cache = self._cache.setdefault((weather_group, light_group), {})
        missing = [c for c in dict.fromkeys(cell_ids) if c in self._index and c not in cache]
        if missing:
            rates = self.rates(missing, weather_group, light_group)
            scores = mf.base_score(list(rates.values()), self._score["log_rate_lo"], self._score["log_rate_hi"])
            with self._lock:
                cache.update(zip(rates.keys(), scores.tolist()))
        return {c: cache[c] for c in cell_ids if c in cache}

    # -- the RiskModel interface ----------------------------------------------------------------
    def _condition(self, condition_id: int) -> tuple[str, str]:
        if self._profiles is None or condition_id not in self._profiles:
            rows = query("SELECT condition_id, weather_group, light_group FROM ConditionProfile")
            self._profiles = {int(r["condition_id"]): (r["weather_group"], r["light_group"]) for r in rows}
        if condition_id not in self._profiles:
            raise ValueError(f"Unknown condition profile {condition_id}")
        return self._profiles[condition_id]

    def score_cells(self, cell_ids: list[str], condition_id: int) -> dict[str, CellScore]:
        weather_group, light_group = self._condition(condition_id)
        unique = list(dict.fromkeys(cell_ids))
        base = self.base_scores(unique, weather_group, light_group)
        counts: dict[str, dict] = {}
        reports: dict[str, int] = {}
        for i in range(0, len(unique), _CHUNK):
            chunk = unique[i:i + _CHUNK]
            for r in query("SELECT cell_id, crash_count, fatality_count FROM CellRiskScore "
                           f"WHERE condition_id = %s AND cell_id IN ({placeholders(len(chunk))})", (condition_id, *chunk)):
                counts[r["cell_id"]] = r
            for r in query(_REPORTS_SQL.format(ph=placeholders(len(chunk))), tuple(chunk)):
                reports[r["cell_id"]] = int(r["n"])
        out: dict[str, CellScore] = {}
        weight = self._score["report_weight"]
        for cell in unique:
            b, n_reports = base.get(cell), reports.get(cell, 0)
            if b is None and n_reports == 0:
                continue  # outside the model's grid and nothing reported: treated as 0
            score = float(mf.with_reports(b or 0.0, n_reports, weight))
            c = counts.get(cell, {})
            out[cell] = CellScore(cell_id=cell, score=round(score, 2), crash_count=int(c.get("crash_count") or 0),
                                  fatality_count=int(c.get("fatality_count") or 0), recent_reports=n_reports)
        return out

    def info(self) -> dict:
        return {**super().info(), "label": self.label, "version": self.version}
