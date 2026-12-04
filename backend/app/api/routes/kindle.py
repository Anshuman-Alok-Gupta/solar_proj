"""Kindle e-ink dashboard: device tokens and the dashboard PNG.

A device token is read-only and gives access to exactly one thing: the dashboard image of the
plant it was created for. It is sent in the ``X-Device-Token`` header (never in the URL, so it does
not end up in access logs). Only its SHA-256 is stored, like invitation tokens.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from datetime import UTC, datetime
from typing import Annotated

from fastapi import APIRouter, Header, HTTPException, Query, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import DB, PlantEditorDep
from app.db.models import KindleDevice
from app.services import kindle_render

router = APIRouter(tags=["kindle"])

TOKEN_PREFIX = "kd_"
_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")


class DeviceCreate(BaseModel):
    name: str = Field("Kindle", min_length=1, max_length=64)


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _out(d: KindleDevice) -> dict:
    return {
        "id": d.id,
        "plant_id": d.plant_id,
        "name": d.name,
        "status": "revoked" if d.revoked_at else "active",
        "created_at": d.created_at.isoformat(),
        "last_seen_at": d.last_seen_at.isoformat() if d.last_seen_at else None,
        "revoked_at": d.revoked_at.isoformat() if d.revoked_at else None,
    }


@router.get("/plants/{plant_id}/kindle/devices")
def list_devices(plant: PlantEditorDep, db: DB) -> dict:
    rows = db.scalars(
        select(KindleDevice).where(KindleDevice.plant_id == plant.id).order_by(KindleDevice.created_at)
    ).all()
    return {"plant_id": plant.id, "items": [_out(d) for d in rows]}


@router.post("/plants/{plant_id}/kindle/devices", status_code=status.HTTP_201_CREATED)
def create_device(payload: DeviceCreate, plant: PlantEditorDep, db: DB) -> dict:
    token = TOKEN_PREFIX + secrets.token_urlsafe(32)
    d = KindleDevice(plant_id=plant.id, name=payload.name.strip() or "Kindle", token_sha256=hash_token(token))
    db.add(d)
    db.commit()
    db.refresh(d)
    # The raw token is returned exactly once; put it in /mnt/us/solar/config on the Kindle
    return {**_out(d), "token": token}


@router.delete("/plants/{plant_id}/kindle/devices/{device_id}", status_code=status.HTTP_204_NO_CONTENT)
def revoke_device(device_id: int, plant: PlantEditorDep, db: DB) -> None:
    d = db.get(KindleDevice, device_id)
    if d is None or d.plant_id != plant.id:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Device not found")
    if d.revoked_at is None:
        d.revoked_at = datetime.now(UTC)
        db.commit()


def authenticate_device(db: Session, token: str | None) -> KindleDevice:
    if not token:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Missing X-Device-Token header")
    d = db.scalar(select(KindleDevice).where(KindleDevice.token_sha256 == hash_token(token.strip())))
    if d is None:
        raise HTTPException(status.HTTP_401_UNAUTHORIZED, "Invalid device token")
    if d.revoked_at is not None:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This device token has been revoked")
    return d


def _battery(raw: str | None) -> int | None:
    digits = "".join(ch for ch in (raw or "") if ch.isdigit())[:3]
    return int(digits) if digits and 0 <= int(digits) <= 100 else None


@router.get(
    "/kindle/dashboard.png",
    response_class=Response,
    responses={200: {"content": {"image/png": {}}, "description": "8-bit grayscale PNG"}},
)
def dashboard_png(
    db: DB,
    x_device_token: Annotated[str | None, Header()] = None,
    x_battery: Annotated[str | None, Header(description="Kindle battery %, shown in the footer")] = None,
    x_next_refresh: Annotated[str | None, Header(description="HH:MM of the device's next fetch")] = None,
    w: int = Query(kindle_render.BASE_W, ge=200, le=2400),
    h: int = Query(kindle_render.BASE_H, ge=200, le=2400),
    rotate: int = Query(0, description="degrees clockwise: 0, 90, 180 or 270"),
    plant_id: int | None = Query(None, ge=1, description="optional check: must be the token's plant"),
    layout: str = Query(
        "auto", pattern="^(auto|offline)$", description="offline = calm copy the Kindle shows when offline"
    ),
    page: str = Query(
        "today",
        pattern="^(today|week|savings|health)$",
        description="touch page; the calm screen (night, no live data) has no pages and ignores this",
    ),
) -> Response:
    if rotate not in (0, 90, 180, 270):
        raise HTTPException(422, "rotate must be 0, 90, 180 or 270")
    device = authenticate_device(db, x_device_token)
    if plant_id is not None and plant_id != device.plant_id:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This device token is for a different plant")
    device.last_seen_at = datetime.now(UTC)
    db.commit()

    battery = _battery(x_battery)
    refresh = x_next_refresh.strip() if x_next_refresh and _HHMM.match(x_next_refresh.strip()) else None
    if layout == "offline":
        page = "today"
    key = (device.plant_id, w, h, rotate, battery, refresh, layout, page)
    hit = kindle_render.png_cache.get(key)
    cache = "hit"
    if hit is not None:
        png, screen = hit
    else:
        cache = "miss"
        png, screen = kindle_render.render_dashboard(
            db,
            device.plant,
            width=w,
            height=h,
            rotate=rotate,
            battery=battery,
            refresh=refresh,
            layout=layout,
            page=page,
        )
        kindle_render.png_cache.put(key, (png, screen))
    # X-Screen tells the Kindle whether the touch pages apply ("pages") or one calm screen ("calm")
    headers = {"Cache-Control": "no-store", "X-Cache": cache, "X-Screen": screen, "X-Page": page}
    return Response(png, media_type="image/png", headers=headers)
