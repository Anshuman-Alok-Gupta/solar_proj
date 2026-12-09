"""Maintenance logs: owners and editors record the days the panels were cleaned and changes to the
system ("Shadow MPPT on"); everyone with access to the plant can read them. The Kindle health page
uses the latest cleaning as its baseline; the Kindle's Explore view lists both next to the output."""

from __future__ import annotations

from datetime import date

from fastapi import APIRouter, HTTPException, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select

from app.api.deps import DB, PlantDep, PlantEditorDep
from app.db.models import PanelCleaning, PlantEvent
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


# --------------------------------------------------------------------------- system changes


class PlantEventIn(BaseModel):
    happened_on: date | None = Field(None, description="defaults to today (plant time)")
    text: str = Field(..., min_length=1, max_length=120, description='e.g. "Shadow MPPT on"')


def _event_out(e: PlantEvent) -> dict:
    return {
        "id": e.id,
        "happened_on": e.happened_on.isoformat(),
        "text": e.text,
        "created_at": e.created_at.isoformat(),
    }


@router.get("/plants/{plant_id}/plant-events")
def list_plant_events(plant: PlantDep, db: DB) -> dict:
    rows = db.scalars(
        select(PlantEvent)
        .where(PlantEvent.plant_id == plant.id)
        .order_by(PlantEvent.happened_on.desc(), PlantEvent.id.desc())
    ).all()
    return {"plant_id": plant.id, "items": [_event_out(e) for e in rows]}


@router.post("/plants/{plant_id}/plant-events", status_code=status.HTTP_201_CREATED)
def log_plant_event(payload: PlantEventIn, plant: PlantEditorDep, db: DB) -> dict:
    today = plant_today(plant)
    day = payload.happened_on or today
    if day > today:
        raise HTTPException(422, "The date cannot be in the future")
    text = payload.text.strip()
    if not text:
        raise HTTPException(422, "Describe the change")
    row = PlantEvent(plant_id=plant.id, happened_on=day, text=text)
    db.add(row)
    db.commit()
    db.refresh(row)
    return _event_out(row)


@router.delete("/plants/{plant_id}/plant-events/{event_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_plant_event(event_id: int, plant: PlantEditorDep, db: DB) -> None:
    row = db.get(PlantEvent, event_id)
    if row is None or row.plant_id != plant.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Event not found")
    db.delete(row)
    db.commit()
