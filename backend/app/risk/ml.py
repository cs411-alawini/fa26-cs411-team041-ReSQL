"""The ML risk model.

The model itself is trained offline by backend/scripts/train_risk_model.py, which stores one
predicted crash rate per (grid cell, condition) in CellRiskML and the curve that puts that rate
on the 0-100 scale in RiskModelCalibration. Serving a score is therefore an indexed lookup, not
an inference call: the API needs no scikit-learn, and a route crossing a hundred cells costs one
query.

    score = 100 * (1 - exp(-((rate + 0.5 * recent_reports) / K) ** alpha))

`rate` is the crashes per year the model expects in that cell under that condition. Community
reports from the last 30 days are added live, in the same crash-equivalent units the Stage 2
view uses, so a cell can still get riskier between training runs and the subscription alerts
keep working. K and alpha come from the calibration row; they were fitted so this model's score
distribution matches the Stage 2 view's, which is what the UI's bands are built around.
"""
from __future__ import annotations

import math

from ..db import placeholders, query
from .base import CellScore, RiskModel

_CHUNK = 500

# Reports count towards a cell's score for 30 days, unless they were removed by a moderator or
# voted below zero. Same rule as CellRiskCurrent in database/views.sql.
_RECENT_REPORTS_SQL = """
SELECT rc.cell_id, COUNT(*) AS recent_reports
FROM ReportCell rc
JOIN CrashReport cr ON cr.report_id = rc.report_id
WHERE cr.status <> 'removed'
  AND cr.reported_at >= NOW() - INTERVAL 30 DAY
  AND (SELECT COALESCE(SUM(v.vote), 0) FROM ReportVote v WHERE v.report_id = cr.report_id) >= 0
  AND rc.cell_id IN ({cells})
GROUP BY rc.cell_id
"""

_RATES_SQL = """
SELECT m.cell_id,
       m.predicted_rate,
       COALESCE(s.crash_count, 0)    AS crash_count,
       COALESCE(s.fatality_count, 0) AS fatality_count
FROM CellRiskML m
LEFT JOIN CellRiskScore s ON s.cell_id = m.cell_id AND s.condition_id = m.condition_id
WHERE m.condition_id = %s AND m.cell_id IN ({cells})
"""

_REPORT_WEIGHT = 0.5


class MLRiskModel(RiskModel):
    name = "ml"
    is_placeholder = False

    def __init__(self) -> None:
        self._calibration: tuple[float, float] | None = None

    def _load_calibration(self) -> tuple[float, float]:
        """K and alpha from the most recently trained model."""
        if self._calibration is None:
            row = query(
                "SELECT scale_k, shape_alpha, model_version FROM RiskModelCalibration "
                "ORDER BY trained_at DESC LIMIT 1"
            )
            if not row:
                raise RuntimeError(
                    "No row in RiskModelCalibration: the ML model has not been trained against "
                    "this database. Run `python scripts/train_risk_model.py` from backend, or "
                    "set RISK_MODEL=stage2_view."
                )
            k = float(row[0]["scale_k"])
            alpha = float(row[0]["shape_alpha"])
            if k <= 0 or alpha <= 0:
                raise RuntimeError(f"RiskModelCalibration holds an unusable curve: K={k}, alpha={alpha}")
            self._calibration = (k, alpha)
        return self._calibration

    def _score(self, rate: float, recent_reports: int, k: float, alpha: float) -> float:
        total = rate + _REPORT_WEIGHT * recent_reports
        if total <= 0:
            return 0.0
        return round(min(100.0, 100.0 * (1.0 - math.exp(-((total / k) ** alpha)))), 2)

    def score_cells(self, cell_ids: list[str], condition_id: int) -> dict[str, CellScore]:
        unique = list(dict.fromkeys(cell_ids))
        if not unique:
            return {}
        k, alpha = self._load_calibration()
        out: dict[str, CellScore] = {}
        for i in range(0, len(unique), _CHUNK):
            chunk = unique[i:i + _CHUNK]
            marks = placeholders(len(chunk))
            rates = query(_RATES_SQL.format(cells=marks), (condition_id, *chunk))
            reports = query(_RECENT_REPORTS_SQL.format(cells=marks), tuple(chunk))
            recent = {r["cell_id"]: int(r["recent_reports"]) for r in reports}

            seen = set()
            for r in rates:
                cell_id = r["cell_id"]
                seen.add(cell_id)
                n = recent.get(cell_id, 0)
                out[cell_id] = CellScore(
                    cell_id=cell_id,
                    score=self._score(float(r["predicted_rate"]), n, k, alpha),
                    crash_count=int(r["crash_count"]),
                    fatality_count=int(r["fatality_count"]),
                    recent_reports=n,
                )
            # A cell added after the last training run has no prediction, but reports filed in
            # it still count; without this it would silently score 0.
            for cell_id, n in recent.items():
                if cell_id not in seen:
                    out[cell_id] = CellScore(
                        cell_id=cell_id,
                        score=self._score(0.0, n, k, alpha),
                        recent_reports=n,
                    )
        return out
