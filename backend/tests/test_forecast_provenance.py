"""Audit M-01: forecasts from a model trained on synthetic (demo) data are hidden the same way
everywhere: Forecasting API and its live MAE, dashboard summary, reports, AI analyst, Kindle."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from app.ai.tools import ToolExecutor
from app.db.models import DailyEnergy, DataSource, Forecast, ModelVersion, Plant, ReportKind
from app.ml.provenance import DEMO_MODEL_REASON, latest_real_forecast, trained_on_synthetic
from app.services import analytics as an
from app.services import kindle_explore as ke
from app.services import kindle_render as kr
from app.services.reports import build_report


def test_trained_on_synthetic():
    assert trained_on_synthetic(["sems_api", "synthetic"])
    assert not trained_on_synthetic(["sems_api", "csv_import"])
    assert not trained_on_synthetic(None) and not trained_on_synthetic([])


@pytest.fixture()
def seeded(db, plant):
    """A real-data model and a demo-data model, each with forecasts; the demo ones are newer."""
    p = db.get(Plant, plant["id"])
    today = an.plant_today(p)
    real = ModelVersion(plant_id=p.id, algorithm="rf", version_tag="real", data_sources=["sems_api"])
    demo = ModelVersion(
        plant_id=p.id,
        algorithm="rf",
        version_tag="demo",
        data_sources=["sems_api", "synthetic"],
        is_active=True,
    )
    db.add_all([real, demo])
    db.flush()
    early = datetime.now(UTC) - timedelta(days=5)
    late = datetime.now(UTC) - timedelta(days=4)

    def fc(mv, target, kwh, issued, actual=None):
        return Forecast(
            plant_id=p.id,
            model_version_id=mv.id,
            target_date=target,
            issued_at=issued,
            horizon_days=1,
            predicted_kwh=kwh,
            weather_input_kind="forecast",
            actual_kwh=actual,
        )

    d_scored, d_demo_only = today - timedelta(days=3), today - timedelta(days=2)
    tomorrow, day_after = today + timedelta(days=1), today + timedelta(days=2)
    db.add_all(
        [
            fc(real, d_scored, 20.0, early, actual=21.0),
            fc(demo, d_scored, 5.0, late, actual=21.0),
            fc(demo, d_demo_only, 2.0, late, actual=19.0),
            fc(real, tomorrow, 15.0, early),
            fc(demo, tomorrow, 99.0, late),
            fc(demo, day_after, 98.0, late),
        ]
    )
    for d, v in ((d_scored, 21.0), (d_demo_only, 19.0)):
        db.add(
            DailyEnergy(plant_id=p.id, date=d, generation_kwh=v, source=DataSource.SEMS_API, is_complete=True)
        )
    db.commit()
    return p, today


def test_latest_real_forecast(db, seeded):
    p, today = seeded
    fc, reason = latest_real_forecast(db, p.id, today + timedelta(days=1))
    assert fc.predicted_kwh == 15.0 and reason is None
    assert latest_real_forecast(db, p.id, today + timedelta(days=2)) == (None, DEMO_MODEL_REASON)
    assert latest_real_forecast(db, p.id, today + timedelta(days=5)) == (None, None)


def test_forecasting_api_and_live_mae_leave_demo_forecasts_out(client, auth, seeded):
    p, today = seeded
    body = client.get(f"/api/plants/{p.id}/forecasts?days=30", headers=auth).json()
    by_date = {i["target_date"]: i for i in body["items"]}
    assert set(by_date) == {(today - timedelta(days=3)).isoformat(), (today + timedelta(days=1)).isoformat()}
    assert by_date[(today + timedelta(days=1)).isoformat()]["predicted_kwh"] == 15.0
    assert body["live_forecast_mae_kwh"] == 1.0 and body["scored_days"] == 1
    assert body["hidden_demo_forecasts"] == 4 and "demo data" in body["note"]


def test_ai_forecast_tool_matches_the_api(db, seeded):
    p, today = seeded
    out = ToolExecutor(db, p).tool_get_forecast()
    assert [u["predicted_kwh"] for u in out["upcoming"]] == [15.0]
    assert out["live_forecast_mae_kwh"] == 1.0 and out["scored_days"] == 1
    assert out["active_model"]["trained_on_demo_data"] is True


def test_dashboard_summary_and_reports_use_real_forecasts_only(db, seeded):
    p, today = seeded
    assert an.summary(db, p)["next_day_forecast"]["predicted_kwh"] == 15.0
    c = build_report(db, p, ReportKind.MONTHLY, anchor=today - timedelta(days=3))["content"]
    # the period holds today-3 (real + demo forecast); a demo-only day may or may not fall in it
    assert c["forecast_performance"]["scored_days"] == 1 and c["forecast_performance"]["mae_kwh"] == 1.0
    assert c["next_forecast"]["predicted_kwh"] == 15.0


def test_kindle_uses_the_same_rule(db, seeded):
    p, today = seeded
    tz = kr.ZoneInfo(p.timezone)
    shown, _ = kr._forecast_for(db, p, today + timedelta(days=1))
    assert shown["predicted_kwh"] == 15.0
    assert kr._forecast_for(db, p, today + timedelta(days=2)) == (None, DEMO_MODEL_REASON)
    assert ke._forecast_before(db, p, today - timedelta(days=3), tz) == 20.0
    assert ke._forecast_before(db, p, today - timedelta(days=2), tz) is None


@pytest.mark.parametrize(("tag", "shown"), [("demo", False), ("real", True)])
def test_issuing_with_a_demo_model_stores_but_does_not_return(db, seeded, monkeypatch, tag, shown):
    import numpy as np
    import pandas as pd

    from app.ml import inference

    p, today = seeded
    mv = db.query(ModelVersion).filter_by(plant_id=p.id, version_tag=tag).one()

    class Const:
        def predict(self, X):
            return np.full(len(X), 12.0)

    art = {"model": Const(), "features": ["gen_lag1"], "algorithm": "const", "residual_quantiles": None}
    monkeypatch.setattr(inference, "_load_active_artifact", lambda mv: art)
    monkeypatch.setattr(inference, "explain_prediction", lambda art, X: None)
    wx = pd.DataFrame({"date": [today + timedelta(days=i) for i in (1, 2, 3)], "gti_wh": [5000.0] * 3})
    monkeypatch.setattr(
        inference, "latest_forecast_weather", lambda *a: (wx, {"source": "test", "issued_at": None})
    )

    out = inference.issue_forecasts(db, p, model=mv)
    assert (len(out["issued"]) == 3) is shown
    assert any("demo data" in n for n in out["notes"]) is not shown
    stored = db.query(Forecast).filter_by(model_version_id=mv.id, predicted_kwh=12.0).count()
    assert stored == 3  # kept in the database either way (useful for testing)
