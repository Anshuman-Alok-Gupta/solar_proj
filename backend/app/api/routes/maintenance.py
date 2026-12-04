"""Panel-cleaning log: owners and editors record the days the panels were cleaned; everyone with
access to the plant can read it. The Kindle health page uses the latest date as its baseline."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import DB, PlantDep, PlantEditorDep
from app.db.models import PanelCleaning
from app.services.analytics import plant_today

router = APIRouter(tags=["maintenance"])


class CleaningIn(BaseModel):
    cleaned_on: date | None = Field(None, description="defaults to today (plant time)")
    note: str | None = Field(None, max_length=200)


def _out(c: PanelCleaning) -> dict:
    return {
        "id": c.id,
        "cleaned_on": c.cleaned_on.isoformat(),
        "note": c.note,
        "created_at": c.created_at.isoformat(),
    }


@router.get("/plants/{plant_id}/panel-cleanings")
def list_cleanings(plant: PlantDep, db: DB) -> dict:
    rows = db.scalars(
        select(PanelCleaning)
        .where(PanelCleaning.plant_id == plant.id)
        .order_by(PanelCleaning.cleaned_on.desc())
    ).all()
    return {"plant_id": plant.id, "items": [_out(c) for c in rows]}


@router.post("/plants/{plant_id}/panel-cleanings", status_code=status.HTTP_201_CREATED)
def log_cleaning(payload: CleaningIn, plant: PlantEditorDep, db: DB, response: Response) -> dict:
    today = plant_today(plant)
    day = payload.cleaned_on or today
    if day > today:
        raise HTTPException(422, "The cleaning date cannot be in the future")
    note = (payload.note or "").strip() or None
    row = db.scalar(
        select(PanelCleaning).where(PanelCleaning.plant_id == plant.id, PanelCleaning.cleaned_on == day)
    )
    if row is not None:  # logging the same day again only updates the note
        row.note = note if note is not None else row.note
        response.status_code = status.HTTP_200_OK
    else:
        row = PanelCleaning(plant_id=plant.id, cleaned_on=day, note=note)
        db.add(row)
    db.commit()
    db.refresh(row)
    return _out(row)


@router.delete("/plants/{plant_id}/panel-cleanings/{cleaning_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_cleaning(cleaning_id: int, plant: PlantEditorDep, db: DB) -> None:
    row = db.get(PanelCleaning, cleaning_id)
    if row is None or row.plant_id != plant.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Cleaning not found")
    db.delete(row)
    db.commit()
