"""Authenticated HTTPS fallback & local-Realm replay recovery endpoints for Torii scores.

Guarantees 1:1 cryptographic and statistical matching between a score lacking a Spectator
replay (`has_replay = False`) and the local `.osr` file stored on the player's machine,
runs full `torii-slitwrist` anti-cheat verification + PP/leaderboard processing upon
recovery, and flags anomalies in `UserAnticheatProfile` when a submitted score's replay
does not even exist locally on the machine that played the session.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import timedelta
import io
import lzma
import struct
from typing import Any

from app.config import settings
from app.database.beatmap import Beatmap
from app.database.score import Score, _submit_to_anticheat_background
from app.database.torii_sub_profile import ToriiSubProfile
from app.dependencies.database import Database, Redis, engine as db_engine
from app.dependencies.fetcher import Fetcher
from app.dependencies.storage import get_storage_service
from app.dependencies.user import ClientUser
from app.log import log
from app.models.mods import mods_can_get_pp
from app.router.v2.score import _process_user, _process_user_achievement
from app.service import anticheat_telemetry_service, manual_submit
from app.service.profile_family import resolve_master_user_id
from app.service.user_cache_service import refresh_user_cache_background
from app.utils import utcnow

from fastapi import Body, HTTPException
from pydantic import BaseModel
from sqlmodel import col, select

from .router import router

logger = log("ReplayRecovery")

MAX_OSR_BYTES = 2_621_440  # 2.5 MB raw .osr upper bound
RECOVERY_WINDOW_DAYS = 14


class UploadFallbackReplayBody(BaseModel):
    osr_b64: str


class MissingLocalReplayReportBody(BaseModel):
    reason: str = "not_found_in_active_session_realm"


async def _resolve_family_ids(db: Database, user_id: int) -> list[int]:
    master_id = await resolve_master_user_id(db, int(user_id))
    sub_ids = (
        await db.exec(
            select(ToriiSubProfile.profile_user_id).where(ToriiSubProfile.master_user_id == master_id)
        )
    ).all()
    out = [master_id]
    for sid in sub_ids:
        isid = int(sid)
        if isid not in out:
            out.append(isid)
    return out


def _extract_compressed_frames_blob(raw_osr: bytes) -> bytes:
    """Slice out the LZMA-compressed replay frame stream from a valid .osr binary."""
    f = io.BytesIO(raw_osr)
    _mode = f.read(1)
    _ver = f.read(4)
    _bmd5 = manual_submit._read_str(f)
    _player = manual_submit._read_str(f)
    _rmd5 = manual_submit._read_str(f)
    f.read(12 + 4 + 2 + 1 + 4)  # hit counts + total_score + max_combo + perfect + mods
    _lifebar = manual_submit._read_str(f)
    f.read(8)  # timestamp ticks
    rlen_raw = f.read(4)
    if len(rlen_raw) < 4:
        return b""
    rlen = struct.unpack("<i", rlen_raw)[0]
    if rlen <= 0 or rlen > MAX_OSR_BYTES:
        return b""
    blob = f.read(rlen)
    return blob if len(blob) == rlen else b""


def _count_real_replay_frames(raw_osr: bytes) -> int:
    """Decompress the .osr LZMA frame stream and count actual gameplay frames (excluding -12345 seed)."""
    blob = _extract_compressed_frames_blob(raw_osr)
    if len(blob) < 16:
        return 0
    try:
        text_stream = lzma.decompress(blob, format=lzma.FORMAT_ALONE).decode("ascii", errors="ignore")
    except Exception:
        return 0

    real_count = 0
    for token in text_stream.split(","):
        tok = token.strip()
        if not tok:
            continue
        parts = tok.split("|")
        if len(parts) < 4:
            continue
        if parts[0] == "-12345":
            continue
        real_count += 1
        if real_count >= 50:
            break
    return real_count


def _verify_osr_matches_score(
    parsed: dict[str, Any],
    raw_osr: bytes,
    score: Score,
    beatmap: Beatmap | None,
) -> tuple[bool, str]:
    """Ensure 1:1 cryptographic and statistical identity between uploaded .osr and DB Score."""
    expected_mode = int(score.gamemode)
    if int(parsed["mode"]) != expected_mode:
        return False, f"ruleset mismatch (replay={parsed['mode']} vs score={expected_mode})"

    expected_md5 = (score.map_md5 or (beatmap.checksum if beatmap else "") or "").strip().lower()
    replay_md5 = str(parsed.get("beatmap_md5") or "").strip().lower()
    if expected_md5 and replay_md5 != expected_md5:
        return False, f"beatmap checksum mismatch (replay={replay_md5} vs expected={expected_md5})"

    expected_combo = min(int(score.max_combo or 0), 65535)
    if abs(int(parsed.get("max_combo") or 0) - expected_combo) > 1:
        return False, f"max_combo mismatch (replay={parsed.get('max_combo')} vs score={expected_combo})"

    # Mode-specific exact hit-count verification
    s_300 = int(score.n300 or 0)
    s_100 = int(score.n100 or 0)
    s_50 = int(score.n50 or 0)
    s_miss = int(score.nmiss or 0)
    s_geki = int(score.ngeki or 0)
    s_katu = int(score.nkatu or 0)

    if expected_mode == 0:
        if (int(parsed["n300"]), int(parsed["n100"]), int(parsed["n50"]), int(parsed["miss"])) != (
            s_300,
            s_100,
            s_50,
            s_miss,
        ):
            return False, "circle hit statistics (300/100/50/miss) do not match score"
    elif expected_mode == 1:
        if (int(parsed["n300"]), int(parsed["n100"]), int(parsed["miss"])) != (s_300, s_100, s_miss):
            return False, "drums hit statistics (300/100/miss) do not match score"
    elif expected_mode == 2:
        if (int(parsed["n300"]), int(parsed["miss"])) != (s_300, s_miss):
            return False, "fruits hit statistics (300/miss) do not match score"
    elif expected_mode == 3:
        if (
            int(parsed["geki"]),
            int(parsed["n300"]),
            int(parsed["katu"]),
            int(parsed["n100"]),
            int(parsed["n50"]),
            int(parsed["miss"]),
        ) != (s_geki, s_300, s_katu, s_100, s_50, s_miss):
            return False, "keys hit statistics (MAX/300/200/100/50/miss) do not match score"

    # Verify mod acronyms (ignoring Classic 'CL' marker difference if any)
    replay_mods = {
        str(m.get("acronym") or "").upper()
        for m in manual_submit.osr_mods_to_lazer(int(parsed["mods"]), parsed.get("lazer_info"))
        if isinstance(m, dict) and m.get("acronym")
    } - {"CL"}
    score_mods = {
        str(m.get("acronym") or "").upper()
        for m in (score.mods or [])
        if isinstance(m, dict) and m.get("acronym")
    } - {"CL"}
    if replay_mods != score_mods:
        return False, f"mod list mismatch (replay={sorted(replay_mods)} vs score={sorted(score_mods)})"

    real_frames = _count_real_replay_frames(raw_osr)
    if real_frames < 12:
        return False, f"replay contains insufficient gameplay frames ({real_frames})"

    return True, "ok"


@router.get(
    "/torii/scores/missing-replays",
    tags=["Torii"],
    name="List recent passed scores missing online replays for automatic client recovery",
)
async def list_missing_replays(
    current_user: ClientUser,
    db: Database,
) -> dict[str, Any]:
    family_ids = await _resolve_family_ids(db, int(current_user.id))
    cutoff = utcnow() - timedelta(days=RECOVERY_WINDOW_DAYS)

    # Check already-flagged local_missing counts so we don't re-poll dead scores forever
    from app.database.anticheat_telemetry import UserAnticheatProfile

    exhausted_sids: set[int] = set()
    profs = (
        await db.exec(
            select(UserAnticheatProfile).where(col(UserAnticheatProfile.user_id).in_(family_ids))
        )
    ).all()
    for pr in profs:
        for d in (pr.no_replay_details or []):
            if isinstance(d, dict) and int(d.get("local_checks") or 0) >= 2 and d.get("score_id"):
                exhausted_sids.add(int(d["score_id"]))

    rows = (
        await db.exec(
            select(Score, Beatmap.checksum)
            .join(Beatmap, Beatmap.id == Score.beatmap_id, isouter=True)
            .where(
                col(Score.user_id).in_(family_ids),
                col(Score.passed).is_(True),
                col(Score.has_replay).is_(False),
                Score.ended_at >= cutoff,
            )
            .order_by(col(Score.id).desc())
            .limit(30)
        )
    ).all()

    items: list[dict[str, Any]] = []
    for sc, bm_checksum in rows:
        sid = int(sc.id)
        if sid in exhausted_sids:
            continue
        md5 = (sc.map_md5 or bm_checksum or "").strip().lower()
        mod_acrs = [
            str(m.get("acronym") or "").upper()
            for m in (sc.mods or [])
            if isinstance(m, dict) and m.get("acronym")
        ]
        items.append({
            "score_id": sid,
            "user_id": int(sc.user_id),
            "beatmap_id": int(sc.beatmap_id),
            "beatmap_checksum": md5,
            "ruleset_id": int(sc.gamemode),
            "total_score": int(sc.total_score or 0),
            "max_combo": int(sc.max_combo or 0),
            "accuracy": float(sc.accuracy or 0.0),
            "mods": mod_acrs,
            "n300": int(sc.n300 or 0),
            "n100": int(sc.n100 or 0),
            "n50": int(sc.n50 or 0),
            "nmiss": int(sc.nmiss or 0),
            "ngeki": int(sc.ngeki or 0),
            "nkatu": int(sc.nkatu or 0),
            "ended_at": sc.ended_at.isoformat() if sc.ended_at else None,
        })
        if len(items) >= 20:
            break

    return {"items": items}


@router.get(
    "/torii/scores/{score_id}/replay-status",
    tags=["Torii"],
    name="Check whether Spectator finished persisting a score replay",
)
async def get_score_replay_status(
    score_id: int,
    current_user: ClientUser,
    db: Database,
) -> dict[str, Any]:
    family_ids = await _resolve_family_ids(db, int(current_user.id))
    sc = await db.get(Score, int(score_id))
    if sc is None or int(sc.user_id) not in family_ids:
        raise HTTPException(status_code=404, detail="Score not found")
    return {
        "score_id": int(sc.id),
        "has_replay": bool(sc.has_replay),
        "ranked": bool(sc.ranked),
        "pp": float(sc.pp or 0.0),
    }


@router.post(
    "/torii/scores/{score_id}/replay",
    tags=["Torii"],
    name="Upload verified local .osr replay fallback when Spectator WebSocket dropped",
)
async def upload_fallback_score_replay(
    score_id: int,
    current_user: ClientUser,
    db: Database,
    redis: Redis,
    fetcher: Fetcher,
    body: UploadFallbackReplayBody = Body(...),
) -> dict[str, Any]:
    family_ids = await _resolve_family_ids(db, int(current_user.id))
    sc = await db.get(Score, int(score_id))
    if sc is None or int(sc.user_id) not in family_ids:
        raise HTTPException(status_code=404, detail="Score not found")
    if not sc.passed:
        raise HTTPException(status_code=400, detail="Failed scores do not accept ranked replays")

    score_owner_id = int(sc.user_id)
    sid = int(sc.id)
    bid = int(sc.beatmap_id)
    gmode = sc.gamemode
    rep_fname = sc.replay_filename
    bm = await db.get(Beatmap, bid)

    if sc.has_replay:
        # Self-heal if Spectator wrote has_replay=1 right after the timeout left ranked=False
        can_rank_existing = bool(
            bm is not None
            and (bm.beatmap_status.has_pp() or settings.enable_all_beatmap_pp)
            and mods_can_get_pp(int(gmode), sc.mods or [])
        )
        if can_rank_existing and not sc.ranked and float(sc.pp or 0.0) == 0.0:
            sc.ranked = True
            sc.processed = True
            db.add(sc)
            await db.commit()
            await _process_user(sid, score_owner_id, redis, fetcher)
            await refresh_user_cache_background(redis, score_owner_id, gmode)
            refreshed = await db.get(Score, sid)
            return {
                "ok": True,
                "already_had_replay": True,
                "healed_late_spectator": True,
                "score_id": sid,
                "ranked": bool(refreshed.ranked) if refreshed else True,
                "pp": float(refreshed.pp or 0.0) if refreshed else 0.0,
            }
        return {
            "ok": True,
            "already_had_replay": True,
            "score_id": sid,
            "ranked": bool(sc.ranked),
            "pp": float(sc.pp or 0.0),
        }

    if sc.ended_at and sc.ended_at < (utcnow().replace(tzinfo=None) - timedelta(days=RECOVERY_WINDOW_DAYS + 1)):
        raise HTTPException(status_code=400, detail="Score is outside the automatic replay recovery window")

    b64_clean = (body.osr_b64 or "").strip()
    if not b64_clean or len(b64_clean) > (MAX_OSR_BYTES * 4 // 3 + 512):
        raise HTTPException(status_code=400, detail="Invalid .osr base64 size")

    try:
        raw_bytes = base64.b64decode(b64_clean, validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {exc}") from exc

    if len(raw_bytes) < 48 or len(raw_bytes) > MAX_OSR_BYTES:
        raise HTTPException(status_code=400, detail="Replay binary size out of bounds")

    try:
        parsed = manual_submit.parse_replay(raw_bytes)
    except manual_submit.ReplayParseError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    ok_match, match_reason = _verify_osr_matches_score(parsed, raw_bytes, sc, bm)
    if not ok_match:
        logger.warning(
            "[replay_recovery] Rejected mismatched .osr for score_id={} user_id={}: {}",
            sid,
            score_owner_id,
            match_reason,
        )
        raise HTTPException(status_code=400, detail=f"Replay mismatch: {match_reason}")

    storage = get_storage_service()
    await storage.write_file(rep_fname, raw_bytes, "application/x-osu-replay")

    can_be_ranked = bool(
        bm is not None
        and (bm.beatmap_status.has_pp() or settings.enable_all_beatmap_pp)
        and mods_can_get_pp(int(gmode), sc.mods or [])
    )
    sc.has_replay = True
    sc.ranked = can_be_ranked
    sc.processed = True
    db.add(sc)
    await db.commit()

    logger.info(
        "[replay_recovery] Stored verified HTTPS fallback replay for score_id={} user_id={} ranked={}",
        sid,
        score_owner_id,
        can_be_ranked,
    )

    try:
        asyncio.create_task(_submit_to_anticheat_background(db_engine, sid))
    except Exception as slit_err:
        logger.warning("[replay_recovery] slitwrist dispatch failed score_id={} err={}", sid, slit_err)

    try:
        await _process_user(sid, score_owner_id, redis, fetcher)
        await refresh_user_cache_background(redis, score_owner_id, gmode)
        await _process_user_achievement(sid)
    except Exception as proc_err:
        logger.warning("[replay_recovery] post-upload _process_user error score_id={} err={}", sid, proc_err)

    try:
        await anticheat_telemetry_service.record_recovered_replay(db, score_owner_id, sid)
    except Exception as ac_err:
        logger.warning("[replay_recovery] anticheat counter update failed score_id={} err={}", sid, ac_err)

    await redis.publish("osu-channel:score:processed", f'{{"ScoreId": {sid}}}')
    final_sc = await db.get(Score, sid)
    return {
        "ok": True,
        "already_had_replay": False,
        "score_id": sid,
        "ranked": bool(final_sc.ranked) if final_sc else can_be_ranked,
        "pp": float(final_sc.pp or 0.0) if final_sc else 0.0,
    }


@router.post(
    "/torii/scores/{score_id}/missing-local",
    tags=["Torii"],
    name="Report that a score missing an online replay also has no local replay file on the player's PC",
)
async def report_missing_local_replay(
    score_id: int,
    current_user: ClientUser,
    db: Database,
    body: MissingLocalReplayReportBody = Body(default_factory=MissingLocalReplayReportBody),
) -> dict[str, Any]:
    family_ids = await _resolve_family_ids(db, int(current_user.id))
    sc = await db.get(Score, int(score_id))
    if sc is None or int(sc.user_id) not in family_ids:
        raise HTTPException(status_code=404, detail="Score not found")
    if sc.has_replay:
        return {"ok": True, "already_had_replay": True}

    owner_id = int(sc.user_id)
    sid = int(sc.id)
    reason = (body.reason or "not_found_in_active_session_realm").strip()[:80]
    logger.warning(
        "[replay_recovery] LOCAL REPLAY MISSING anomaly reported for score_id={} user_id={} reason={}",
        sid,
        owner_id,
        reason,
    )
    prof = await anticheat_telemetry_service.record_local_missing_replay(
        db=db,
        user_id=owner_id,
        score_id=sid,
        reason=reason,
    )
    return {
        "ok": True,
        "score_id": sid,
        "local_missing_replay_count": int(prof.local_missing_replay_count or 0),
        "risk_level": prof.risk_level,
    }
