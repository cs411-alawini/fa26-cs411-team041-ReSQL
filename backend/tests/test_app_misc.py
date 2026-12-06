"""CLI commands, frontend serving, risk-model selection and error handling."""
from __future__ import annotations

import pytest

from app import create_app
from app.risk import get_risk_model
from app.risk.ml import MLRiskModel
from tests.helpers import execute, scalar


def test_cli_create_admin_and_jobs(app, db):
    runner = app.test_cli_runner()
    result = runner.invoke(args=["create-admin", "--email", "Boss@Example.com", "--password", "password123"])
    assert result.exit_code == 0 and "admin" in result.output
    assert scalar(db, "SELECT role FROM AppUser WHERE email = 'boss@example.com'") == "admin"
    result = runner.invoke(args=["refresh-cell-counts"])
    assert result.exit_code == 0 and "CellRiskScore rows" in result.output
    assert scalar(db, "SELECT SUM(crash_count) FROM CellRiskScore") == 5      # the unknown-condition crash is excluded
    result = runner.invoke(args=["run-alerts"])
    assert result.exit_code == 0 and "checked 0 subscriptions" in result.output


def test_cli_init_db_refuses_remote_hosts(app):
    app.config["DB_HOST"] = "10.1.2.3"
    result = app.test_cli_runner().invoke(args=["init-db"])
    assert result.exit_code != 0 and "Refusing" in result.output


def test_serves_built_frontend(app, tmp_path):
    (tmp_path / "index.html").write_text("<html>app</html>")
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets" / "main.js").write_text("console.log(1)")
    spa = create_app({**app.config, "FRONTEND_DIST": str(tmp_path)})
    c = spa.test_client()
    assert c.get("/").data == b"<html>app</html>"
    assert c.get("/saved-routes").data == b"<html>app</html>"          # client-side route
    assert c.get("/assets/main.js").data == b"console.log(1)"
    assert c.get("/api/nope").status_code == 404                       # the API is unaffected


def test_risk_model_selection(app):
    with app.app_context():
        assert get_risk_model().name == "stage2_view"
        app.config["RISK_MODEL"] = "ml"
        model = get_risk_model()
        assert isinstance(model, MLRiskModel) and model.is_placeholder is False
        app.config["RISK_MODEL"] = "magic"
        with pytest.raises(RuntimeError):
            get_risk_model()


def test_ml_model_says_so_when_it_has_not_been_trained(app, db):
    """An untrained database should explain itself, not score everything zero."""
    execute(db, "DELETE FROM RiskModelCalibration")
    app.config["RISK_MODEL"] = "ml"
    with app.app_context():
        with pytest.raises(RuntimeError, match="has not been trained"):
            get_risk_model().score_cells(["401_-883"], 1)


def _train_a_fake_model(db, rate: float) -> None:
    """Stand in for scripts/train_risk_model.py: one curve and one predicted rate.

    scale_k = 2 and shape_alpha = 1 make the arithmetic checkable by hand:
    score = 100 * (1 - exp(-rate / 2)).
    """
    execute(db, "DELETE FROM RiskModelCalibration")
    execute(db, "DELETE FROM CellRiskML")
    execute(db, "INSERT INTO RiskModelCalibration (model_version, scale_k, shape_alpha, trained_at)"
                " VALUES ('test-model', 2.0, 1.0, NOW())")
    execute(db, "INSERT INTO CellRiskML (cell_id, condition_id, predicted_rate, model_version,"
                " computed_at) VALUES ('401_-883', 1, %s, 'test-model', NOW())", (rate,))


def test_ml_model_scores_from_its_stored_predictions(app, db):
    _train_a_fake_model(db, rate=2.0)
    app.config["RISK_MODEL"] = "ml"
    with app.app_context():
        scores = get_risk_model().score_cells(["401_-883", "401_-884"], 1)
    # 100 * (1 - exp(-2/2)) = 63.21
    assert scores["401_-883"].score == pytest.approx(63.21, abs=0.01)
    assert scores["401_-883"].level == "high"
    # The cell the model has no prediction for is left out, which the base class reads as zero.
    assert "401_-884" not in scores
    execute(db, "DELETE FROM CellRiskML")
    execute(db, "DELETE FROM RiskModelCalibration")


def test_ml_model_counts_recent_reports(app, db, api):
    """A fresh community report should push a cell's score up without retraining."""
    _train_a_fake_model(db, rate=2.0)
    app.config["RISK_MODEL"] = "ml"
    with app.app_context():
        before = get_risk_model().score_cells(["401_-883"], 1)["401_-883"]

    user = api.register(email="reporter@example.com")
    r = api.call("POST", "/api/reports", user=user,
                 json={"lat": 40.11, "lon": -88.21, "reason": "black ice on the ramp"})
    assert r.status_code == 201, r.get_json()

    with app.app_context():
        after = get_risk_model().score_cells(["401_-883"], 1)["401_-883"]
    # rate 2.0 + 0.5 per report -> 100 * (1 - exp(-2.5/2)) = 71.35
    assert after.recent_reports == 1
    assert after.score == pytest.approx(71.35, abs=0.01)
    assert after.score > before.score
    execute(db, "DELETE FROM CellRiskML")
    execute(db, "DELETE FROM RiskModelCalibration")


def test_database_down_returns_503(app):
    app.config["DB_PORT"] = 1          # nothing listens there
    r = app.test_client().get("/api/lookups")
    assert r.status_code == 503 and r.get_json()["error"]["code"] == "database_unavailable"
    h = app.test_client().get("/api/health")
    assert h.status_code == 503 and h.get_json()["database"] == "unavailable"


def test_method_not_allowed_is_json(client):
    r = client.delete("/api/lookups")
    assert r.status_code == 405 and "error" in r.get_json()


def test_cli_explains_an_unreachable_database(app):
    from app import create_app

    broken = create_app({**app.config, "DB_HOST": "127.0.0.1", "DB_PORT": 1, "DB_UNIX_SOCKET": None})
    result = broken.test_cli_runner().invoke(args=["create-admin", "--email", "a@b.c", "--password", "x" * 10])
    assert result.exit_code == 1
    assert "Can't reach MySQL at 127.0.0.1:1" in result.output and "Cloud SQL Auth Proxy" in result.output
    assert "Traceback" not in result.output


def test_cli_explains_wrong_credentials(app):
    from app import create_app

    broken = create_app({**app.config, "DB_PASSWORD": "definitely-wrong"})
    result = broken.test_cli_runner().invoke(args=["run-alerts"])
    assert result.exit_code == 1
    assert "rejected DB_USER/DB_PASSWORD" in result.output
