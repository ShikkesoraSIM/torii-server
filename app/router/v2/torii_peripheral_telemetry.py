"""POST /api/v2/torii/telemetry/peripherals & /otd-plugin-sample - Phase 2/3 peripheral & OTD DLL ingest."""

from __future__ import annotations

import base64
from typing import Any

from app.dependencies.database import Database, Redis
from app.dependencies.user import ClientUser
from app.service import anticheat_telemetry_service, otd_dll_dissector

from fastapi import Body, HTTPException
from pydantic import BaseModel, Field

from .router import router


class PeripheralTelemetryResponse(BaseModel):
    ok: bool = True
    watch_raw_hid: bool = False
    request_otd_samples: list[str] = Field(default_factory=list)


class OtdPluginSampleUploadBody(BaseModel):
    sha16: str = ""
    file_name: str = "plugin.dll"
    dll_b64: str


@router.post(
    "/torii/telemetry/peripherals",
    tags=["Torii"],
    response_model=PeripheralTelemetryResponse,
    name="Submit authenticated peripheral, tablet driver, OTD filter settings, and USB HID snapshot",
)
async def submit_peripheral_telemetry(
    current_user: ClientUser,
    db: Database,
    redis: Redis,
    payload: dict[str, Any] = Body(default_factory=dict),
) -> PeripheralTelemetryResponse:
    uid = int(current_user.id)
    prof = await anticheat_telemetry_service.ingest_peripheral_snapshot(
        db=db,
        redis=redis,
        user_id=uid,
        payload=payload if isinstance(payload, dict) else {},
    )
    watch_flag = bool(prof.watch_raw_hid)
    plugins_snapshot = list(prof.otd_plugins or [])
    wanted_samples = await anticheat_telemetry_service.get_missing_unlisted_sample_hashes(
        db,
        plugins_snapshot,
        max_items=6,
    )
    return PeripheralTelemetryResponse(
        ok=True,
        watch_raw_hid=watch_flag,
        request_otd_samples=wanted_samples,
    )


@router.post(
    "/torii/telemetry/otd-plugin-sample",
    tags=["Torii"],
    name="Upload an unlisted OpenTabletDriver plugin DLL sample for automated static dissection",
)
async def submit_otd_plugin_sample(
    current_user: ClientUser,
    db: Database,
    body: OtdPluginSampleUploadBody,
) -> dict[str, Any]:
    uid = int(current_user.id)
    b64_clean = (body.dll_b64 or "").strip()
    if not b64_clean or len(b64_clean) > (otd_dll_dissector.MAX_RAW_DLL_BYTES * 4 // 3 + 256):
        raise HTTPException(status_code=400, detail="Invalid DLL base64 length")

    try:
        raw_bytes = base64.b64decode(b64_clean, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Malformed base64: {exc}") from exc

    if len(raw_bytes) < 64 or len(raw_bytes) > otd_dll_dissector.MAX_RAW_DLL_BYTES or raw_bytes[:2] != b"MZ":
        raise HTTPException(status_code=400, detail="Payload is not a valid PE binary within size limits")

    try:
        res = await anticheat_telemetry_service.ingest_otd_plugin_sample(
            db=db,
            file_name=(body.file_name or "plugin.dll").strip()[:160],
            dll_bytes=raw_bytes,
            uploaded_by_user_id=uid,
            allow_official=False,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return {
        "ok": True,
        "sha256_prefix": res["sha256_prefix"],
        "skipped_official": res.get("skipped_official", False),
        "threat_level": res.get("threat_level", "clean"),
    }
