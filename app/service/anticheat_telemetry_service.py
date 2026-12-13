"""Telemetry parser, throttled profile persistence, deep peripheral ingest, and OTD plugin catalog logic."""

from __future__ import annotations

import base64
import hashlib
import io
import json
import os
import urllib.parse
import zipfile
import zlib
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx

from app.database.anticheat_telemetry import (
    OtdPluginCatalog,
    OtdPluginSample,
    ScoreRawHidTelemetry,
    UserAnticheatProfile,
)
from app.database.user import User
from app.dependencies.database import with_db
from app.log import log
from app.service import hwid_tracker, otd_dll_dissector
from app.utils import utcnow

from sqlmodel import col, select

if TYPE_CHECKING:
    from redis.asyncio import Redis
    from sqlmodel.ext.asyncio.session import AsyncSession

logger = log("AnticheatTelemetry")

_SYNC_THROTTLE_SECONDS = 300

_CRITICAL_INTEGRITY = {
    "speedhack_dll",
    "cheat_module",
    "harmony",
    "monomod",
    "minhook",
    "melonloader",
    "bepinex",
    "doorstop_proxy",
    "hook_framework",
    "kernel_mouse_inject",
}

_WARNING_INTEGRITY = {
    "interception_driver",
    "debugger_attached",
}

# Verified SHA-256 16-char prefixes of prohibited OTD cheat / StopAssist binaries -> automatic RED ("banned")
_BANNED_OTD_HASHES: dict[str, dict[str, str]] = {
    "ee909d2dc46c59f1": {
        "dll_name": "RawStopAssistV09",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.9.0 - Restart Hold)",
    },
    "5891ed02bd0c77b0": {
        "dll_name": "RawStopAssistV08",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.8.0 - Micro Restart)",
    },
    "8799482801314c7b": {
        "dll_name": "RawStopAssistV07",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.7.0 - Stop-Only Assistance)",
    },
    "169988fcea9290b7": {
        "dll_name": "RawStopAssistV06",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.6.0 - Hold & Recovery Control)",
    },
    "9bb20796d7812063": {
        "dll_name": "RawStopAssistV05",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.5.0 - Strength & Flow Aim)",
    },
    "7934d01fc47c89f4": {
        "dll_name": "RawStopAssistV04",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.4.0 - Restart Timing Overhaul)",
    },
    "addec6c669965422": {
        "dll_name": "RawStopAssist",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.3.2 - Shorter Recovery)",
    },
    "25d60002759a8bef": {
        "dll_name": "RawStopAssist",
        "note": "AUTO-BANNED (RED): Prohibited OTD Stop-Assist (denwii RAW Stop Assist v0.3.1 - Initial Release)",
    },
}

_BANNED_OTD_KEYWORDS = (
    "rawstopassist",
    "stopassist",
    "stop_assist",
    "stop-assist",
    "aimassistplugin",
    "aimassist",
    "aim_assist",
    "aim-assist",
    "aimbot",
    "autoaim",
    "targetsnap",
    "targetpull",
    "circlemagnet",
    "notesnap",
    "relaxplugin",
    "autorelax",
    "triggerbot",
    "timewarp",
    "otdhardwaremouse",
    "osussist",
    "freedomcheat",
    "maplecheat",
    "aikacheat",
)

_SUSPICIOUS_OTD_KEYWORDS = (
    "magnet",
    "snapfilter",
    "relax",
    "autoplay",
    "autobot",
    "maple",
    "aika",
    "cheat",
)

_RISK_ORDER = {"clean": 0, "review": 1, "suspicious": 2, "critical": 3}

_OFFICIAL_HASHES_PATH = Path(__file__).with_name("otd_official_hashes.json")
_OFFICIAL_OTD_HASHES: dict[str, dict[str, Any]] = {}


def _load_official_otd_hashes() -> dict[str, dict[str, Any]]:
    global _OFFICIAL_OTD_HASHES
    if _OFFICIAL_OTD_HASHES:
        return _OFFICIAL_OTD_HASHES
    try:
        if _OFFICIAL_HASHES_PATH.is_file():
            raw = json.loads(_OFFICIAL_HASHES_PATH.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                _OFFICIAL_OTD_HASHES = {str(k).strip().lower(): v for k, v in raw.items() if isinstance(v, dict)}
    except Exception as exc:
        logger.warning(f"Failed to load otd_official_hashes.json: {exc}")
    return _OFFICIAL_OTD_HASHES


def get_official_otd_info(sha_prefix: str | None) -> dict[str, Any] | None:
    """Look up an OTD plugin DLL strictly by its 16-char SHA-256 hex prefix (never by name)."""
    if not sha_prefix:
        return None
    cleaned = str(sha_prefix).strip().lower()
    if cleaned.startswith("sha:"):
        cleaned = cleaned[4:]
    if len(cleaned) < 16 or any(c not in "0123456789abcdef" for c in cleaned[:16]):
        return None
    return _load_official_otd_hashes().get(cleaned[:16])


def is_official_otd_plugin_name(name: str | None) -> bool:
    """Return True if display name matches an official DLL name (used to detect hash-mismatch spoofing)."""
    low = (name or "").strip().lower()
    if not low:
        return False
    return any(str(v.get("dll_name") or "").lower() == low for v in _load_official_otd_hashes().values())


def format_official_otd_note(info: dict[str, Any]) -> str:
    pname = info.get("plugin_name") or info.get("dll_name") or "OTD Plugin"
    ver = info.get("version") or "?"
    owner = info.get("owner") or "OpenTabletDriver"
    return f"Official OTD Plugin Manager: {pname} v{ver} (by {owner})"


def get_banned_otd_info(sha_prefix: str | None) -> dict[str, str] | None:
    """Look up a known prohibited OTD plugin DLL strictly by its 16-char SHA-256 hex prefix."""
    if not sha_prefix:
        return None
    cleaned = str(sha_prefix).strip().lower()
    if cleaned.startswith("sha:"):
        cleaned = cleaned[4:]
    if len(cleaned) < 16 or any(c not in "0123456789abcdef" for c in cleaned[:16]):
        return None
    return _BANNED_OTD_HASHES.get(cleaned[:16])


def _is_banned_otd_name(name: str) -> bool:
    low = (name or "").strip().lower()
    return any(kw in low for kw in _BANNED_OTD_KEYWORDS)


def _is_suspicious_otd_name(name: str) -> bool:
    low = (name or "").strip().lower()
    return _is_banned_otd_name(low) or any(kw in low for kw in _SUSPICIOUS_OTD_KEYWORDS)


def parse_env_header(env_str: str | None) -> dict[str, Any]:
    """Parse X-Torii-Env into structured fields (tablet, area, disp, audio, otd, otdf, integ, os)."""
    parsed: dict[str, Any] = {
        "tablet_model": None,
        "tablet_area": None,
        "display_hz": None,
        "audio_offset_ms": None,
        "otd_plugins": [],
        "otd_filters": [],
        "integrity_signals": [],
        "platform": None,
    }
    if not env_str:
        return parsed

    for part in env_str.split("|"):
        if part.startswith("tablet="):
            for sub in part.split(";"):
                if sub.startswith("tablet="):
                    val = urllib.parse.unquote_plus(sub[7:]).strip()
                    if val:
                        parsed["tablet_model"] = val[:160]
                elif sub.startswith("area="):
                    val = urllib.parse.unquote_plus(sub[5:]).strip()
                    if val:
                        parsed["tablet_area"] = val[:64]
        elif part.startswith("disp="):
            if "@" in part:
                try:
                    parsed["display_hz"] = int(float(part.split("@", 1)[1]))
                except Exception:
                    pass
        elif part.startswith("audio="):
            try:
                parsed["audio_offset_ms"] = int(float(part[6:]))
            except Exception:
                pass
        elif part.startswith("os="):
            val = urllib.parse.unquote_plus(part[3:]).strip()
            if val:
                parsed["platform"] = val[:32]
        elif part.startswith("otd="):
            items: list[dict[str, Any]] = []
            seen_keys: set[str] = set()
            for raw_item in part[4:].split(","):
                cleaned = urllib.parse.unquote_plus(raw_item.strip())
                if not cleaned:
                    continue
                if ":" in cleaned:
                    name_part, hash_part = cleaned.rsplit(":", 1)
                    name_part = name_part.strip()[:160]
                    hash_part = hash_part.strip().lower()[:64]
                    if len(hash_part) < 8 or any(c not in "0123456789abcdef" for c in hash_part):
                        hash_part = ""
                else:
                    name_part = cleaned[:160]
                    hash_part = ""
                if not name_part:
                    continue
                key = f"sha:{hash_part}" if hash_part else f"name:{name_part.lower()}"
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                items.append({
                    "name": name_part,
                    "hash": hash_part or None,
                    "key": key,
                })
            parsed["otd_plugins"] = items[:64]
        elif part.startswith("otdf="):
            filters: list[str] = []
            seen_f: set[str] = set()
            for raw_f in part[5:].split(","):
                cleaned = urllib.parse.unquote_plus(raw_f.strip())[:120]
                if cleaned and cleaned.lower() not in seen_f:
                    seen_f.add(cleaned.lower())
                    filters.append(cleaned)
            parsed["otd_filters"] = filters[:32]
        elif part.startswith("integ="):
            sigs: list[str] = []
            seen_s: set[str] = set()
            for raw_s in part[6:].split(","):
                cleaned = urllib.parse.unquote_plus(raw_s.strip()).lower()[:64]
                if cleaned and cleaned not in seen_s:
                    seen_s.add(cleaned)
                    sigs.append(cleaned)
            parsed["integrity_signals"] = sigs[:32]

    return parsed


def compute_risk(
    profile: UserAnticheatProfile,
    catalog_statuses: dict[str, str],
    preserve_raw_hid_tag: bool = True,
) -> tuple[str, list[str]]:
    """Compute (risk_level, risk_tags) for a user's anti-cheat profile."""
    level = "clean"
    tags: list[str] = []

    def bump(target: str, tag: str) -> None:
        nonlocal level
        if _RISK_ORDER[target] > _RISK_ORDER[level]:
            level = target
        if tag not in tags:
            tags.append(tag)

    if profile.authguard_trap_flags:
        bump("critical", "authguard_trap")
    if profile.authguard_hook_classes:
        bump("critical", "authguard_hook")
    elif profile.authguard_signals:
        bump("suspicious", "authguard_signal")

    for sig in profile.integrity_signals or []:
        low = str(sig).lower()
        if low in _CRITICAL_INTEGRITY:
            bump("critical", "integrity_tamper")
        elif low in _WARNING_INTEGRITY:
            bump("suspicious", "integrity_warning")

    for plug in profile.otd_plugins or []:
        key = str(plug.get("key") or "")
        name = str(plug.get("name") or "")
        raw_h = str(plug.get("hash") or (key[4:] if key.startswith("sha:") else ""))
        if key.startswith("sha:"):
            st = catalog_statuses.get(key)
            if st is None:
                name_st = catalog_statuses.get(f"name:{name.lower()}")
                if name_st in {"banned", "suspicious"}:
                    st = name_st
        else:
            st = catalog_statuses.get(key) or catalog_statuses.get(f"name:{name.lower()}")
        if st == "banned" or (st != "approved" and (get_banned_otd_info(raw_h) is not None or _is_banned_otd_name(name))):
            bump("critical", "otd_banned")
        elif st == "suspicious" or (st != "approved" and _is_suspicious_otd_name(name)):
            bump("suspicious", "otd_suspicious")

    for flt in profile.otd_filters or []:
        f_str = str(flt)
        if _is_banned_otd_name(f_str):
            bump("critical", "otd_banned")
        elif _is_suspicious_otd_name(f_str):
            bump("suspicious", "otd_suspicious")

    for fd in profile.otd_filter_details or []:
        fname = str(fd.get("name") or "")
        fpath = str(fd.get("full_path") or "")
        src = str(fd.get("source") or "")
        phash = str(fd.get("plugin_hash") or "")
        pdll = str(fd.get("plugin_dll") or "")
        st_fd = None
        if phash:
            st_fd = catalog_statuses.get(f"sha:{phash.lower()}")
        elif pdll:
            st_fd = catalog_statuses.get(f"name:{pdll.lower()}")

        if (
            st_fd == "banned"
            or (
                st_fd != "approved"
                and (
                    get_banned_otd_info(phash) is not None
                    or _is_banned_otd_name(fname)
                    or _is_banned_otd_name(fpath)
                    or _is_banned_otd_name(pdll)
                )
            )
        ):
            bump("critical", "otd_banned")
        elif st_fd == "suspicious" or (st_fd != "approved" and (_is_suspicious_otd_name(fname) or _is_suspicious_otd_name(fpath))):
            bump("suspicious", "otd_suspicious")
        if src == "unknown_source":
            bump("suspicious", "otd_unknown_source")
        if fd.get("live_unsaved") and src != "builtin":
            off_fd = get_official_otd_info(phash) if phash else None
            if off_fd is None:
                bump("suspicious", "otd_unsaved_ram")

    for drv in profile.detected_drivers or []:
        drv_id = str(drv.get("id") or "").lower()
        if drv.get("suspicious"):
            if drv_id in {"vmulti", "interception"}:
                bump("suspicious", "virtual_hid_driver")
            else:
                bump("review", "input_remapper")

    for hid in profile.hid_devices or []:
        if hid.get("virtual_or_suspicious"):
            bump("suspicious", "virtual_hid_driver")

    if preserve_raw_hid_tag and "raw_hid_anomaly" in (profile.risk_tags or []):
        bump("suspicious", "raw_hid_anomaly")

    local_miss_cnt = int(getattr(profile, "local_missing_replay_count", 0) or 0)
    no_rep_cnt = int(getattr(profile, "no_replay_count", 0) or 0)
    if local_miss_cnt >= 2:
        bump("critical", "local_replay_missing")
    elif local_miss_cnt == 1:
        bump("suspicious", "local_replay_missing")

    if no_rep_cnt >= 5:
        bump("suspicious", "no_replay_spam")
    elif no_rep_cnt >= 2:
        bump("review", "no_replay_spam")

    if profile.hw_evasion_score >= 70:
        bump("critical", "hw_evasion")
    elif profile.hw_evasion_score >= 35:
        bump("suspicious", "hw_review")

    if profile.banned_peer_ids:
        bump("critical", "banned_peer")
    elif len(profile.correlated_user_ids or []) >= 3:
        bump("review", "multi_account")

    return level, tags


async def ensure_otd_catalog_entries(
    db: "AsyncSession",
    plugins: list[dict[str, Any]],
) -> dict[str, str]:
    """Ensure every observed OTD plugin exists in otd_plugin_catalog and return {key: status}."""
    if not plugins:
        return {}

    keys = list({str(p["key"]) for p in plugins if p.get("key")})
    name_keys = list({f"name:{str(p['name']).lower()}" for p in plugins if p.get("name")})
    lookup_keys = list(set(keys + name_keys))

    existing_rows = (
        await db.exec(select(OtdPluginCatalog).where(OtdPluginCatalog.plugin_key.in_(lookup_keys)))
    ).all()
    now = utcnow()
    mutated = False
    status_map: dict[str, str] = {}
    for r in existing_rows:
        raw_r_hash = r.sha256_prefix or (r.plugin_key[4:] if r.plugin_key.startswith("sha:") else None)
        off = get_official_otd_info(raw_r_hash)
        ban_info = get_banned_otd_info(raw_r_hash)
        if r.updated_by is None:
            if off and r.status == "unknown":
                r.status = "approved"
                r.notes = format_official_otd_note(off)
                r.updated_at = now
                mutated = True
            elif (ban_info is not None or (off is None and _is_banned_otd_name(r.display_name))) and r.status in {"unknown", "suspicious"}:
                r.status = "banned"
                if ban_info and not r.notes:
                    r.notes = ban_info["note"]
                elif ban_info:
                    r.notes = ban_info["note"]
                elif not r.notes:
                    r.notes = f"AUTO-BANNED (RED): Prohibited cheat/StopAssist identifier in '{r.display_name}'"
                r.updated_at = now
                mutated = True
        status_map[r.plugin_key] = r.status

    for plug in plugins:
        key = str(plug.get("key") or "")
        name = str(plug.get("name") or "")
        if not key or not name or key in status_map:
            continue
        raw_hash = plug.get("hash") or (key[4:] if key.startswith("sha:") else None)
        off = get_official_otd_info(raw_hash)
        ban_info = get_banned_otd_info(raw_hash)
        if off is not None:
            initial_status = "approved"
            initial_notes = format_official_otd_note(off)
        elif ban_info is not None:
            initial_status = "banned"
            initial_notes = ban_info["note"]
        elif _is_banned_otd_name(name):
            initial_status = "banned"
            initial_notes = f"AUTO-BANNED (RED): Prohibited cheat/StopAssist identifier in '{name}'"
        elif _is_suspicious_otd_name(name):
            initial_status = "suspicious"
            initial_notes = None
        else:
            initial_status = "unknown"
            initial_notes = None
        entry = OtdPluginCatalog(
            plugin_key=key,
            display_name=name[:160],
            sha256_prefix=plug.get("hash"),
            status=initial_status,
            notes=initial_notes,
            created_at=now,
            updated_at=now,
        )
        db.add(entry)
        status_map[key] = initial_status
        mutated = True

    if mutated:
        try:
            await db.flush()
        except Exception:
            await db.rollback()
            refreshed = (
                await db.exec(select(OtdPluginCatalog).where(OtdPluginCatalog.plugin_key.in_(lookup_keys)))
            ).all()
            status_map = {r.plugin_key: r.status for r in refreshed}

    return status_map


async def _collect_peer_correlations(
    db: "AsyncSession",
    redis: "Redis",
    user_id: int,
) -> tuple[list[int], list[int]]:
    correlated: set[int] = set()
    for h in await hwid_tracker.hwids_for(redis, user_id):
        for u in await hwid_tracker.users_for(redis, h):
            if u != user_id:
                correlated.add(u)
    for v in await hwid_tracker.v2_for_user(redis, user_id):
        for u in await hwid_tracker.users_for_v2(redis, v):
            if u != user_id:
                correlated.add(u)
    for t in await hwid_tracker.tokens_for_user(redis, user_id):
        for u in await hwid_tracker.users_for_token(redis, t):
            if u != user_id:
                correlated.add(u)

    all_peers = sorted(correlated)[:64]
    banned_peers: list[int] = []
    if all_peers:
        for peer_id in all_peers[:32]:
            try:
                is_restr = (await db.exec(select(User.is_restricted_query(peer_id)))).first()
                if is_restr:
                    banned_peers.append(peer_id)
            except Exception:
                pass
    return all_peers, banned_peers


async def upsert_user_profile(
    db: "AsyncSession",
    redis: "Redis",
    user_id: int,
    env_str: str | None = None,
) -> UserAnticheatProfile | None:
    """Upsert UserAnticheatProfile for user_id from Redis HWIDs + env_str."""
    if not user_id:
        return None

    if env_str is None:
        env_str = await hwid_tracker.env_for_user(redis, user_id)

    parsed = parse_env_header(env_str)
    all_peers, banned_peers = await _collect_peer_correlations(db, redis, user_id)

    now = utcnow()
    profile = await db.get(UserAnticheatProfile, user_id)
    if profile is None:
        profile = UserAnticheatProfile(
            user_id=user_id,
            last_seen_at=now,
            updated_at=now,
        )
        db.add(profile)

    if env_str:
        profile.raw_env = env_str[:2048]
        if parsed["platform"]:
            profile.platform = parsed["platform"]
        if parsed["tablet_model"]:
            profile.tablet_model = parsed["tablet_model"]
        if parsed["tablet_area"]:
            profile.tablet_area = parsed["tablet_area"]
        if parsed["display_hz"] is not None:
            profile.display_hz = parsed["display_hz"]
        if parsed["audio_offset_ms"] is not None:
            profile.audio_offset_ms = parsed["audio_offset_ms"]
        # Preserve richer Phase 2 peripheral telemetry when X-Torii-Env omits empty keys
        if parsed["otd_plugins"] or not profile.otd_plugins:
            profile.otd_plugins = parsed["otd_plugins"]
        if parsed["otd_filters"] or not profile.otd_filter_details:
            profile.otd_filters = parsed["otd_filters"]
        profile.integrity_signals = parsed["integrity_signals"]

    status_map = await ensure_otd_catalog_entries(db, profile.otd_plugins or [])

    profile.correlated_user_ids = all_peers
    profile.banned_peer_ids = banned_peers

    prev_risk = profile.risk_level
    new_risk, new_tags = compute_risk(profile, status_map)
    profile.risk_level = new_risk
    profile.risk_tags = new_tags
    if _RISK_ORDER.get(new_risk, 0) > _RISK_ORDER.get(prev_risk, 0) and profile.review_status == "reviewed":
        profile.review_status = "open"
    profile.last_seen_at = now
    profile.updated_at = now

    await db.commit()
    return profile


async def ingest_peripheral_snapshot(
    db: "AsyncSession",
    redis: "Redis",
    user_id: int,
    payload: dict[str, Any],
) -> UserAnticheatProfile:
    """Ingest deep Phase 2 peripheral/OTD filter settings/driver/USB HID snapshot."""
    now = utcnow()
    profile = await db.get(UserAnticheatProfile, user_id)
    if profile is None:
        profile = UserAnticheatProfile(
            user_id=user_id,
            last_seen_at=now,
            updated_at=now,
        )
        db.add(profile)

    plat = str(payload.get("platform") or "").strip()[:32]
    if plat:
        profile.platform = plat

    active_drv = str(payload.get("active_driver") or "").strip()[:64]
    if active_drv:
        profile.active_driver = active_drv

    t_model = str(payload.get("tablet_model") or "").strip()[:160]
    if t_model:
        profile.tablet_model = t_model

    t_area = str(payload.get("tablet_area") or "").strip()[:64]
    if t_area:
        profile.tablet_area = t_area

    out_mode = str(payload.get("otd_output_mode") or "").strip()[:64]
    profile.otd_output_mode = out_mode or None

    d_hash = str(payload.get("otd_daemon_hash") or "").strip().lower()[:64]
    if d_hash and all(c in "0123456789abcdef" for c in d_hash):
        profile.otd_daemon_hash = d_hash

    otd_ver = str(payload.get("otd_version") or "").strip()[:48]
    if otd_ver:
        profile.otd_version = otd_ver

    settings_src = str(payload.get("otd_settings_source") or "").strip().lower()[:24]
    if settings_src in {"daemon_rpc", "settings_json"}:
        profile.otd_settings_source = settings_src

    # Sanitize active OTD filter details + parameter settings
    clean_filters: list[dict[str, Any]] = []
    filter_names: list[str] = []
    raw_filters = payload.get("otd_filters")
    if isinstance(raw_filters, list):
        for item in raw_filters[:32]:
            if not isinstance(item, dict):
                continue
            fname = str(item.get("name") or "").strip()[:120]
            fpath = str(item.get("full_path") or "").strip()[:200]
            if not fname and not fpath:
                continue
            src = str(item.get("source") or "builtin").strip().lower()
            if src not in {"builtin", "external_plugin", "unknown_source"}:
                src = "unknown_source"
            pdll = str(item.get("plugin_dll") or "").strip()[:160] or None
            phash = str(item.get("plugin_hash") or "").strip().lower()[:64] or None
            if phash and any(c not in "0123456789abcdef" for c in phash):
                phash = None

            clean_settings: list[dict[str, str]] = []
            raw_settings = item.get("settings")
            if isinstance(raw_settings, list):
                for sp in raw_settings[:24]:
                    if not isinstance(sp, dict):
                        continue
                    prop = str(sp.get("property") or "").strip()[:80]
                    val = str(sp.get("value") or "").strip()[:120]
                    if prop:
                        clean_settings.append({"property": prop, "value": val})

            display = fname or fpath.rsplit(".", 1)[-1]
            if display not in filter_names:
                filter_names.append(display)
            clean_filters.append({
                "name": display,
                "full_path": fpath,
                "source": src,
                "plugin_dll": pdll,
                "plugin_hash": phash,
                "live_unsaved": bool(item.get("live_unsaved", False)),
                "settings": clean_settings,
            })

    profile.otd_filter_details = clean_filters
    if filter_names or raw_filters is not None:
        profile.otd_filters = filter_names[:32]

    # Sanitize OTD plugin DLL list
    clean_plugins: list[dict[str, Any]] = []
    seen_pkeys: set[str] = set()
    raw_plugins = payload.get("otd_plugins")
    if isinstance(raw_plugins, list):
        for item in raw_plugins[:64]:
            if not isinstance(item, dict):
                continue
            pname = str(item.get("name") or "").strip()[:160]
            if not pname:
                continue
            phash = str(item.get("hash") or "").strip().lower()[:64]
            if len(phash) < 8 or any(c not in "0123456789abcdef" for c in phash):
                phash = ""
            pkey = f"sha:{phash}" if phash else f"name:{pname.lower()}"
            if pkey in seen_pkeys:
                continue
            seen_pkeys.add(pkey)
            clean_plugins.append({
                "name": pname,
                "hash": phash or None,
                "key": pkey,
            })

    # Also ensure any external_plugin DLL referenced by active filters is in clean_plugins
    for fd in clean_filters:
        if fd.get("plugin_dll"):
            pname = str(fd["plugin_dll"])
            if pname.lower().endswith(".dll"):
                pname = pname[:-4]
            phash = str(fd.get("plugin_hash") or "")
            pkey = f"sha:{phash}" if phash else f"name:{pname.lower()}"
            if pkey not in seen_pkeys:
                seen_pkeys.add(pkey)
                clean_plugins.append({
                    "name": pname[:160],
                    "hash": phash or None,
                    "key": pkey,
                })

    if raw_plugins is not None:
        profile.otd_plugins = clean_plugins[:64]

    # Sanitize detected drivers
    clean_drivers: list[dict[str, Any]] = []
    raw_drivers = payload.get("detected_drivers")
    if isinstance(raw_drivers, list):
        for drv in raw_drivers[:20]:
            if not isinstance(drv, dict):
                continue
            did = str(drv.get("id") or "").strip()[:48]
            dname = str(drv.get("name") or "").strip()[:96]
            if not did and not dname:
                continue
            clean_drivers.append({
                "id": did,
                "name": dname,
                "process": str(drv.get("process") or "").strip()[:80],
                "exe_hash": str(drv.get("exe_hash") or "").strip().lower()[:64] or None,
                "config_summary": str(drv.get("config_summary") or "").strip()[:240] or None,
                "suspicious": bool(drv.get("suspicious", False)),
            })
    profile.detected_drivers = clean_drivers

    # Sanitize connected USB / RawInput HID devices
    clean_hids: list[dict[str, Any]] = []
    raw_hids = payload.get("hid_devices")
    if isinstance(raw_hids, list):
        for hid in raw_hids[:32]:
            if not isinstance(hid, dict):
                continue
            vp = str(hid.get("vid_pid") or "").strip().upper()[:24]
            hname = str(hid.get("name") or "").strip()[:120]
            if not vp and not hname:
                continue
            clean_hids.append({
                "vid_pid": vp,
                "name": hname,
                "kind": str(hid.get("kind") or "").strip()[:32],
                "usage_page": str(hid.get("usage_page") or "").strip()[:24],
                "virtual_or_suspicious": bool(hid.get("virtual_or_suspicious", False)),
            })
    profile.hid_devices = clean_hids

    all_peers, banned_peers = await _collect_peer_correlations(db, redis, user_id)
    profile.correlated_user_ids = all_peers
    profile.banned_peer_ids = banned_peers

    status_map = await ensure_otd_catalog_entries(db, profile.otd_plugins or [])

    prev_risk = profile.risk_level
    new_risk, new_tags = compute_risk(profile, status_map)
    profile.risk_level = new_risk
    profile.risk_tags = new_tags
    if _RISK_ORDER.get(new_risk, 0) > _RISK_ORDER.get(prev_risk, 0) and profile.review_status == "reviewed":
        profile.review_status = "open"

    profile.last_seen_at = now
    profile.updated_at = now
    await db.commit()
    return profile


async def persist_score_raw_hid_telemetry(
    db: "AsyncSession",
    score_id: int,
    user_id: int,
    beatmap_id: int | None,
    raw_input: dict[str, Any],
) -> None:
    """Persist per-score Raw HID differential metrics and optional compressed THID trace (fail-open)."""
    try:
        has_corr = bool(raw_input.get("has_tablet_correlation", False))
        vid_pid = str(raw_input.get("primary_vid_pid") or "").strip().upper()[:32] or None
        raw_cnt = max(0, int(raw_input.get("raw_sample_count", 0) or 0))
        paired_cnt = max(0, int(raw_input.get("paired_sample_count", 0) or 0))
        est_lat = float(raw_input.get("estimated_latency_ms", 0.0) or 0.0)
        r2 = float(raw_input.get("affine_r2", 0.0) or 0.0)
        rms = float(raw_input.get("affine_rms_px", 0.0) or 0.0)
        max_dev = float(raw_input.get("max_deviation_px", 0.0) or 0.0)
        pull = float(raw_input.get("target_pull_score", 0.0) or 0.0)
        lat_pull = float(raw_input.get("lateral_pull_score", 0.0) or 0.0)
        synth_ratio = float(raw_input.get("synthetic_mouse_ratio", 0.0) or 0.0)
        hit_synth_ratio = float(raw_input.get("hit_window_synthetic_ratio", 0.0) or 0.0)
        distinct_handles = max(0, int(raw_input.get("distinct_pointer_handles", 0) or 0))
        intermittent = bool(raw_input.get("intermittent_synthetic", False))

        trace_b64_raw = raw_input.get("trace_b64")
        trace_b64 = (
            trace_b64_raw.strip()
            if isinstance(trace_b64_raw, str) and 16 <= len(trace_b64_raw) <= 96_000
            else None
        )

        raw_src = str(raw_input.get("raw_source") or "").strip().lower()[:24]
        if raw_src not in {"win32_hid", "otd_rpc", "win32_hid+otd_rpc"}:
            raw_src = "win32_hid" if (vid_pid and not str(vid_pid).startswith("OTD:")) else ("otd_rpc" if vid_pid else None)

        live_filters_clean: list[dict[str, Any]] = []
        raw_live_filters = raw_input.get("live_otd_filters")
        if isinstance(raw_live_filters, list):
            for lf in raw_live_filters[:24]:
                if not isinstance(lf, dict):
                    continue
                lfname = str(lf.get("name") or "").strip()[:120]
                lfpath = str(lf.get("full_path") or "").strip()[:200]
                if not lfname and not lfpath:
                    continue
                lsrc = str(lf.get("source") or "builtin").strip().lower()
                if lsrc not in {"builtin", "external_plugin", "unknown_source"}:
                    lsrc = "unknown_source"
                lphash = str(lf.get("plugin_hash") or "").strip().lower()[:64] or None
                if lphash and any(c not in "0123456789abcdef" for c in lphash):
                    lphash = None
                lsettings: list[dict[str, str]] = []
                if isinstance(lf.get("settings"), list):
                    for sp in lf["settings"][:16]:
                        if isinstance(sp, dict) and sp.get("property"):
                            lsettings.append({
                                "property": str(sp["property"]).strip()[:80],
                                "value": str(sp.get("value") or "").strip()[:120],
                            })
                live_filters_clean.append({
                    "name": lfname or lfpath.rsplit(".", 1)[-1],
                    "full_path": lfpath,
                    "source": lsrc,
                    "plugin_dll": str(lf.get("plugin_dll") or "").strip()[:160] or None,
                    "plugin_hash": lphash,
                    "live_unsaved": bool(lf.get("live_unsaved", False)),
                    "settings": lsettings,
                })

        row = await db.get(ScoreRawHidTelemetry, score_id)
        if row is None:
            row = ScoreRawHidTelemetry(
                score_id=score_id,
                user_id=user_id,
                beatmap_id=beatmap_id,
                created_at=utcnow(),
            )
            db.add(row)

        row.has_tablet_correlation = has_corr
        row.primary_vid_pid = vid_pid
        row.raw_source = raw_src
        row.live_otd_filters = live_filters_clean
        row.raw_sample_count = raw_cnt
        row.paired_sample_count = paired_cnt
        row.estimated_latency_ms = est_lat
        row.affine_r2 = r2
        row.affine_rms_px = rms
        row.max_deviation_px = max_dev
        row.target_pull_score = pull
        row.lateral_pull_score = lat_pull
        row.synthetic_mouse_ratio = synth_ratio
        row.hit_window_synthetic_ratio = hit_synth_ratio
        row.distinct_pointer_handles = distinct_handles
        row.intermittent_synthetic = intermittent
        row.has_trace = trace_b64 is not None
        row.trace_b64 = trace_b64

        # Sync live RAM OTD filters onto UserAnticheatProfile if the player toggled filters mid-session
        if live_filters_clean:
            prof_lf = await db.get(UserAnticheatProfile, user_id)
            if prof_lf is not None:
                existing_paths = {str(x.get("full_path") or x.get("name")) for x in (prof_lf.otd_filter_details or [])}
                live_paths = {str(x.get("full_path") or x.get("name")) for x in live_filters_clean}
                if live_paths != existing_paths or any(x.get("live_unsaved") for x in live_filters_clean):
                    prof_lf.otd_filter_details = live_filters_clean
                    prof_lf.otd_filters = [str(x["name"]) for x in live_filters_clean]
                    prof_lf.otd_settings_source = "daemon_rpc"
                    # Ensure any newly toggled external plugin DLL is present on profile & catalog
                    cur_plugins = list(prof_lf.otd_plugins or [])
                    cur_pkeys = {str(p.get("key") or "") for p in cur_plugins}
                    for lf in live_filters_clean:
                        if lf.get("plugin_dll"):
                            pdn = str(lf["plugin_dll"])
                            if pdn.lower().endswith(".dll"):
                                pdn = pdn[:-4]
                            ph = lf.get("plugin_hash")
                            pk = f"sha:{ph}" if ph else f"name:{pdn.lower()}"
                            if pk not in cur_pkeys:
                                cur_pkeys.add(pk)
                                cur_plugins.append({"name": pdn[:160], "hash": ph, "key": pk})
                    prof_lf.otd_plugins = cur_plugins[:64]
                    st_map = await ensure_otd_catalog_entries(db, prof_lf.otd_plugins)
                    nr, nt = compute_risk(prof_lf, st_map)
                    prof_lf.risk_level = nr
                    prof_lf.risk_tags = nt
                    prof_lf.updated_at = utcnow()

        # Escalate UserAnticheatProfile triage tag if strong Raw HID magnet / synthetic anomaly fired
        is_anomaly = (
            (has_corr and paired_cnt >= 180 and r2 >= 0.88 and (pull >= 0.30 or lat_pull >= 0.32))
            or intermittent
        )
        if is_anomaly:
            prof = await db.get(UserAnticheatProfile, user_id)
            if prof is not None:
                tags = list(prof.risk_tags or [])
                if "raw_hid_anomaly" not in tags:
                    tags.append("raw_hid_anomaly")
                    prof.risk_tags = tags
                if _RISK_ORDER.get("suspicious", 2) > _RISK_ORDER.get(prof.risk_level, 0):
                    prof.risk_level = "suspicious"
                    if prof.review_status == "reviewed":
                        prof.review_status = "open"
                prof.updated_at = utcnow()

        await db.commit()
    except Exception as exc:
        logger.warning(f"persist_score_raw_hid_telemetry failed for score {score_id}: {exc}")
        try:
            await db.rollback()
        except Exception:
            pass


async def sync_user_profile_background(
    redis: "Redis",
    user_id: int,
    env_str: str | None = None,
    hwid: str | None = None,
    hwid_v2: str | None = None,
    device_token: str | None = None,
) -> None:
    """Throttled background upsert so repeated identical writes cost 0 MySQL roundtrips."""
    try:
        fp_src = f"{env_str or ''}|{hwid or ''}|{hwid_v2 or ''}|{device_token or ''}"
        fp = hashlib.blake2b(fp_src.encode("utf-8", errors="ignore"), digest_size=12).hexdigest()
        cache_key = f"ac:prof:fp:{user_id}"
        prev = await redis.get(cache_key)
        if isinstance(prev, bytes):
            prev = prev.decode("utf-8", errors="ignore")
        if prev == fp:
            return
        await redis.setex(cache_key, _SYNC_THROTTLE_SECONDS, fp)

        async with with_db() as db:
            await upsert_user_profile(db, redis, user_id, env_str=env_str)
    except Exception as exc:
        logger.debug(f"sync_user_profile_background failed for user {user_id}: {exc}")


async def recompute_all_profile_risks(db: "AsyncSession") -> int:
    """Recompute risk_level/risk_tags across all profiles after a catalog change."""
    cat_rows = (await db.exec(select(OtdPluginCatalog))).all()
    status_map = {r.plugin_key: r.status for r in cat_rows}
    profiles = (await db.exec(select(UserAnticheatProfile))).all()
    updated = 0
    for prof in profiles:
        new_risk, new_tags = compute_risk(prof, status_map)
        if new_risk != prof.risk_level or new_tags != prof.risk_tags:
            prof.risk_level = new_risk
            prof.risk_tags = new_tags
            prof.updated_at = utcnow()
            updated += 1
    if updated:
        await db.commit()
    return updated


async def backfill_profiles_from_redis(redis: "Redis", db: "AsyncSession", limit: int = 500) -> int:
    """Seed user_anticheat_profile rows for active users already cached in Redis."""
    user_ids: set[int] = set()
    for pattern in ("user:env:*", "hwid:user:*"):
        cursor = 0
        while True:
            cursor, keys = await redis.scan(cursor=cursor, match=pattern, count=200)
            for k in keys:
                ks = k.decode("utf-8", errors="ignore") if isinstance(k, bytes) else str(k)
                tail = ks.rsplit(":", 1)[-1]
                if tail.isdigit():
                    user_ids.add(int(tail))
                    if len(user_ids) >= limit:
                        break
            if cursor == 0 or len(user_ids) >= limit:
                break

    count = 0
    for uid in sorted(user_ids):
        try:
            await upsert_user_profile(db, redis, uid)
            count += 1
        except Exception as exc:
            logger.debug(f"backfill failed for user {uid}: {exc}")
            await db.rollback()
    return count


async def sync_official_otd_repository(db: "AsyncSession", fetch_remote: bool = False) -> dict[str, int]:
    """Reconcile otd_plugin_catalog against cryptographically verified Official OTD Plugin Manager DLL hashes.

    When fetch_remote=True, also pulls latest HEAD manifests from OpenTabletDriver/Plugin-Repository,
    verifies each release .zip against its manifest SHA-256, and indexes any new .dll hashes.
    """
    hashes = _load_official_otd_hashes()
    new_hashes_added = 0

    if fetch_remote:
        try:
            known_zip_shas = {str(v.get("zip_sha256") or "").lower() for v in hashes.values() if v.get("zip_sha256")}
            repo_zip_url = "https://codeload.github.com/OpenTabletDriver/Plugin-Repository/zip/refs/heads/master"
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
                resp = await client.get(repo_zip_url, headers={"User-Agent": "Torii-OTD-Verifier/1.0"})
                resp.raise_for_status()
                zf = zipfile.ZipFile(io.BytesIO(resp.content))
                manifests: list[dict[str, str]] = []
                for name in zf.namelist():
                    if "/Repository/" in name and name.endswith(".json"):
                        try:
                            data = json.loads(zf.read(name).decode("utf-8-sig", errors="replace"))
                        except Exception:
                            continue
                        for item in (data if isinstance(data, list) else [data]):
                            if not isinstance(item, dict):
                                continue
                            dl = str(item.get("DownloadUrl") or "").strip()
                            zsha = str(item.get("SHA256") or "").strip().lower()
                            fmt = str(item.get("CompressionFormat") or "zip").strip().lower()
                            if dl and fmt == "zip" and (not zsha or zsha not in known_zip_shas):
                                manifests.append({
                                    "name": str(item.get("Name") or Path(name).stem),
                                    "owner": str(item.get("Owner") or ""),
                                    "version": str(item.get("PluginVersion") or ""),
                                    "dl": dl,
                                    "zsha": zsha,
                                })

                for m in manifests[:250]:
                    try:
                        zresp = await client.get(m["dl"], headers={"User-Agent": "Torii-OTD-Verifier/1.0"})
                        if zresp.status_code != 200 or len(zresp.content) > 25 * 1024 * 1024:
                            continue
                        actual_zsha = hashlib.sha256(zresp.content).hexdigest().lower()
                        if m["zsha"] and actual_zsha != m["zsha"]:
                            continue
                        with zipfile.ZipFile(io.BytesIO(zresp.content)) as pzf:
                            for zn in pzf.namelist():
                                if zn.lower().endswith(".dll"):
                                    raw_dll = pzf.read(zn)
                                    dsha = hashlib.sha256(raw_dll).hexdigest().lower()
                                    sha16 = dsha[:16]
                                    if sha16 not in hashes:
                                        hashes[sha16] = {
                                            "dll_name": os.path.splitext(os.path.basename(zn))[0],
                                            "sha256": dsha,
                                            "sha16": sha16,
                                            "plugin_name": m["name"],
                                            "owner": m["owner"],
                                            "version": m["version"],
                                            "zip_sha256": actual_zsha,
                                        }
                                        new_hashes_added += 1
                    except Exception:
                        continue

            if new_hashes_added > 0:
                try:
                    _OFFICIAL_HASHES_PATH.write_text(
                        json.dumps(hashes, indent=2, sort_keys=True),
                        encoding="utf-8",
                    )
                except Exception as exc:
                    logger.warning(f"Could not persist updated otd_official_hashes.json: {exc}")
        except Exception as exc:
            logger.warning(f"Remote OTD Plugin-Repository fetch warning: {exc}")

    rows = (await db.exec(select(OtdPluginCatalog))).all()
    existing_keys = {r.plugin_key for r in rows}
    now = utcnow()
    auto_approved = 0
    auto_banned = 0
    unlisted_count = 0

    for r in rows:
        raw_h = r.sha256_prefix or (r.plugin_key[4:] if r.plugin_key.startswith("sha:") else None)
        off = get_official_otd_info(raw_h)
        ban_info = get_banned_otd_info(raw_h)
        if off is not None:
            note_str = format_official_otd_note(off)
            if r.updated_by is None and r.status == "unknown":
                r.status = "approved"
                r.notes = note_str
                r.updated_at = now
                auto_approved += 1
            elif r.status == "approved" and not r.notes:
                r.notes = note_str
                r.updated_at = now
        elif (ban_info is not None or _is_banned_otd_name(r.display_name)) and r.updated_by is None and r.status in {"unknown", "suspicious"}:
            r.status = "banned"
            r.notes = ban_info["note"] if ban_info else f"AUTO-BANNED (RED): Prohibited cheat/StopAssist identifier in '{r.display_name}'"
            r.updated_at = now
            auto_banned += 1
        else:
            if r.status == "unknown":
                unlisted_count += 1

    # Seed all known banned OTD SHA-256 hashes directly into catalog as RED ("banned")
    for sha16_ban, bmeta in _BANNED_OTD_HASHES.items():
        bkey = f"sha:{sha16_ban}"
        if bkey not in existing_keys:
            db.add(
                OtdPluginCatalog(
                    plugin_key=bkey,
                    display_name=bmeta["dll_name"],
                    sha256_prefix=sha16_ban,
                    status="banned",
                    notes=bmeta["note"],
                    created_at=now,
                    updated_at=now,
                )
            )
            existing_keys.add(bkey)
            auto_banned += 1

    await db.commit()
    profiles_recomputed = await recompute_all_profile_risks(db)
    return {
        "official_hashes_total": len(hashes),
        "new_hashes_added": new_hashes_added,
        "catalog_auto_approved": auto_approved,
        "catalog_auto_banned": auto_banned,
        "catalog_unlisted": unlisted_count,
        "profiles_recomputed": profiles_recomputed,
    }


async def get_missing_unlisted_sample_hashes(
    db: "AsyncSession",
    plugins: list[dict[str, Any]] | None,
    max_items: int = 6,
) -> list[str]:
    """Return up to max_items 16-char SHA-256 prefixes for unlisted (non-official) OTD DLLs not yet sampled."""
    if not plugins:
        return []

    candidates: list[str] = []
    seen: set[str] = set()
    for pl in plugins:
        raw_h = str(pl.get("hash") or "").strip().lower()
        if not raw_h:
            pkey = str(pl.get("key") or "").strip().lower()
            if pkey.startswith("sha:"):
                raw_h = pkey[4:]
        if len(raw_h) < 16 or any(c not in "0123456789abcdef" for c in raw_h[:16]):
            continue
        sha16 = raw_h[:16]
        if sha16 in seen:
            continue
        seen.add(sha16)
        if get_official_otd_info(sha16) is not None:
            continue
        candidates.append(sha16)

    if not candidates:
        return []

    existing = set(
        (
            await db.exec(
                select(OtdPluginSample.sha256_prefix).where(
                    col(OtdPluginSample.sha256_prefix).in_(candidates)
                )
            )
        ).all()
    )
    missing = [h for h in candidates if h not in existing]
    return missing[:max_items]


async def ingest_otd_plugin_sample(
    db: "AsyncSession",
    file_name: str,
    dll_bytes: bytes,
    uploaded_by_user_id: int | None = None,
    allow_official: bool = False,
) -> dict[str, Any]:
    """Dissect, decompile, and store an OTD plugin .dll binary sample."""
    if not dll_bytes or len(dll_bytes) < 64 or len(dll_bytes) > otd_dll_dissector.MAX_RAW_DLL_BYTES:
        raise ValueError("Invalid DLL payload size")

    sha_full = hashlib.sha256(dll_bytes).hexdigest().lower()
    sha16 = sha_full[:16]

    if not allow_official and get_official_otd_info(sha16) is not None:
        return {
            "ok": True,
            "skipped_official": True,
            "sha256_prefix": sha16,
            "threat_level": "clean",
            "capability_flags": [],
            "summary": "Official OTD Plugin Manager binary (sample upload skipped)",
        }

    report = await otd_dll_dissector.dissect_otd_dll(dll_bytes, file_name=file_name or f"{sha16}.dll")
    compressed_b64 = base64.b64encode(zlib.compress(dll_bytes, level=6)).decode("ascii")
    now = utcnow()

    row = await db.get(OtdPluginSample, sha16)
    if row is None:
        row = OtdPluginSample(
            sha256_prefix=sha16,
            sha256_full=sha_full,
            file_name=report["file_name"],
            file_size=report["file_size"],
            machine=report["machine"],
            uploaded_by_user_id=uploaded_by_user_id,
            is_managed_dotnet=report["is_managed_dotnet"],
            assembly_name=report["assembly_name"],
            assembly_version=report["assembly_version"],
            threat_level=report["threat_level"],
            pipeline_positions=report["pipeline_positions"],
            plugin_classes=report["plugin_classes"],
            capability_flags=report["capability_flags"],
            suspicious_imports=report["suspicious_imports"],
            referenced_types=report["referenced_types"],
            user_strings=report["user_strings"],
            summary=report["summary"],
            decompiled_csharp=report["decompiled_csharp"],
            binary_zlib_b64=compressed_b64,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
    else:
        row.sha256_full = sha_full
        row.file_name = report["file_name"]
        row.file_size = report["file_size"]
        row.machine = report["machine"]
        row.is_managed_dotnet = report["is_managed_dotnet"]
        row.assembly_name = report["assembly_name"]
        row.assembly_version = report["assembly_version"]
        row.threat_level = report["threat_level"]
        row.pipeline_positions = report["pipeline_positions"]
        row.plugin_classes = report["plugin_classes"]
        row.capability_flags = report["capability_flags"]
        row.suspicious_imports = report["suspicious_imports"]
        row.referenced_types = report["referenced_types"]
        row.user_strings = report["user_strings"]
        row.summary = report["summary"]
        row.decompiled_csharp = report["decompiled_csharp"]
        row.binary_zlib_b64 = compressed_b64
        row.updated_at = now

    # Ensure catalog row exists and auto-ban (RED) or auto-flag (YELLOW) high-threat binaries if unreviewed
    cat_key = f"sha:{sha16}"
    cat = (await db.exec(select(OtdPluginCatalog).where(OtdPluginCatalog.plugin_key == cat_key))).first()
    disp_base = os.path.splitext(report["file_name"])[0] or report["assembly_name"] or sha16
    known_ban = get_banned_otd_info(sha16)
    should_auto_ban = bool(report.get("auto_ban")) or known_ban is not None or _is_banned_otd_name(disp_base)
    escalate_suspicious = (not should_auto_ban) and (report["threat_level"] in {"critical", "suspicious"})
    target_auto_status = "banned" if should_auto_ban else ("suspicious" if escalate_suspicious else "unknown")
    ban_note = known_ban["note"] if known_ban else report["summary"]
    catalog_mutated = False

    if cat is None:
        cat = OtdPluginCatalog(
            plugin_key=cat_key,
            display_name=disp_base[:160],
            sha256_prefix=sha16,
            status=target_auto_status,
            notes=ban_note,
            created_at=now,
            updated_at=now,
        )
        db.add(cat)
        catalog_mutated = target_auto_status in {"banned", "suspicious"}
    else:
        if not cat.notes:
            cat.notes = ban_note
            cat.updated_at = now
        if cat.updated_by is None:
            if should_auto_ban and cat.status != "banned":
                cat.status = "banned"
                cat.notes = ban_note
                cat.updated_at = now
                catalog_mutated = True
            elif escalate_suspicious and cat.status == "unknown":
                cat.status = "suspicious"
                cat.notes = report["summary"]
                cat.updated_at = now
                catalog_mutated = True

    result_dto = {
        "ok": True,
        "skipped_official": False,
        "sha256_prefix": sha16,
        "sha256_full": sha_full,
        "file_name": report["file_name"],
        "file_size": report["file_size"],
        "machine": report["machine"],
        "is_managed_dotnet": report["is_managed_dotnet"],
        "assembly_name": report["assembly_name"],
        "assembly_version": report["assembly_version"],
        "threat_level": "critical" if should_auto_ban else report["threat_level"],
        "auto_ban": should_auto_ban,
        "auto_ban_reasons": report.get("auto_ban_reasons", []),
        "pipeline_positions": report["pipeline_positions"],
        "plugin_classes": report["plugin_classes"],
        "capability_flags": report["capability_flags"],
        "suspicious_imports": report["suspicious_imports"],
        "referenced_types": report["referenced_types"],
        "user_strings": report["user_strings"],
        "summary": ban_note if should_auto_ban else report["summary"],
        "decompiled_csharp": report["decompiled_csharp"],
    }

    await db.commit()
    if catalog_mutated:
        await recompute_all_profile_risks(db)
    return result_dto


async def refresh_user_no_replay_metrics(
    db: "AsyncSession",
    user_id: int,
    lookback_days: int = 30,
) -> UserAnticheatProfile:
    """Recompute unsubmitted-replay count and recent details for user_id while preserving local_missing flags."""
    from datetime import timedelta
    from app.database.beatmap import Beatmap
    from app.database.score import Score

    now = utcnow()
    cutoff = now - timedelta(days=max(1, int(lookback_days)))

    prof = await db.get(UserAnticheatProfile, int(user_id))
    if prof is None:
        prof = UserAnticheatProfile(
            user_id=int(user_id),
            last_seen_at=now,
            updated_at=now,
        )
        db.add(prof)

    prev_local_map: dict[int, dict[str, Any]] = {}
    for item in (prof.no_replay_details or []):
        if isinstance(item, dict) and item.get("score_id") and item.get("local_missing"):
            prev_local_map[int(item["score_id"])] = item

    total_no_rep = int(
        (
            await db.exec(
                select(col(Score.id))
                .join(Beatmap, Beatmap.id == Score.beatmap_id)
                .where(
                    Score.user_id == int(user_id),
                    col(Score.passed).is_(True),
                    col(Score.has_replay).is_(False),
                    Score.ended_at >= cutoff,
                )
            )
        ).all().__len__()
    )

    recent_rows = (
        await db.exec(
            select(Score)
            .where(
                Score.user_id == int(user_id),
                col(Score.passed).is_(True),
                col(Score.has_replay).is_(False),
                Score.ended_at >= cutoff,
            )
            .order_by(col(Score.id).desc())
            .limit(20)
        )
    ).all()

    details: list[dict[str, Any]] = []
    seen_sids: set[int] = set()
    for sc in recent_rows:
        sid = int(sc.id)
        seen_sids.add(sid)
        prev = prev_local_map.get(sid)
        mod_acrs = [
            str(m.get("acronym"))
            for m in (sc.mods or [])
            if isinstance(m, dict) and m.get("acronym")
        ]
        details.append({
            "score_id": sid,
            "beatmap_id": int(sc.beatmap_id),
            "gamemode": str(sc.gamemode.value if hasattr(sc.gamemode, "value") else sc.gamemode),
            "total_score": int(sc.total_score or 0),
            "max_combo": int(sc.max_combo or 0),
            "accuracy": round(float(sc.accuracy or 0.0), 4),
            "mods": mod_acrs,
            "ended_at": sc.ended_at.isoformat() if sc.ended_at else None,
            "local_missing": bool(prev.get("local_missing", False)) if prev else False,
            "local_reason": prev.get("local_reason") if prev else None,
            "local_checks": int(prev.get("local_checks", 0)) if prev else 0,
        })

    # Keep any older local_missing anomaly entries still unrecovered
    for sid, prev in prev_local_map.items():
        if sid not in seen_sids and len(details) < 24:
            sc_chk = await db.get(Score, sid)
            if sc_chk is not None and not sc_chk.has_replay:
                details.append(prev)

    local_missing_cnt = sum(1 for d in details if d.get("local_missing"))
    prof.no_replay_count = total_no_rep
    prof.local_missing_replay_count = max(int(prof.local_missing_replay_count or 0) if not recent_rows and prev_local_map else 0, local_missing_cnt)
    prof.no_replay_details = details

    cat_rows = (await db.exec(select(OtdPluginCatalog))).all()
    status_map = {r.plugin_key: r.status for r in cat_rows}
    prev_risk = prof.risk_level
    new_risk, new_tags = compute_risk(prof, status_map)
    prof.risk_level = new_risk
    prof.risk_tags = new_tags
    if _RISK_ORDER.get(new_risk, 0) > _RISK_ORDER.get(prev_risk, 0) and prof.review_status == "reviewed":
        prof.review_status = "open"
    prof.updated_at = now
    await db.commit()
    return prof


async def record_local_missing_replay(
    db: "AsyncSession",
    user_id: int,
    score_id: int,
    reason: str,
) -> UserAnticheatProfile:
    """Flag that a score missing a Spectator replay ALSO had no local replay file on the player's PC."""
    prof = await refresh_user_no_replay_metrics(db, user_id)
    now = utcnow()
    clean_reason = (reason or "not_found_locally").strip()[:80]
    details = list(prof.no_replay_details or [])
    matched = False
    newly_flagged = False
    for d in details:
        if int(d.get("score_id") or 0) == int(score_id):
            matched = True
            if not d.get("local_missing"):
                newly_flagged = True
            d["local_missing"] = True
            d["local_reason"] = clean_reason
            d["local_checks"] = int(d.get("local_checks") or 0) + 1
            break

    if not matched:
        newly_flagged = True
        details.insert(0, {
            "score_id": int(score_id),
            "beatmap_id": None,
            "gamemode": "osu",
            "total_score": 0,
            "max_combo": 0,
            "accuracy": 0.0,
            "mods": [],
            "ended_at": now.isoformat(),
            "local_missing": True,
            "local_reason": clean_reason,
            "local_checks": 1,
        })

    prof.no_replay_details = details[:24]
    if newly_flagged:
        prof.local_missing_replay_count = max(
            int(prof.local_missing_replay_count or 0) + 1,
            sum(1 for d in prof.no_replay_details if d.get("local_missing")),
        )
    else:
        prof.local_missing_replay_count = max(
            int(prof.local_missing_replay_count or 0),
            sum(1 for d in prof.no_replay_details if d.get("local_missing")),
        )

    cat_rows = (await db.exec(select(OtdPluginCatalog))).all()
    status_map = {r.plugin_key: r.status for r in cat_rows}
    prev_risk = prof.risk_level
    new_risk, new_tags = compute_risk(prof, status_map)
    prof.risk_level = new_risk
    prof.risk_tags = new_tags
    if _RISK_ORDER.get(new_risk, 0) > _RISK_ORDER.get(prev_risk, 0) and prof.review_status == "reviewed":
        prof.review_status = "open"
    prof.updated_at = now
    await db.commit()
    return prof


async def record_recovered_replay(
    db: "AsyncSession",
    user_id: int,
    score_id: int,
) -> UserAnticheatProfile:
    """Increment recovered_replay_count and clear score_id from missing-replay details."""
    prof = await db.get(UserAnticheatProfile, int(user_id))
    now = utcnow()
    if prof is None:
        prof = UserAnticheatProfile(user_id=int(user_id), last_seen_at=now, updated_at=now)
        db.add(prof)
    prof.recovered_replay_count = int(prof.recovered_replay_count or 0) + 1
    cleaned_details = [
        d for d in (prof.no_replay_details or [])
        if int(d.get("score_id") or 0) != int(score_id)
    ]
    prof.no_replay_details = cleaned_details
    prof.local_missing_replay_count = sum(1 for d in cleaned_details if d.get("local_missing"))
    await db.commit()
    return await refresh_user_no_replay_metrics(db, user_id)


async def backfill_no_replay_metrics(db: "AsyncSession", lookback_days: int = 30) -> dict[str, int]:
    """Scan recent passed no-replay scores across all users and populate UserAnticheatProfile counters."""
    from datetime import timedelta
    from app.database.score import Score
    from sqlmodel import func

    cutoff = utcnow() - timedelta(days=max(1, int(lookback_days)))
    rows = (
        await db.exec(
            select(Score.user_id, func.count(Score.id))
            .where(
                col(Score.passed).is_(True),
                col(Score.has_replay).is_(False),
                Score.ended_at >= cutoff,
            )
            .group_by(Score.user_id)
        )
    ).all()

    users_updated = 0
    total_missing = 0
    for uid_val, cnt_val in rows:
        if not uid_val:
            continue
        total_missing += int(cnt_val or 0)
        await refresh_user_no_replay_metrics(db, int(uid_val), lookback_days=lookback_days)
        users_updated += 1

    return {
        "users_with_missing_replays": users_updated,
        "total_missing_replays": total_missing,
    }
