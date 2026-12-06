"""The ML risk model: the bundle in app/risk/model/ and how the backend scores with it."""
import json
import math

import numpy as np
import pytest

from app.risk import get_risk_model, ml_features as mf
from app.risk.ml import DEFAULT_DIR, MLRiskModel, ModelBundleError
from app.risk.placeholder import Stage2ViewRiskModel

pytest.importorskip("lightgbm")
GOLDEN = json.loads((DEFAULT_DIR / "golden.json").read_text(encoding="utf-8"))
WEATHER = ("dry", "wet", "snow_ice", "low_visibility")
LIGHT = ("day", "dark")


@pytest.fixture(scope="module")
def model():
    return MLRiskModel()


def test_bundle_matches_the_shared_feature_code(model):
    assert model.meta["features"] == mf.FEATURES
    assert model.meta["weather_bin"] == {"dry": 0, "wet": 1, "snow_ice": 2, "low_visibility": 0}
    assert model.meta["light_period"] == {"day": 0, "dark": 1}
    assert model.meta["score"]["log_rate_lo"] < model.meta["score"]["log_rate_hi"]


def test_backend_reproduces_the_notebook_scores(model):
    """golden.json was computed in ml/risk_model.ipynb; the app must give the same numbers."""
    assert len(GOLDEN) >= 100
    for g in GOLDEN:
        cell = g["cell_id"]
        assert model.rates([cell], g["weather_group"], g["light_group"])[cell] == pytest.approx(g["rate"], rel=1e-6)
        assert model.base_scores([cell], g["weather_group"], g["light_group"])[cell] == pytest.approx(g["base_score"], abs=1e-6)


def test_scores_stay_in_range_and_separate_places(model):
    cells = sorted({g["cell_id"] for g in GOLDEN})
    by_condition = {(w, l): model.base_scores(cells, w, l) for w in WEATHER for l in LIGHT}
    for scores in by_condition.values():
        assert len(scores) == len(cells)
        assert all(0.0 <= s <= 100.0 for s in scores.values())
    dry_day = np.array(list(by_condition[("dry", "day")].values()))
    assert dry_day.max() - dry_day.min() > 50
    # fog has no station data: it is a dry day scaled by how much deadlier fog crashes are
    for cell in cells:
        for light in LIGHT:
            assert by_condition[("low_visibility", light)][cell] >= by_condition[("dry", light)][cell]


def test_cells_outside_the_grid_are_not_scored(model):
    assert not model.knows("900_900")
    assert model.base_scores(["900_900"], "dry", "day") == {}
    with pytest.raises(ValueError):
        model.rates([GOLDEN[0]["cell_id"]], "hail", "day")


def test_feature_rows_pick_the_columns_for_the_condition():
    h = np.zeros((1, len(mf.HIST_COLS)))
    values = {"h_n": 8, "h_p0": 3, "h_p1": 5, "h_b0": 6, "h_b1": 2, "h_b2": 0, "days0": 200, "days1": 100, "days2": 0,
              "r1_h_n": 10, "r1_h_b1": 3, "r1_h_b2": 1, "r1_h_p0": 4, "r1_h_p1": 6}
    for k, v in values.items():
        h[0, mf.HIST_COLS.index(k)] = v
    col = {name: i for i, name in enumerate(mf.FEATURES)}

    wet_dark = mf.feature_rows(np.zeros((1, len(mf.STATIC_COLS))), h, period=1, wbin=1)[0]
    assert wet_dark.shape == (len(mf.FEATURES),)
    assert (wet_dark[col["period"]], wet_dark[col["wbin"]]) == (1, 1)
    assert wet_dark[col["h_same_p"]] == 5 and wet_dark[col["r1_same_p"]] == 6
    assert wet_dark[col["h_same_b"]] == 2 and wet_dark[col["h_rate_b"]] == pytest.approx(0.02)
    assert wet_dark[col["r1_same_b"]] == 3

    snow_day = mf.feature_rows(np.zeros((1, len(mf.STATIC_COLS))), h, period=0, wbin=2)[0]
    assert snow_day[col["h_same_p"]] == 3 and math.isnan(snow_day[col["h_rate_b"]])  # no snow days that year
    assert snow_day[col["r1_same_b"]] == 1

    dry = mf.feature_rows(np.zeros((1, len(mf.STATIC_COLS))), h, period=0, wbin=0)[0]
    assert dry[col["r1_same_b"]] == 10 - 3 - 1


def test_reports_combine_like_the_stage2_view():
    assert mf.with_reports(0.0, 3, 0.25) == pytest.approx(100 * (1 - math.exp(-0.75)))
    assert mf.with_reports(40.0, 0, 0.25) == pytest.approx(40.0)
    assert mf.with_reports(100.0, 5, 0.25) == pytest.approx(100.0)
    assert mf.base_score(1e-30, -5.0, -1.0) == 0.0 and mf.base_score(1.0, -5.0, -1.0) == 100.0


def _condition_id(db, weather, light):
    with db.cursor() as cur:
        cur.execute("SELECT condition_id FROM ConditionProfile WHERE weather_group = %s AND light_group = %s", (weather, light))
        return cur.fetchone()["condition_id"]


def test_api_reports_the_ml_model(app, client):
    app.config["RISK_MODEL"] = "ml"
    info = client.get("/api/health").get_json()["risk_model"]
    assert info["name"] == "ml" and info["placeholder"] is False
    assert info["label"] and info["version"]


def test_community_reports_raise_ml_scores(app, api, db):
    app.config["RISK_MODEL"] = "ml"
    golden = next(g for g in GOLDEN if g["weather_group"] == "dry" and g["light_group"] == "day" and 5 < g["base_score"] < 60)
    cell, cid = golden["cell_id"], _condition_id(db, "dry", "day")
    iy, ix = (int(v) for v in cell.split("_"))
    with app.app_context():
        assert get_risk_model().score_cell(cell, cid).score == pytest.approx(round(golden["base_score"], 2))

    user = api.register()
    r = api.call("POST", "/api/reports", user, json={"lat": (iy + 0.5) / 10, "lon": (ix + 0.5) / 10, "reason": "Pile-up"})
    assert r.status_code == 201
    with app.app_context():
        after = get_risk_model().score_cell(cell, cid)
    assert after.recent_reports == 1
    assert after.score == pytest.approx(round(float(mf.with_reports(golden["base_score"], 1, 0.25)), 2))

    # a cell the model does not cover scores from reports alone
    r = api.call("POST", "/api/reports", user, json={"lat": 89.95, "lon": 179.95, "reason": "Somewhere remote"})
    assert r.status_code == 201
    with app.app_context():
        remote = get_risk_model().score_cell("899_1799", cid)
    assert remote.recent_reports == 1 and remote.score == pytest.approx(round(float(mf.with_reports(0, 1, 0.25)), 2))


def test_auto_falls_back_to_the_placeholder_without_a_bundle(app, tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("RISK_MODEL_PATH", str(tmp_path))
    app.config["RISK_MODEL"] = "auto"
    with app.app_context():
        assert isinstance(get_risk_model(), Stage2ViewRiskModel)
    assert "ML risk model unavailable" in caplog.text
    with pytest.raises(ModelBundleError):
        MLRiskModel()


def test_auto_uses_the_ml_model_when_the_bundle_is_there(app):
    app.config["RISK_MODEL"] = "auto"
    with app.app_context():
        assert isinstance(get_risk_model(), MLRiskModel)
