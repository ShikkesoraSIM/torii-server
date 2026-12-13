"""Torii official client verification & cryptographic challenge-response attestation.

Blocks third-party forks (e.g. somtum.fun, vanilla lazer, g0v0!) at login,
token refresh, score creation, API access, and WebSocket connect.
"""

from __future__ import annotations

import hashlib
import hmac
import secrets
import time
from typing import Mapping

from app.config import settings
from app.log import logger
from app.service import hwid_tracker

_FOREIGN_GAME_UA_TOKENS = (
    "osu!",
    "osu!lazer",
    "osu-framework",
    "somtum",
    "g0v0",
)

_NONCE_KEY_PREFIX = "torii:attest:nonce:"
_CHALLENGE_RL_PREFIX = "torii:attest:rl:"
_NONCE_TTL_SECONDS = 45
_MAX_CLOCK_SKEW_SECONDS = 90


def is_official_torii_ua(user_agent: str | None) -> bool:
    ua = (user_agent or "").strip()
    return ua == "Torii" or ua.startswith("Torii/") or ua.startswith("Torii ")


def is_foreign_game_ua(user_agent: str | None) -> bool:
    ua = (user_agent or "").strip().lower()
    if not ua:
        return False
    if is_official_torii_ua(user_agent):
        return False
    return any(tok in ua for tok in _FOREIGN_GAME_UA_TOKENS)


def is_torii_file_download_request(headers: Mapping[str, str]) -> bool:
    """Legacy Torii APIDownloadRequest uses osu.Framework FileWebRequest (UA 'osu-framework'),
    but APIRequest.Perform() still attaches all 3 Torii hardware headers."""
    ua = (headers.get("user-agent") or headers.get("User-Agent") or "").strip().lower()
    if ua != "osu-framework" and not ua.startswith("osu-framework/"):
        return False
    hwid = headers.get("x-torii-hwid") or headers.get("X-Torii-HWID") or ""
    hwid_v2 = headers.get("x-torii-hwid-v2") or headers.get("X-Torii-HWID-V2") or ""
    dev_tok = headers.get("x-torii-device-token") or headers.get("X-Torii-Device-Token") or ""
    return (
        hwid_tracker.is_valid(hwid)
        and hwid_tracker.is_valid(hwid_v2)
        and hwid_tracker.is_valid(dev_tok)
    )


def has_valid_torii_client_headers(
    headers: Mapping[str, str],
    *,
    require_v2: bool = False,
    allow_torii_file_download: bool = False,
) -> tuple[bool, str]:
    if allow_torii_file_download and is_torii_file_download_request(headers):
        return True, "ok_file_download"

    ua = headers.get("user-agent") or headers.get("User-Agent") or ""
    if not is_official_torii_ua(ua):
        return False, "invalid_user_agent"

    hwid = headers.get("x-torii-hwid") or headers.get("X-Torii-HWID") or ""
    if not hwid_tracker.is_valid(hwid):
        return False, "missing_or_invalid_hwid"

    if require_v2:
        hwid_v2 = headers.get("x-torii-hwid-v2") or headers.get("X-Torii-HWID-V2") or ""
        dev_tok = headers.get("x-torii-device-token") or headers.get("X-Torii-Device-Token") or ""
        if not hwid_tracker.is_valid(hwid_v2):
            return False, "missing_or_invalid_hwid_v2"
        if not hwid_tracker.is_valid(dev_tok):
            return False, "missing_or_invalid_device_token"

    return True, "ok"


async def issue_challenge_nonce(redis, ip_address: str) -> tuple[dict | None, str]:
    rl_key = f"{_CHALLENGE_RL_PREFIX}{ip_address or 'unknown'}"
    try:
        cnt = await redis.incr(rl_key)
        if cnt == 1:
            await redis.expire(rl_key, 60)
        if cnt > 45:
            return None, "rate_limited"
    except Exception as e:
        logger.debug(f"challenge rl failed: {e}")

    nonce = secrets.token_hex(32)
    ts = int(time.time())
    await redis.set(f"{_NONCE_KEY_PREFIX}{nonce}", f"{ts}:{ip_address}", ex=_NONCE_TTL_SECONDS)
    return {"nonce": nonce, "ts": ts, "ttl": 30}, "ok"


async def verify_attestation(
    redis,
    headers: Mapping[str, str],
    *,
    action: str,
    version_hash: str,
    require: bool,
) -> tuple[bool, str]:
    nonce = (headers.get("x-torii-attest-nonce") or headers.get("X-Torii-Attest-Nonce") or "").strip().lower()
    ts_raw = (headers.get("x-torii-attest-ts") or headers.get("X-Torii-Attest-Ts") or "").strip()
    sig = (headers.get("x-torii-attest-sig") or headers.get("X-Torii-Attest-Sig") or "").strip().lower()

    any_present = bool(nonce or ts_raw or sig)
    if not any_present:
        if require:
            return False, "missing_attestation"
        return True, "legacy_unattested"

    if not (nonce and ts_raw and sig):
        return False, "incomplete_attestation"

    pepper = (settings.torii_attest_pepper or "").strip()
    if not pepper:
        logger.warning("TORII_ATTEST_PEPPER is empty; cannot verify attestation")
        return (not require), "pepper_unconfigured"

    try:
        ts_val = int(ts_raw)
    except ValueError:
        return False, "invalid_attest_ts"

    now = int(time.time())
    if abs(now - ts_val) > _MAX_CLOCK_SKEW_SECONDS:
        return False, "attest_ts_expired"

    if len(nonce) != 64:
        return False, "invalid_nonce_format"

    # Single-use atomic consumption via Redis GETDEL
    redis_key = f"{_NONCE_KEY_PREFIX}{nonce}"
    try:
        stored = await redis.getdel(redis_key)
    except Exception:
        stored = await redis.get(redis_key)
        if stored:
            await redis.delete(redis_key)
    if not stored:
        return False, "nonce_invalid_or_reused"

    hwid = (headers.get("x-torii-hwid") or headers.get("X-Torii-HWID") or "").strip().lower()
    hwid_v2 = (headers.get("x-torii-hwid-v2") or headers.get("X-Torii-HWID-V2") or "").strip().lower()
    dev_tok = (headers.get("x-torii-device-token") or headers.get("X-Torii-Device-Token") or "").strip().lower()
    vhash = (version_hash or "").strip().lower()

    msg = f"v1|{nonce}|{ts_val}|{action}|{vhash}|{hwid}|{hwid_v2}|{dev_tok}"
    expected = hmac.new(pepper.encode("utf-8"), msg.encode("utf-8"), hashlib.sha256).hexdigest()

    if not hmac.compare_digest(expected, sig):
        return False, "invalid_attest_signature"

    return True, "attested"
