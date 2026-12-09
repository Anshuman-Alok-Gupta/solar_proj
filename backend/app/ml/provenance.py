"""Forecasts from models trained on synthetic (demo) data are never shown as real.

A model trained with ``include_synthetic`` lists ``synthetic`` in ``ModelVersion.data_sources``.
Its forecasts stay in the database (useful for testing), but every reader goes through this
module and leaves them out: the Forecasting API and its live error, reports, the dashboard
summary, the AI analyst and the Kindle.
"""

from __future__ import annotations

from collections.abc import Iterable
from datetime import date, datetime
from typing import Any

from sqlalchemy import Select, desc, select
from sqlalchemy.orm import Session

from app.db.models import DataSource, Forecast, ModelVersion

DEMO_MODEL_REASON = "model trained on demo data"


def trained_on_synthetic(data_sources: Iterable[str] | None) -> bool:
    """True when a model's training data included synthetic rows."""
    return bool(data_sources) and DataSource.SYNTHETIC.value in data_sources


def forecasts_with_sources(plant_id: int, *where: Any) -> Select:
    """``(Forecast, ModelVersion.data_sources)`` rows of a plant, filtered by ``where``."""
    return (
        select(Forecast, ModelVersion.data_sources)
        .outerjoin(ModelVersion, ModelVersion.id == Forecast.model_version_id)
        .where(Forecast.plant_id == plant_id, *where)
    )


def real_forecasts(db: Session, stmt: Select) -> tuple[list[Forecast], int]:
    """Run a ``forecasts_with_sources`` query; return the forecasts from real-data models (in the
    query's order) and how many demo-model forecasts were left out."""
    keep: list[Forecast] = []
    hidden = 0
    for fc, sources in db.execute(stmt).all():
        if trained_on_synthetic(sources):
            hidden += 1
        else:
            keep.append(fc)
    return keep, hidden


def latest_real_forecast(
    db: Session, plant_id: int, target: date, *, issued_before: datetime | None = None
) -> tuple[Forecast | None, str | None]:
    """The latest real forecast for ``target`` (optionally issued before a time).

    Returns ``(None, DEMO_MODEL_REASON)`` when the only forecasts for the day come from a
    demo-data model, ``(None, None)`` when there is none at all.
    """
    where = [Forecast.target_date == target]
    if issued_before is not None:
        where.append(Forecast.issued_at < issued_before)
    rows, hidden = real_forecasts(
        db, forecasts_with_sources(plant_id, *where).order_by(desc(Forecast.issued_at))
    )
    if rows:
        return rows[0], None
    return None, DEMO_MODEL_REASON if hidden else None
