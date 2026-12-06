"""Risk scoring. Use get_risk_model() everywhere; never query scores directly."""
from __future__ import annotations

from flask import current_app

from .base import CellScore, RiskModel, RouteRisk, risk_level
from .ml import MLRiskModel, ModelBundleError
from .placeholder import Stage2ViewRiskModel

_MODELS = {
    "stage2_view": Stage2ViewRiskModel,
    "ml": MLRiskModel,
}


def get_risk_model() -> RiskModel:
    """The model named by RISK_MODEL. `auto` (the default) uses the ML model when its files and LightGBM
    are available, and otherwise falls back to the Stage 2 placeholder with a warning in the log."""
    name = current_app.config.get("RISK_MODEL", "auto")
    ext = current_app.extensions.setdefault("risk_models", {})
    if name not in ext:
        if name == "auto":
            try:
                ext[name] = MLRiskModel()
            except ModelBundleError as exc:
                current_app.logger.warning("ML risk model unavailable (%s); using the Stage 2 placeholder", exc)
                ext[name] = Stage2ViewRiskModel()
        elif name in _MODELS:
            ext[name] = _MODELS[name]()
        else:
            raise RuntimeError(f"Unknown RISK_MODEL {name!r}; choose auto or one of {sorted(_MODELS)}")
    return ext[name]


__all__ = ["CellScore", "RiskModel", "RouteRisk", "get_risk_model", "risk_level"]
