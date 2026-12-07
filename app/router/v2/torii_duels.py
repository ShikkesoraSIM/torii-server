"""/api/v2/torii/duels - Authoritative 1v1 Tournament Duels API & Real-Time Engine."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import random
import re
import secrets
import string
import time
from typing import Annotated, Any

from app.database import User, UserStatistics
from app.database.torii_duels import ToriiDuelMatch, ToriiDuelPool, ToriiDuelPoolSlot
from app.dependencies.database import Database, Redis
from app.dependencies.user import get_current_user, get_optional_user
from app.log import logger
from app.service.subscribers.chat import DUEL_WS_CHANNEL
from app.utils import utcnow
from fastapi import HTTPException, Query, Security
from pydantic import BaseModel, Field
from sqlalchemy import desc, or_
from sqlmodel import col, select

from .router import router

# Redis key prefixes (db=0, shared across all 6 Uvicorn workers + worker pubsub)
ROOM_KEY_PREFIX = "torii:duel:room:"
CODE_KEY_PREFIX = "torii:duel:code:"
USER_ROOM_PREFIX = "torii:duel:user_room:"
LIVE_KEY_PREFIX = "torii:duel:live:"
LOCK_KEY_PREFIX = "torii:duel:lock:"
OPEN_ROOMS_SET = "torii:duel:open_rooms"
QUEUE_HASH_KEY = "torii:duel:queue"
POOLS_CACHE_KEY = "torii:duel:pools:v1"

ROOM_TTL_SECONDS = 4 * 3600
POOLS_CACHE_TTL_SECONDS = 60
QUEUE_ENTRY_TTL_SECONDS = 180

# Stage timers (seconds)
VOTE_DURATION = 25.0
ROLL_DURATION = 3.5
SHOWCASE_DURATION = 2.5
PROTECT_DURATION = 30.0
BAN_DURATION = 30.0
PICK_DURATION = 45.0
FM_SELECT_DURATION = 25.0
PREPARE_DURATION = 120.0
PREMAP_DURATION = 3.5
RESULT_DURATION = 7.0
TB_READY_DURATION = 120.0
FINISH_GRACE_DURATION = 30.0

VALID_FM_MODS = {"NM", "HD", "HR", "EZ", "HDHR", "EZHD"}
CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _sanitize_brand(text: str) -> str:
    if not text:
        return ""
    cleaned = re.sub(r"\bosu!\s*", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s{2,}", " ", cleaned).strip()
    return cleaned


def _now_ts() -> float:
    return time.time()


def _room_key(room_id: str) -> str:
    return f"{ROOM_KEY_PREFIX}{room_id}"


def _code_key(code: str) -> str:
    return f"{CODE_KEY_PREFIX}{code.upper()}"


def _user_room_key(user_id: int) -> str:
    return f"{USER_ROOM_PREFIX}{user_id}"


def _live_key(room_id: str) -> str:
    return f"{LIVE_KEY_PREFIX}{room_id}"


@asynccontextmanager
async def _room_lock(redis: Redis, room_id: str, timeout: float = 4.0):
    lock_key = f"{LOCK_KEY_PREFIX}{room_id}"
    token = secrets.token_hex(8)
    deadline = time.monotonic() + timeout
    acquired = False
    while time.monotonic() < deadline:
        if await redis.set(lock_key, token, nx=True, ex=6):
            acquired = True
            break
        await asyncio.sleep(0.03)
    if not acquired:
        raise HTTPException(status_code=503, detail="Room is busy, please retry")
    try:
        yield
    finally:
        try:
            current = await redis.get(lock_key)
            if current == token:
                await redis.delete(lock_key)
        except Exception:
            pass


async def _publish_ws_event(redis: Redis, user_ids: list[int], event: str, data: dict[str, Any]) -> None:
    targets = sorted({int(uid) for uid in user_ids if uid})
    if not targets:
        return
    try:
        envelope = json.dumps({"user_ids": targets, "event": event, "data": data}, separators=(",", ":"))
        await redis.publish(DUEL_WS_CHANNEL, envelope)
    except Exception as exc:
        logger.warning(f"[torii_duels] Failed publishing WS event {event}: {exc}")


async def _load_pools_catalog(db: Database, redis: Redis, force_refresh: bool = False) -> list[dict[str, Any]]:
    if not force_refresh:
        try:
            cached = await redis.get(POOLS_CACHE_KEY)
            if cached:
                parsed = json.loads(cached)
                if isinstance(parsed, list) and parsed:
                    return parsed
        except Exception:
            pass

    pools = (
        await db.exec(
            select(ToriiDuelPool)
            .where(ToriiDuelPool.is_active == True)  # noqa: E712
            .order_by(col(ToriiDuelPool.sort_order), col(ToriiDuelPool.id))
        )
    ).all()

    if not pools:
        return []

    pool_ids = [int(p.id) for p in pools if p.id is not None]
    slots = (
        await db.exec(
            select(ToriiDuelPoolSlot)
            .where(col(ToriiDuelPoolSlot.pool_id).in_(pool_ids))
            .order_by(col(ToriiDuelPoolSlot.pool_id), col(ToriiDuelPoolSlot.slot_order), col(ToriiDuelPoolSlot.id))
        )
    ).all()

    slots_by_pool: dict[int, list[dict[str, Any]]] = {}
    for s in slots:
        slots_by_pool.setdefault(int(s.pool_id), []).append(
            {
                "slot_code": s.slot_code,
                "mod_bucket": s.mod_bucket,
                "slot_order": int(s.slot_order),
                "beatmap_id": int(s.beatmap_id),
                "beatmapset_id": int(s.beatmapset_id),
                "md5_hash": s.md5_hash or "",
                "artist": s.artist or "",
                "title": s.title or "",
                "version": s.version or "",
                "mapper": s.mapper or "",
                "stars": round(float(s.stars), 2),
                "bpm": round(float(s.bpm), 1),
                "length_seconds": int(s.length_seconds),
                "cs": round(float(s.cs), 2),
                "ar": round(float(s.ar), 2),
                "od": round(float(s.od), 2),
                "hp": round(float(s.hp), 2),
                "strain": s.strain_json if isinstance(s.strain_json, list) else [],
                "mod_stats": s.mod_stats_json if isinstance(s.mod_stats_json, dict) else {},
            }
        )

    result: list[dict[str, Any]] = []
    for p in pools:
        pid = int(p.id or 0)
        p_slots = slots_by_pool.get(pid, [])
        if not p_slots:
            continue
        stars_list = [s["stars"] for s in p_slots if s["stars"] > 0]
        min_sr = round(min(stars_list), 2) if stars_list else round(float(p.min_stars), 2)
        max_sr = round(max(stars_list), 2) if stars_list else round(float(p.max_stars), 2)
        avg_sr = round(sum(stars_list) / len(stars_list), 2) if stars_list else round(float(p.avg_stars), 2)
        cover_url = p.cover_url or ""
        if not cover_url and p_slots[0]["beatmapset_id"] > 0:
            cover_url = f"https://assets.ppy.sh/beatmaps/{p_slots[0]['beatmapset_id']}/covers/cover@2x.jpg"

        result.append(
            {
                "id": pid,
                "pool_key": p.pool_key,
                "name": _sanitize_brand(p.name),
                "event": _sanitize_brand(p.event),
                "stage": _sanitize_brand(p.stage),
                "rating": int(p.rating),
                "min_stars": min_sr,
                "max_stars": max_sr,
                "avg_stars": avg_sr,
                "cover_url": cover_url,
                "slot_count": len(p_slots),
                "slots": p_slots,
            }
        )

    try:
        if result:
            await redis.set(POOLS_CACHE_KEY, json.dumps(result, separators=(",", ":")), ex=POOLS_CACHE_TTL_SECONDS)
    except Exception:
        pass
    return result


async def _build_player_card(db: Database, user: User) -> dict[str, Any]:
    uid = int(user.id)
    pp = 0.0
    global_rank = 0
    try:
        stats = (
            await db.exec(
                select(UserStatistics).where(
                    UserStatistics.user_id == uid,
                    UserStatistics.mode == "osu",
                )
            )
        ).first()
        if stats is not None:
            pp = round(float(stats.pp or 0.0), 1)
            global_rank = int(stats.global_rank or 0)
    except Exception:
        pass

    return {
        "user_id": uid,
        "username": user.username,
        "avatar_url": user.avatar_url or "",
        "country_code": (user.country_code or "XX").upper(),
        "pp": pp,
        "global_rank": global_rank,
        "ready": False,
        "download_progress": 0.0,
        "map_ready": False,
        "fm_mod": None,
        "connected_at": round(_now_ts(), 2),
    }


def _player_side(room: dict[str, Any], user_id: int) -> str | None:
    if room.get("red") and int(room["red"]["user_id"]) == int(user_id):
        return "red"
    if room.get("blue") and int(room["blue"]["user_id"]) == int(user_id):
        return "blue"
    return None


def _other_side(side: str) -> str:
    return "blue" if side == "red" else "red"


def _room_user_ids(room: dict[str, Any]) -> list[int]:
    ids: list[int] = []
    if room.get("red"):
        ids.append(int(room["red"]["user_id"]))
    if room.get("blue"):
        ids.append(int(room["blue"]["user_id"]))
    return ids


async def _load_room(redis: Redis, room_id: str) -> dict[str, Any] | None:
    raw = await redis.get(_room_key(room_id))
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return None


async def _save_room(redis: Redis, room: dict[str, Any], broadcast: bool = True) -> None:
    room["version"] = int(room.get("version", 0)) + 1
    room["updated_at"] = round(_now_ts(), 3)
    room_id = room["room_id"]
    payload = json.dumps(room, separators=(",", ":"))
    await redis.set(_room_key(room_id), payload, ex=ROOM_TTL_SECONDS)
    if room.get("room_code"):
        await redis.set(_code_key(room["room_code"]), room_id, ex=ROOM_TTL_SECONDS)

    if room["stage"] == "lobby" and room.get("blue") is None and room.get("is_public", True):
        await redis.sadd(OPEN_ROOMS_SET, room_id)  # type: ignore[misc]
    else:
        await redis.srem(OPEN_ROOMS_SET, room_id)  # type: ignore[misc]

    if room["stage"] in ("complete", "closed"):
        for uid in _room_user_ids(room):
            cur = await redis.get(_user_room_key(uid))
            if cur == room_id:
                await redis.delete(_user_room_key(uid))
    else:
        for uid in _room_user_ids(room):
            await redis.set(_user_room_key(uid), room_id, ex=ROOM_TTL_SECONDS)

    if broadcast:
        await _publish_ws_event(redis, _room_user_ids(room), "duel.state", _public_room_view(room))


def _public_room_view(room: dict[str, Any]) -> dict[str, Any]:
    out = dict(room)
    out["server_now"] = round(_now_ts(), 3)
    return out


def _get_pool_slots(room: dict[str, Any]) -> list[dict[str, Any]]:
    pool = room.get("selected_pool")
    if isinstance(pool, dict) and isinstance(pool.get("slots"), list):
        return pool["slots"]
    return []


def _find_slot(room: dict[str, Any], slot_code: str) -> dict[str, Any] | None:
    target = (slot_code or "").strip().upper()
    for s in _get_pool_slots(room):
        if str(s.get("slot_code", "")).upper() == target:
            return s
    return None


def _available_slots_for(room: dict[str, Any], action: str) -> list[dict[str, Any]]:
    protected = set(room.get("protected_slots", []))
    banned = set(room.get("banned_slots", []))
    played = set(room.get("played_slots", []))
    result: list[dict[str, Any]] = []
    for s in _get_pool_slots(room):
        code = str(s["slot_code"]).upper()
        bucket = str(s.get("mod_bucket", "")).upper()
        if bucket == "TB":
            continue
        if action == "protect":
            if code not in protected and code not in banned and code not in played:
                result.append(s)
        elif action == "ban":
            if code not in protected and code not in banned and code not in played:
                result.append(s)
        elif action == "pick":
            if code not in banned and code not in played:
                result.append(s)
    return result


def _reset_round_player_flags(room: dict[str, Any]) -> None:
    for side in ("red", "blue"):
        p = room.get(side)
        if p is not None:
            p["ready"] = False
            p["download_progress"] = 0.0
            p["map_ready"] = False
            p["fm_mod"] = None


def _build_action_queue(roll_winner: str, count_per_player: int, snake: bool = False) -> list[str]:
    roll_loser = _other_side(roll_winner)
    if count_per_player <= 0:
        return []
    if not snake:
        # Protect order: roll_winner, roll_loser, ...
        q: list[str] = []
        for _ in range(count_per_player):
            q.append(roll_winner)
            q.append(roll_loser)
        return q
    # Ban snake order: roll_loser, roll_winner, (roll_winner, roll_loser)
    if count_per_player == 1:
        return [roll_loser, roll_winner]
    if count_per_player == 2:
        return [roll_loser, roll_winner, roll_winner, roll_loser]
    q = []
    for i in range(count_per_player):
        if i % 2 == 0:
            q.extend([roll_loser, roll_winner])
        else:
            q.extend([roll_winner, roll_loser])
    return q


def _enter_stage(room: dict[str, Any], stage: str, duration: float | None = None) -> None:
    now = _now_ts()
    room["stage"] = stage
    room["stage_started_at"] = round(now, 3)
    room["stage_deadline_at"] = round(now + duration, 3) if duration is not None else None


def _start_roll_stage(room: dict[str, Any], pool: dict[str, Any]) -> None:
    room["selected_pool_key"] = pool["pool_key"]
    room["selected_pool"] = pool
    red_roll = random.randint(1, 100)
    blue_roll = random.randint(1, 100)
    while blue_roll == red_roll:
        blue_roll = random.randint(1, 100)
    room["red_roll"] = red_roll
    room["blue_roll"] = blue_roll
    room["roll_winner"] = "red" if red_roll > blue_roll else "blue"
    room["next_picker"] = room["roll_winner"]
    _enter_stage(room, "roll", ROLL_DURATION)


def _begin_draft_after_showcase(room: dict[str, Any]) -> None:
    rw = room.get("roll_winner") or "red"
    protect_count = int(room.get("protect_count", 1))
    ban_count = int(room.get("ban_count", 2))
    room["protect_queue"] = _build_action_queue(rw, protect_count, snake=False)
    room["ban_queue"] = _build_action_queue(rw, ban_count, snake=True)

    if room["protect_queue"] and _available_slots_for(room, "protect"):
        room["current_turn"] = room["protect_queue"][0]
        _enter_stage(room, "protect", PROTECT_DURATION)
    elif room["ban_queue"] and _available_slots_for(room, "ban"):
        room["current_turn"] = room["ban_queue"][0]
        _enter_stage(room, "ban", BAN_DURATION)
    else:
        room["current_turn"] = room.get("next_picker") or rw
        _enter_stage(room, "pick", PICK_DURATION)


def _enter_prepare_for_slot(room: dict[str, Any], slot: dict[str, Any]) -> None:
    room["active_slot_code"] = slot["slot_code"]
    room["active_slot"] = slot
    room["round_results"] = {}
    room["finish_grace_deadline_at"] = None
    for side in ("red", "blue"):
        if room.get(side):
            room[side]["ready"] = False
            room[side]["download_progress"] = 0.0
            room[side]["map_ready"] = False
    _enter_stage(room, "prepare", PREPARE_DURATION)


def _enter_tb_ready(room: dict[str, Any]) -> bool:
    tb_slot = None
    for s in _get_pool_slots(room):
        if str(s.get("mod_bucket", "")).upper() == "TB":
            tb_slot = s
            break
    if tb_slot is None:
        avail = _available_slots_for(room, "pick")
        if not avail:
            return False
        tb_slot = avail[-1]

    _reset_round_player_flags(room)
    for side in ("red", "blue"):
        if room.get(side):
            room[side]["fm_mod"] = "NM"
    room["active_slot_code"] = tb_slot["slot_code"]
    room["active_slot"] = tb_slot
    room["is_tiebreaker"] = True
    room["round_results"] = {}
    room["finish_grace_deadline_at"] = None
    _enter_stage(room, "tb_ready", TB_READY_DURATION)
    return True


async def _persist_match_to_db(db: Database, room: dict[str, Any], status: str = "completed") -> None:
    if room.get("persisted_match_id"):
        return
    red = room.get("red") or {}
    blue = room.get("blue") or {}
    if not red.get("user_id") or not blue.get("user_id"):
        return

    winner_side = room.get("winner_side")
    winner_uid: int | None = None
    if winner_side == "red":
        winner_uid = int(red["user_id"])
    elif winner_side == "blue":
        winner_uid = int(blue["user_id"])

    pool = room.get("selected_pool") or {}
    summary = {
        "room_id": room["room_id"],
        "format_ft": int(room.get("format_ft", 4)),
        "roll_winner": room.get("roll_winner"),
        "protected_slots": room.get("protected_slots", []),
        "banned_slots": room.get("banned_slots", []),
        "rounds": room.get("played_rounds", []),
        "forfeit_by": room.get("forfeit_by"),
    }
    match = ToriiDuelMatch(
        room_code=str(room.get("room_code", "")),
        pool_key=str(room.get("selected_pool_key", "")),
        pool_name=str(pool.get("name", "")),
        format_ft=int(room.get("format_ft", 4)),
        red_user_id=int(red["user_id"]),
        blue_user_id=int(blue["user_id"]),
        red_username=str(red.get("username", "")),
        blue_username=str(blue.get("username", "")),
        red_score=int(room.get("red_score", 0)),
        blue_score=int(room.get("blue_score", 0)),
        winner_user_id=winner_uid,
        status=status,
        summary_json=summary,
        completed_at=utcnow(),
    )
    db.add(match)
    await db.flush()
    match_id = int(match.id or 0)
    await db.commit()
    room["persisted_match_id"] = match_id


def _compute_effective_score(raw_score: int, mod_bucket: str, chosen_fm: str | None, is_tiebreaker: bool) -> tuple[int, bool]:
    """Tournament Freemod rule: playing FM with NM incurs 0.5x score penalty (NOT on TB)."""
    bucket = (mod_bucket or "").upper()
    fm = (chosen_fm or "NM").upper()
    if bucket == "FM" and not is_tiebreaker and fm == "NM":
        return (int(raw_score // 2), True)
    return (int(raw_score), False)


async def _resolve_round(db: Database, redis: Redis, room: dict[str, Any]) -> None:
    results = room.get("round_results") or {}
    slot = room.get("active_slot") or {}
    slot_code = str(room.get("active_slot_code") or slot.get("slot_code") or "")
    mod_bucket = str(slot.get("mod_bucket") or "NM").upper()
    is_tb = bool(room.get("is_tiebreaker"))

    def _default_zero(side: str) -> dict[str, Any]:
        return {
            "side": side,
            "raw_score": 0,
            "effective_score": 0,
            "fm_penalty": False,
            "accuracy": 0.0,
            "max_combo": 0,
            "count_300": 0,
            "count_100": 0,
            "count_50": 0,
            "count_miss": 0,
            "mods": room.get(side, {}).get("fm_mod") or mod_bucket,
            "failed": True,
            "aborted": True,
        }

    red_res = results.get("red") or _default_zero("red")
    blue_res = results.get("blue") or _default_zero("blue")

    red_eff = int(red_res["effective_score"])
    blue_eff = int(blue_res["effective_score"])

    if red_eff > blue_eff:
        round_winner = "red"
    elif blue_eff > red_eff:
        round_winner = "blue"
    elif float(red_res["accuracy"]) > float(blue_res["accuracy"]):
        round_winner = "red"
    elif float(blue_res["accuracy"]) > float(red_res["accuracy"]):
        round_winner = "blue"
    elif int(red_res["max_combo"]) > int(blue_res["max_combo"]):
        round_winner = "red"
    elif int(blue_res["max_combo"]) > int(red_res["max_combo"]):
        round_winner = "blue"
    else:
        round_winner = "tie"

    if round_winner == "red":
        room["red_score"] = int(room.get("red_score", 0)) + 1
    elif round_winner == "blue":
        room["blue_score"] = int(room.get("blue_score", 0)) + 1

    if slot_code and slot_code not in room.get("played_slots", []):
        room.setdefault("played_slots", []).append(slot_code)

    round_summary = {
        "round_number": len(room.get("played_rounds", [])) + 1,
        "slot_code": slot_code,
        "mod_bucket": mod_bucket,
        "is_tiebreaker": is_tb,
        "picked_by": "tb" if is_tb else room.get("last_picker"),
        "artist": slot.get("artist", ""),
        "title": slot.get("title", ""),
        "version": slot.get("version", ""),
        "stars": slot.get("stars", 0.0),
        "red": red_res,
        "blue": blue_res,
        "winner": round_winner,
        "score_diff": abs(red_eff - blue_eff),
        "red_points_after": int(room["red_score"]),
        "blue_points_after": int(room["blue_score"]),
    }
    room.setdefault("played_rounds", []).append(round_summary)
    room["last_round"] = round_summary

    # Reset ready flags so players can skip result early if both click continue
    for side in ("red", "blue"):
        if room.get(side):
            room[side]["ready"] = False

    await redis.delete(_live_key(room["room_id"]))
    _enter_stage(room, "result", RESULT_DURATION)


async def _advance_after_result(db: Database, room: dict[str, Any]) -> None:
    ft = int(room.get("format_ft", 4))
    red_pts = int(room.get("red_score", 0))
    blue_pts = int(room.get("blue_score", 0))

    if red_pts >= ft or blue_pts >= ft:
        room["winner_side"] = "red" if red_pts >= ft else "blue"
        _enter_stage(room, "complete", None)
        await _persist_match_to_db(db, room, status="completed")
        return

    if red_pts == ft - 1 and blue_pts == ft - 1 and not room.get("is_tiebreaker"):
        if _enter_tb_ready(room):
            return

    # If all non-TB slots exhausted, decide by score or TB
    avail = _available_slots_for(room, "pick")
    if not avail:
        if not room.get("is_tiebreaker") and _enter_tb_ready(room):
            return
        room["winner_side"] = "red" if red_pts >= blue_pts else "blue"
        _enter_stage(room, "complete", None)
        await _persist_match_to_db(db, room, status="completed")
        return

    last_picker = room.get("last_picker") or room.get("roll_winner") or "red"
    next_picker = _other_side(last_picker)
    room["next_picker"] = next_picker
    room["current_turn"] = next_picker
    room["active_slot_code"] = None
    room["active_slot"] = None
    room["is_tiebreaker"] = False
    _reset_round_player_flags(room)
    _enter_stage(room, "pick", PICK_DURATION)


async def _advance_if_expired(db: Database, redis: Redis, room: dict[str, Any]) -> bool:
    """Authoritative deadline progression; returns True if room mutated."""
    now = _now_ts()
    stage = room.get("stage")
    deadline = room.get("stage_deadline_at")
    changed = False

    if stage == "playing":
        grace = room.get("finish_grace_deadline_at")
        if grace is not None and now >= float(grace):
            await _resolve_round(db, redis, room)
            return True
        if deadline is not None and now >= float(deadline):
            await _resolve_round(db, redis, room)
            return True
        return False

    if deadline is None or now < float(deadline):
        return False

    if stage == "vote":
        votes = room.get("pool_votes") or {}
        candidates = room.get("vote_candidates") or []
        chosen_key: str | None = None
        v_red = votes.get("red")
        v_blue = votes.get("blue")
        if v_red and v_blue:
            chosen_key = v_red if v_red == v_blue else random.choice([v_red, v_blue])
        elif v_red or v_blue:
            chosen_key = v_red or v_blue
        elif candidates:
            chosen_key = candidates[0]["pool_key"]

        pools = await _load_pools_catalog(db, redis)
        chosen_pool = next((p for p in pools if p["pool_key"] == chosen_key), None) or (pools[0] if pools else None)
        if chosen_pool:
            _start_roll_stage(room, chosen_pool)
            changed = True

    elif stage == "roll":
        _enter_stage(room, "showcase", SHOWCASE_DURATION)
        changed = True

    elif stage == "showcase":
        _begin_draft_after_showcase(room)
        changed = True

    elif stage == "protect":
        avail = _available_slots_for(room, "protect")
        if avail:
            slot_code = avail[0]["slot_code"]
            side = room.get("current_turn") or "red"
            room.setdefault("protected_slots", []).append(slot_code)
            room.setdefault("draft_log", []).append({"type": "protect", "side": side, "slot_code": slot_code, "auto": True})
        q = room.get("protect_queue") or []
        if q:
            q.pop(0)
        if q and _available_slots_for(room, "protect"):
            room["current_turn"] = q[0]
            _enter_stage(room, "protect", PROTECT_DURATION)
        elif (room.get("ban_queue") or []) and _available_slots_for(room, "ban"):
            room["current_turn"] = room["ban_queue"][0]
            _enter_stage(room, "ban", BAN_DURATION)
        else:
            room["current_turn"] = room.get("next_picker") or room.get("roll_winner") or "red"
            _enter_stage(room, "pick", PICK_DURATION)
        changed = True

    elif stage == "ban":
        avail = _available_slots_for(room, "ban")
        if avail:
            slot_code = avail[0]["slot_code"]
            side = room.get("current_turn") or "red"
            room.setdefault("banned_slots", []).append(slot_code)
            room.setdefault("draft_log", []).append({"type": "ban", "side": side, "slot_code": slot_code, "auto": True})
        q = room.get("ban_queue") or []
        if q:
            q.pop(0)
        if q and _available_slots_for(room, "ban"):
            room["current_turn"] = q[0]
            _enter_stage(room, "ban", BAN_DURATION)
        else:
            room["current_turn"] = room.get("next_picker") or room.get("roll_winner") or "red"
            _enter_stage(room, "pick", PICK_DURATION)
        changed = True

    elif stage == "pick":
        avail = _available_slots_for(room, "pick")
        if avail:
            chosen = avail[0]
            side = room.get("current_turn") or "red"
            room["last_picker"] = side
            room.setdefault("draft_log", []).append({"type": "pick", "side": side, "slot_code": chosen["slot_code"], "auto": True})
            _reset_round_player_flags(room)
            if str(chosen.get("mod_bucket", "")).upper() == "FM":
                room["active_slot_code"] = chosen["slot_code"]
                room["active_slot"] = chosen
                _enter_stage(room, "fm_select", FM_SELECT_DURATION)
            else:
                _enter_prepare_for_slot(room, chosen)
            changed = True

    elif stage == "fm_select":
        for side in ("red", "blue"):
            if room.get(side) and not room[side].get("fm_mod"):
                room[side]["fm_mod"] = "NM"
        slot = room.get("active_slot")
        if slot:
            _enter_prepare_for_slot(room, slot)
            changed = True

    elif stage in ("prepare", "tb_ready"):
        _enter_stage(room, "premap", PREMAP_DURATION)
        changed = True

    elif stage == "premap":
        slot = room.get("active_slot") or {}
        length_sec = max(60, int(slot.get("length_seconds") or 180))
        if str(slot.get("mod_bucket", "")).upper() == "DT":
            length_sec = int(length_sec / 1.45) + 30
        _enter_stage(room, "playing", float(length_sec + 120))
        changed = True

    elif stage == "result":
        await _advance_after_result(db, room)
        changed = True

    return changed


async def _generate_unique_code(redis: Redis) -> str:
    for _ in range(16):
        code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(6))
        if not await redis.exists(_code_key(code)):
            return code
    return secrets.token_hex(3).upper()


async def _create_room_internal(
    db: Database,
    redis: Redis,
    host_user: User,
    format_ft: int,
    pool_mode: str,
    pool_key: str | None,
    protect_count: int,
    ban_count: int,
    is_public: bool,
    blue_user: User | None = None,
    auto_start: bool = False,
) -> dict[str, Any]:
    pools = await _load_pools_catalog(db, redis)
    if not pools:
        raise HTTPException(status_code=503, detail="No tournament mappools are available yet")

    ft = max(2, min(6, int(format_ft)))
    mode = "direct" if (pool_mode or "").lower() == "direct" else "vote"
    p_count = max(0, min(2, int(protect_count)))
    b_count = max(0, min(3, int(ban_count)))

    selected_pool: dict[str, Any] | None = None
    if pool_key:
        selected_pool = next((p for p in pools if p["pool_key"] == pool_key), None)
    if mode == "direct" and selected_pool is None:
        selected_pool = pools[0]

    room_id = f"duel_{secrets.token_hex(6)}"
    room_code = await _generate_unique_code(redis)

    red_card = await _build_player_card(db, host_user)
    blue_card = await _build_player_card(db, blue_user) if blue_user is not None else None

    now = _now_ts()
    room: dict[str, Any] = {
        "room_id": room_id,
        "room_code": room_code,
        "version": 0,
        "created_at": round(now, 3),
        "updated_at": round(now, 3),
        "is_public": bool(is_public),
        "format_ft": ft,
        "pool_mode": mode,
        "preferred_pool_key": selected_pool["pool_key"] if selected_pool else "",
        "preferred_pool_name": selected_pool["name"] if selected_pool else "",
        "protect_count": p_count,
        "ban_count": b_count,
        "stage": "lobby",
        "stage_started_at": round(now, 3),
        "stage_deadline_at": None,
        "red": red_card,
        "blue": blue_card,
        "red_score": 0,
        "blue_score": 0,
        "red_roll": 0,
        "blue_roll": 0,
        "roll_winner": None,
        "current_turn": None,
        "next_picker": None,
        "last_picker": None,
        "vote_candidates": [],
        "pool_votes": {},
        "selected_pool_key": selected_pool["pool_key"] if (mode == "direct" and selected_pool) else None,
        "selected_pool": selected_pool if (mode == "direct" and selected_pool) else None,
        "protect_queue": [],
        "ban_queue": [],
        "protected_slots": [],
        "banned_slots": [],
        "played_slots": [],
        "draft_log": [],
        "active_slot_code": None,
        "active_slot": None,
        "is_tiebreaker": False,
        "round_results": {},
        "finish_grace_deadline_at": None,
        "played_rounds": [],
        "last_round": None,
        "winner_side": None,
        "forfeit_by": None,
        "rematch_room_id": None,
        "rematch_room_code": None,
        "persisted_match_id": None,
    }

    if auto_start and blue_card is not None:
        red_card["ready"] = True
        blue_card["ready"] = True
        _start_match_from_lobby(room, pools)

    await _save_room(redis, room, broadcast=True)
    return room


def _start_match_from_lobby(room: dict[str, Any], pools: list[dict[str, Any]]) -> None:
    if room.get("pool_mode") == "direct":
        pool = room.get("selected_pool")
        if not pool:
            pref = room.get("preferred_pool_key")
            pool = next((p for p in pools if p["pool_key"] == pref), None) or pools[0]
        _start_roll_stage(room, pool)
    else:
        # Pick 3 distinct pools for vote (including host preferred pool if set)
        candidates: list[dict[str, Any]] = []
        pref = room.get("preferred_pool_key")
        if pref:
            found = next((p for p in pools if p["pool_key"] == pref), None)
            if found:
                candidates.append(found)
        remaining = [p for p in pools if p["pool_key"] not in {c["pool_key"] for c in candidates}]
        random.shuffle(remaining)
        candidates.extend(remaining[: max(0, 3 - len(candidates))])
        room["vote_candidates"] = [
            {
                "pool_key": c["pool_key"],
                "name": c["name"],
                "event": c["event"],
                "stage": c["stage"],
                "rating": c["rating"],
                "min_stars": c["min_stars"],
                "max_stars": c["max_stars"],
                "avg_stars": c["avg_stars"],
                "cover_url": c["cover_url"],
                "slot_count": c["slot_count"],
            }
            for c in candidates
        ]
        room["pool_votes"] = {}
        _enter_stage(room, "vote", VOTE_DURATION)


# ---------------------------------------------------------------------------
# Request Schemas
# ---------------------------------------------------------------------------


class CreateRoomRequest(BaseModel):
    format_ft: int = Field(default=4, ge=2, le=6)
    pool_mode: str = Field(default="direct")  # "direct" | "vote"
    pool_key: str | None = Field(default=None, max_length=64)
    protect_count: int = Field(default=1, ge=0, le=2)
    ban_count: int = Field(default=2, ge=0, le=3)
    is_public: bool = Field(default=True)
    invite_username: str | None = Field(default=None, max_length=64)


class UpdateRoomSettingsRequest(BaseModel):
    format_ft: int | None = Field(default=None, ge=2, le=6)
    pool_mode: str | None = Field(default=None)
    pool_key: str | None = Field(default=None, max_length=64)
    protect_count: int | None = Field(default=None, ge=0, le=2)
    ban_count: int | None = Field(default=None, ge=0, le=3)
    is_public: bool | None = None


class ReadyRequest(BaseModel):
    ready: bool = True
    download_progress: float | None = Field(default=None, ge=0.0, le=1.0)
    map_ready: bool | None = None


class VotePoolRequest(BaseModel):
    pool_key: str = Field(..., min_length=1, max_length=64)


class DraftActionRequest(BaseModel):
    action: str = Field(..., min_length=3, max_length=16)  # protect | ban | pick
    slot_code: str = Field(..., min_length=2, max_length=16)


class FmModRequest(BaseModel):
    mod: str = Field(..., min_length=2, max_length=12)  # NM | HD | HR | EZ | HDHR | EZHD


class LiveScoreRequest(BaseModel):
    score: int = Field(default=0, ge=0)
    accuracy: float = Field(default=1.0, ge=0.0, le=1.0)
    combo: int = Field(default=0, ge=0)
    max_combo: int = Field(default=0, ge=0)
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    failed: bool = False


class SubmitScoreRequest(BaseModel):
    slot_code: str = Field(..., min_length=2, max_length=16)
    score: int = Field(default=0, ge=0)
    accuracy: float = Field(default=0.0, ge=0.0, le=1.0)
    max_combo: int = Field(default=0, ge=0)
    count_300: int = Field(default=0, ge=0)
    count_100: int = Field(default=0, ge=0)
    count_50: int = Field(default=0, ge=0)
    count_miss: int = Field(default=0, ge=0)
    mods: str = Field(default="NM", max_length=32)
    failed: bool = False
    aborted: bool = False


class QueueJoinRequest(BaseModel):
    format_ft: int = Field(default=4, ge=2, le=6)
    pool_key: str | None = Field(default=None, max_length=64)


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.get("/torii/duels/pools", tags=["Torii Duels"])
async def list_duel_pools(
    db: Database,
    redis: Redis,
    current_user: Annotated[User | None, Security(get_optional_user)] = None,
):
    pools = await _load_pools_catalog(db, redis)
    return {
        "pools": pools,
        "count": len(pools),
        "server_now": round(_now_ts(), 3),
    }


@router.get("/torii/duels/rooms", tags=["Torii Duels"])
async def list_open_duel_rooms(
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    active_room: dict[str, Any] | None = None
    active_room_id = await redis.get(_user_room_key(uid))
    if active_room_id:
        r = await _load_room(redis, active_room_id)
        if r and r.get("stage") not in ("complete", "closed") and _player_side(r, uid) is not None:
            active_room = _public_room_view(r)
        else:
            await redis.delete(_user_room_key(uid))

    room_ids = list(await redis.smembers(OPEN_ROOMS_SET))  # type: ignore[misc]
    open_rooms: list[dict[str, Any]] = []
    stale_ids: list[str] = []
    for rid in room_ids:
        r = await _load_room(redis, rid)
        if not r or r.get("stage") != "lobby" or r.get("blue") is not None or not r.get("is_public", True):
            stale_ids.append(rid)
            continue
        red = r.get("red") or {}
        open_rooms.append(
            {
                "room_id": r["room_id"],
                "room_code": r["room_code"],
                "host_username": red.get("username", ""),
                "host_avatar_url": red.get("avatar_url", ""),
                "host_country_code": red.get("country_code", "XX"),
                "host_pp": red.get("pp", 0.0),
                "format_ft": r.get("format_ft", 4),
                "pool_mode": r.get("pool_mode", "direct"),
                "preferred_pool_key": r.get("preferred_pool_key", ""),
                "preferred_pool_name": r.get("preferred_pool_name", ""),
                "protect_count": r.get("protect_count", 1),
                "ban_count": r.get("ban_count", 2),
                "created_at": r.get("created_at", 0),
            }
        )
    if stale_ids:
        await redis.srem(OPEN_ROOMS_SET, *stale_ids)  # type: ignore[misc]

    open_rooms.sort(key=lambda x: x["created_at"], reverse=True)
    return {
        "open_rooms": open_rooms,
        "active_room": active_room,
        "server_now": round(_now_ts(), 3),
    }


@router.post("/torii/duels/rooms", tags=["Torii Duels"])
async def create_duel_room(
    body: CreateRoomRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    # Cleanly exit any stale lobby the user hosted before creating a new one
    prev_rid = await redis.get(_user_room_key(uid))
    if prev_rid:
        prev = await _load_room(redis, prev_rid)
        if prev and prev.get("stage") == "lobby" and _player_side(prev, uid) == "red" and prev.get("blue") is None:
            prev["stage"] = "closed"
            await _save_room(redis, prev, broadcast=False)
            await redis.delete(_room_key(prev_rid))

    room = await _create_room_internal(
        db=db,
        redis=redis,
        host_user=current_user,
        format_ft=body.format_ft,
        pool_mode=body.pool_mode,
        pool_key=body.pool_key,
        protect_count=body.protect_count,
        ban_count=body.ban_count,
        is_public=body.is_public,
    )

    invited_user_id: int | None = None
    if body.invite_username and body.invite_username.strip():
        target_name = body.invite_username.strip()
        target = (
            await db.exec(select(User).where(User.username == target_name))
        ).first()
        if target is not None and int(target.id) != uid:
            invited_user_id = int(target.id)
            await _publish_ws_event(
                redis,
                [invited_user_id],
                "duel.invite",
                {
                    "room_id": room["room_id"],
                    "room_code": room["room_code"],
                    "from_user_id": uid,
                    "from_username": current_user.username,
                    "format_ft": room["format_ft"],
                    "pool_name": room.get("preferred_pool_name") or "Mappool Vote",
                },
            )

    view = _public_room_view(room)
    view["invited_user_id"] = invited_user_id
    return view


@router.post("/torii/duels/rooms/{code_or_id}/join", tags=["Torii Duels"])
async def join_duel_room(
    code_or_id: str,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    token = code_or_id.strip()
    room_id = token
    if not token.startswith("duel_"):
        resolved = await redis.get(_code_key(token))
        if not resolved:
            raise HTTPException(status_code=404, detail="Duel room code not found")
        room_id = resolved

    uid = int(current_user.id)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room or room.get("stage") == "closed":
            raise HTTPException(status_code=404, detail="Duel room not found or closed")

        existing_side = _player_side(room, uid)
        if existing_side is not None:
            return _public_room_view(room)

        if room.get("stage") != "lobby":
            raise HTTPException(status_code=409, detail="Match has already started")
        if room.get("blue") is not None:
            raise HTTPException(status_code=409, detail="Room is already full")

        room["blue"] = await _build_player_card(db, current_user)
        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/settings", tags=["Torii Duels"])
async def update_duel_room_settings(
    room_id: str,
    body: UpdateRoomSettingsRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    pools = await _load_pools_catalog(db, redis)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        if _player_side(room, uid) != "red":
            raise HTTPException(status_code=403, detail="Only the room host can update settings")
        if room.get("stage") != "lobby":
            raise HTTPException(status_code=409, detail="Cannot edit settings after match start")

        if body.format_ft is not None:
            room["format_ft"] = max(2, min(6, int(body.format_ft)))
        if body.pool_mode is not None:
            room["pool_mode"] = "direct" if body.pool_mode.lower() == "direct" else "vote"
        if body.protect_count is not None:
            room["protect_count"] = max(0, min(2, int(body.protect_count)))
        if body.ban_count is not None:
            room["ban_count"] = max(0, min(3, int(body.ban_count)))
        if body.is_public is not None:
            room["is_public"] = bool(body.is_public)
        if body.pool_key is not None:
            found = next((p for p in pools if p["pool_key"] == body.pool_key), None)
            if found:
                room["preferred_pool_key"] = found["pool_key"]
                room["preferred_pool_name"] = found["name"]
                if room["pool_mode"] == "direct":
                    room["selected_pool_key"] = found["pool_key"]
                    room["selected_pool"] = found
        if room["pool_mode"] == "vote":
            room["selected_pool_key"] = None
            room["selected_pool"] = None
        elif room["pool_mode"] == "direct" and not room.get("selected_pool") and pools:
            fallback = next((p for p in pools if p["pool_key"] == room.get("preferred_pool_key")), None) or pools[0]
            room["selected_pool_key"] = fallback["pool_key"]
            room["selected_pool"] = fallback
            room["preferred_pool_key"] = fallback["pool_key"]
            room["preferred_pool_name"] = fallback["name"]

        # Unready blue when settings change so both confirm
        if room.get("blue"):
            room["blue"]["ready"] = False

        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.get("/torii/duels/rooms/{room_id}", tags=["Torii Duels"])
async def get_duel_room(
    room_id: str,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    room = await _load_room(redis, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    now = _now_ts()
    deadline = room.get("stage_deadline_at")
    grace = room.get("finish_grace_deadline_at")
    needs_tick = (deadline is not None and now >= float(deadline)) or (grace is not None and now >= float(grace))
    if needs_tick:
        async with _room_lock(redis, room_id):
            room = await _load_room(redis, room_id)
            if not room:
                raise HTTPException(status_code=404, detail="Room not found")
            if await _advance_if_expired(db, redis, room):
                await _save_room(redis, room, broadcast=True)

    return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/ready", tags=["Torii Duels"])
async def set_duel_ready(
    room_id: str,
    body: ReadyRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    pools = await _load_pools_catalog(db, redis)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        side = _player_side(room, uid)
        if side is None:
            raise HTTPException(status_code=403, detail="You are not in this room")

        await _advance_if_expired(db, redis, room)

        stage = room["stage"]
        player = room[side]
        if body.download_progress is not None:
            player["download_progress"] = round(float(body.download_progress), 3)
        if body.map_ready is not None:
            player["map_ready"] = bool(body.map_ready)
        player["ready"] = bool(body.ready)

        other = room.get(_other_side(side))
        both_ready = bool(player.get("ready")) and other is not None and bool(other.get("ready"))

        if stage == "lobby":
            if both_ready:
                _start_match_from_lobby(room, pools)
        elif stage in ("prepare", "tb_ready"):
            if both_ready:
                _enter_stage(room, "premap", PREMAP_DURATION)
        elif stage == "result":
            if both_ready:
                await _advance_after_result(db, room)

        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/vote", tags=["Torii Duels"])
async def vote_duel_pool(
    room_id: str,
    body: VotePoolRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    pools = await _load_pools_catalog(db, redis)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        side = _player_side(room, uid)
        if side is None:
            raise HTTPException(status_code=403, detail="You are not in this room")
        if room["stage"] != "vote":
            return _public_room_view(room)

        valid_keys = {c["pool_key"] for c in room.get("vote_candidates", [])}
        if valid_keys and body.pool_key not in valid_keys:
            raise HTTPException(status_code=400, detail="Pool is not in vote candidates")

        votes = room.setdefault("pool_votes", {})
        votes[side] = body.pool_key

        if votes.get("red") and votes.get("blue"):
            chosen_key = votes["red"] if votes["red"] == votes["blue"] else random.choice([votes["red"], votes["blue"]])
            chosen_pool = next((p for p in pools if p["pool_key"] == chosen_key), None) or pools[0]
            _start_roll_stage(room, chosen_pool)

        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/action", tags=["Torii Duels"])
async def duel_draft_action(
    room_id: str,
    body: DraftActionRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    action = body.action.strip().lower()
    slot_code = body.slot_code.strip().upper()

    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        side = _player_side(room, uid)
        if side is None:
            raise HTTPException(status_code=403, detail="You are not in this room")

        await _advance_if_expired(db, redis, room)

        stage = room["stage"]
        if stage != action:
            raise HTTPException(status_code=409, detail=f"Expected stage '{action}', currently '{stage}'")
        if room.get("current_turn") != side:
            raise HTTPException(status_code=409, detail="It is not your turn")

        avail = _available_slots_for(room, action)
        slot = next((s for s in avail if str(s["slot_code"]).upper() == slot_code), None)
        if slot is None:
            raise HTTPException(status_code=400, detail=f"Slot {slot_code} is not available for {action}")

        if action == "protect":
            room.setdefault("protected_slots", []).append(slot_code)
            room.setdefault("draft_log", []).append({"type": "protect", "side": side, "slot_code": slot_code, "auto": False})
            q = room.get("protect_queue") or []
            if q:
                q.pop(0)
            if q and _available_slots_for(room, "protect"):
                room["current_turn"] = q[0]
                _enter_stage(room, "protect", PROTECT_DURATION)
            elif (room.get("ban_queue") or []) and _available_slots_for(room, "ban"):
                room["current_turn"] = room["ban_queue"][0]
                _enter_stage(room, "ban", BAN_DURATION)
            else:
                room["current_turn"] = room.get("next_picker") or room.get("roll_winner") or "red"
                _enter_stage(room, "pick", PICK_DURATION)

        elif action == "ban":
            room.setdefault("banned_slots", []).append(slot_code)
            room.setdefault("draft_log", []).append({"type": "ban", "side": side, "slot_code": slot_code, "auto": False})
            q = room.get("ban_queue") or []
            if q:
                q.pop(0)
            if q and _available_slots_for(room, "ban"):
                room["current_turn"] = q[0]
                _enter_stage(room, "ban", BAN_DURATION)
            else:
                room["current_turn"] = room.get("next_picker") or room.get("roll_winner") or "red"
                _enter_stage(room, "pick", PICK_DURATION)

        elif action == "pick":
            room["last_picker"] = side
            room.setdefault("draft_log", []).append({"type": "pick", "side": side, "slot_code": slot_code, "auto": False})
            _reset_round_player_flags(room)
            if str(slot.get("mod_bucket", "")).upper() == "FM":
                room["active_slot_code"] = slot_code
                room["active_slot"] = slot
                _enter_stage(room, "fm_select", FM_SELECT_DURATION)
            else:
                _enter_prepare_for_slot(room, slot)
        else:
            raise HTTPException(status_code=400, detail="Unsupported action")

        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/fm-mod", tags=["Torii Duels"])
async def select_fm_mod(
    room_id: str,
    body: FmModRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    chosen = body.mod.strip().upper()
    if chosen not in VALID_FM_MODS:
        raise HTTPException(status_code=400, detail=f"Invalid freemod option: {chosen}")

    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        side = _player_side(room, uid)
        if side is None:
            raise HTTPException(status_code=403, detail="You are not in this room")

        await _advance_if_expired(db, redis, room)

        stage = room["stage"]
        if stage not in ("fm_select", "tb_ready"):
            return _public_room_view(room)

        room[side]["fm_mod"] = chosen

        if stage == "fm_select":
            other = room.get(_other_side(side))
            if other and other.get("fm_mod"):
                slot = room.get("active_slot")
                if slot:
                    _enter_prepare_for_slot(room, slot)

        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/live-score", tags=["Torii Duels"])
async def report_live_score(
    room_id: str,
    body: LiveScoreRequest,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    """Lock-free O(1) live telemetry during active map gameplay (called every ~1s)."""
    uid = int(current_user.id)
    room = await _load_room(redis, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    side = _player_side(room, uid)
    if side is None:
        raise HTTPException(status_code=403, detail="You are not in this room")

    slot = room.get("active_slot") or {}
    mod_bucket = str(slot.get("mod_bucket") or "NM").upper()
    is_tb = bool(room.get("is_tiebreaker"))
    eff_score, _ = _compute_effective_score(body.score, mod_bucket, room[side].get("fm_mod"), is_tb)

    lkey = _live_key(room_id)
    mine = json.dumps(
        {
            "score": eff_score,
            "raw_score": int(body.score),
            "accuracy": round(float(body.accuracy), 4),
            "combo": int(body.combo),
            "max_combo": int(body.max_combo),
            "progress": round(float(body.progress), 3),
            "failed": bool(body.failed),
            "ts": round(_now_ts(), 2),
        },
        separators=(",", ":"),
    )
    await redis.hset(lkey, side, mine)  # type: ignore[misc]
    await redis.expire(lkey, 600)

    other_side = _other_side(side)
    other_raw = await redis.hget(lkey, other_side)  # type: ignore[misc]
    opp: dict[str, Any] = {
        "score": 0,
        "accuracy": 1.0,
        "combo": 0,
        "max_combo": 0,
        "progress": 0.0,
        "failed": False,
        "finished": other_side in (room.get("round_results") or {}),
    }
    if other_raw:
        try:
            parsed = json.loads(other_raw)
            opp.update(parsed)
        except Exception:
            pass
    if other_side in (room.get("round_results") or {}):
        res = room["round_results"][other_side]
        opp["score"] = int(res.get("effective_score", opp["score"]))
        opp["accuracy"] = float(res.get("accuracy", opp["accuracy"]))
        opp["max_combo"] = int(res.get("max_combo", opp["max_combo"]))
        opp["finished"] = True

    return {
        "stage": room["stage"],
        "version": int(room.get("version", 0)),
        "opponent": opp,
    }


@router.post("/torii/duels/rooms/{room_id}/submit-score", tags=["Torii Duels"])
async def submit_duel_score(
    room_id: str,
    body: SubmitScoreRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        side = _player_side(room, uid)
        if side is None:
            raise HTTPException(status_code=403, detail="You are not in this room")

        if room["stage"] not in ("playing", "premap"):
            return _public_room_view(room)

        slot = room.get("active_slot") or {}
        active_code = str(room.get("active_slot_code") or "").upper()
        if active_code and body.slot_code.strip().upper() != active_code:
            return _public_room_view(room)

        mod_bucket = str(slot.get("mod_bucket") or "NM").upper()
        is_tb = bool(room.get("is_tiebreaker"))
        fm_mod = room[side].get("fm_mod")
        raw_score = 0 if body.aborted else int(body.score)
        eff_score, fm_penalty = _compute_effective_score(raw_score, mod_bucket, fm_mod, is_tb)

        results = room.setdefault("round_results", {})
        results[side] = {
            "side": side,
            "raw_score": raw_score,
            "effective_score": eff_score,
            "fm_penalty": fm_penalty,
            "accuracy": round(float(body.accuracy), 4),
            "max_combo": int(body.max_combo),
            "count_300": int(body.count_300),
            "count_100": int(body.count_100),
            "count_50": int(body.count_50),
            "count_miss": int(body.count_miss),
            "mods": (body.mods or fm_mod or mod_bucket).upper(),
            "failed": bool(body.failed),
            "aborted": bool(body.aborted),
            "submitted_at": round(_now_ts(), 3),
        }

        if "red" in results and "blue" in results:
            await _resolve_round(db, redis, room)
        elif room.get("finish_grace_deadline_at") is None:
            room["finish_grace_deadline_at"] = round(_now_ts() + FINISH_GRACE_DURATION, 3)

        await _save_room(redis, room, broadcast=True)
        return _public_room_view(room)


@router.post("/torii/duels/rooms/{room_id}/leave", tags=["Torii Duels"])
async def leave_duel_room(
    room_id: str,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            await redis.delete(_user_room_key(uid))
            return {"ok": True}
        side = _player_side(room, uid)
        if side is None:
            return {"ok": True}

        stage = room["stage"]
        if stage == "lobby":
            await redis.delete(_user_room_key(uid))
            if side == "blue":
                room["blue"] = None
                if room.get("red"):
                    room["red"]["ready"] = False
                await _save_room(redis, room, broadcast=True)
            else:
                if room.get("blue") is not None:
                    room["red"] = room["blue"]
                    room["red"]["ready"] = False
                    room["blue"] = None
                    await _save_room(redis, room, broadcast=True)
                else:
                    room["stage"] = "closed"
                    await _save_room(redis, room, broadcast=False)
                    await redis.delete(_room_key(room_id))
                    await redis.delete(_code_key(room["room_code"]))
            return {"ok": True}

        if stage not in ("complete", "closed"):
            other_side = _other_side(side)
            room["forfeit_by"] = side
            room["winner_side"] = other_side
            _enter_stage(room, "complete", None)
            await _persist_match_to_db(db, room, status="forfeit")
            await _save_room(redis, room, broadcast=True)

        return {"ok": True, "room": _public_room_view(room)}


@router.post("/torii/duels/rooms/{room_id}/rematch", tags=["Torii Duels"])
async def rematch_duel_room(
    room_id: str,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    async with _room_lock(redis, room_id):
        room = await _load_room(redis, room_id)
        if not room:
            raise HTTPException(status_code=404, detail="Room not found")
        side = _player_side(room, uid)
        if side is None:
            raise HTTPException(status_code=403, detail="You are not in this room")

        existing_rematch = room.get("rematch_room_id")
        if existing_rematch:
            rematch = await _load_room(redis, existing_rematch)
            if rematch and rematch.get("stage") != "closed":
                # Auto-join caller if they are the opponent
                if _player_side(rematch, uid) is None and rematch.get("blue") is None and rematch["stage"] == "lobby":
                    rematch["blue"] = await _build_player_card(db, current_user)
                    await _save_room(redis, rematch, broadcast=True)
                return _public_room_view(rematch)

        new_room = await _create_room_internal(
            db=db,
            redis=redis,
            host_user=current_user,
            format_ft=int(room.get("format_ft", 4)),
            pool_mode=str(room.get("pool_mode", "direct")),
            pool_key=room.get("preferred_pool_key") or room.get("selected_pool_key"),
            protect_count=int(room.get("protect_count", 1)),
            ban_count=int(room.get("ban_count", 2)),
            is_public=bool(room.get("is_public", True)),
        )
        room["rematch_room_id"] = new_room["room_id"]
        room["rematch_room_code"] = new_room["room_code"]
        await _save_room(redis, room, broadcast=True)
        return _public_room_view(new_room)


@router.post("/torii/duels/queue/join", tags=["Torii Duels"])
async def join_duel_queue(
    body: QueueJoinRequest,
    db: Database,
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    uid = int(current_user.id)
    now = _now_ts()

    # Check if already matched in an active room
    existing_rid = await redis.get(_user_room_key(uid))
    if existing_rid:
        r = await _load_room(redis, existing_rid)
        if r and r.get("stage") not in ("complete", "closed") and _player_side(r, uid) is not None:
            return {"status": "matched", "room": _public_room_view(r)}

    async with _room_lock(redis, "__queue__"):
        entries = await redis.hgetall(QUEUE_HASH_KEY)  # type: ignore[misc]
        matched_uid: int | None = None
        matched_entry: dict[str, Any] | None = None
        expired_uids: list[str] = []

        for k, v in entries.items():
            try:
                info = json.loads(v)
            except Exception:
                expired_uids.append(k)
                continue
            if now - float(info.get("joined_at", 0)) > QUEUE_ENTRY_TTL_SECONDS:
                expired_uids.append(k)
                continue
            if int(k) == uid:
                continue
            matched_uid = int(k)
            matched_entry = info
            break

        if expired_uids:
            await redis.hdel(QUEUE_HASH_KEY, *expired_uids)  # type: ignore[misc]

        if matched_uid is not None and matched_entry is not None:
            await redis.hdel(QUEUE_HASH_KEY, str(matched_uid), str(uid))  # type: ignore[misc]
            other_user = (await db.exec(select(User).where(User.id == matched_uid))).first()
            if other_user is not None:
                room = await _create_room_internal(
                    db=db,
                    redis=redis,
                    host_user=other_user,
                    format_ft=int(matched_entry.get("format_ft", body.format_ft)),
                    pool_mode="vote",
                    pool_key=body.pool_key or matched_entry.get("pool_key"),
                    protect_count=1,
                    ban_count=2,
                    is_public=False,
                    blue_user=current_user,
                    auto_start=True,
                )
                return {"status": "matched", "room": _public_room_view(room)}

        await redis.hset(  # type: ignore[misc]
            QUEUE_HASH_KEY,
            str(uid),
            json.dumps(
                {
                    "user_id": uid,
                    "username": current_user.username,
                    "format_ft": int(body.format_ft),
                    "pool_key": body.pool_key,
                    "joined_at": round(now, 2),
                },
                separators=(",", ":"),
            ),
        )
        queue_size = int(await redis.hlen(QUEUE_HASH_KEY))  # type: ignore[misc]
        return {"status": "searching", "queue_size": queue_size}


@router.post("/torii/duels/queue/leave", tags=["Torii Duels"])
async def leave_duel_queue(
    redis: Redis,
    current_user: Annotated[User, Security(get_current_user)],
):
    await redis.hdel(QUEUE_HASH_KEY, str(int(current_user.id)))  # type: ignore[misc]
    return {"ok": True}


@router.get("/torii/duels/history", tags=["Torii Duels"])
async def get_duel_history(
    db: Database,
    current_user: Annotated[User, Security(get_current_user)],
    limit: int = Query(default=20, ge=1, le=50),
):
    uid = int(current_user.id)
    rows = (
        await db.exec(
            select(ToriiDuelMatch)
            .where(or_(ToriiDuelMatch.red_user_id == uid, ToriiDuelMatch.blue_user_id == uid))
            .order_by(desc(col(ToriiDuelMatch.created_at)))
            .limit(limit)
        )
    ).all()

    matches = []
    for m in rows:
        matches.append(
            {
                "id": int(m.id or 0),
                "room_code": m.room_code,
                "pool_key": m.pool_key,
                "pool_name": _sanitize_brand(m.pool_name),
                "format_ft": int(m.format_ft),
                "red_user_id": int(m.red_user_id),
                "blue_user_id": int(m.blue_user_id),
                "red_username": m.red_username,
                "blue_username": m.blue_username,
                "red_score": int(m.red_score),
                "blue_score": int(m.blue_score),
                "winner_user_id": int(m.winner_user_id) if m.winner_user_id is not None else None,
                "status": m.status,
                "created_at": m.created_at.isoformat() if m.created_at else None,
                "completed_at": m.completed_at.isoformat() if m.completed_at else None,
            }
        )
    return {"matches": matches}
