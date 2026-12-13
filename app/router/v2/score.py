from app.service import client_attestation, hwid_tracker
from app.dependencies.geoip import get_client_ip
from app.database.auth import OAuthToken
from app.database.user_account_history import UserAccountHistory, UserAccountHistoryType
from datetime import UTC, date
import time
from typing import Annotated
import asyncio

from app.calculator import clamp
from app.config import settings
from app.database import (
    Beatmap,
    Playlist,
    Room,
    Score,
    ScoreToken,
    ScoreTokenResp,
    User,
)
from app.database.total_score_best_scores import TotalScoreBestScore
from app.database.user import UserModel
from app.database.achievement import process_achievements
from app.database.counts import ReplayWatchedCount
from app.database.daily_challenge import process_daily_challenge_score
from app.database.item_attempts_count import ItemAttemptsCount
from app.database.playlist_best_score import (
    PlaylistBestScore,
    get_position,
    process_playlist_best_score,
)
from app.database.relationship import Relationship, RelationshipType
from app.database.score import (
    LegacyScoreResp,
    MultiplayerScores,
    MultiplayScoreDict,
    ScoreModel,
    get_leaderboard,
    get_score_position_by_id,
    process_score,
    process_user,
)
from app.dependencies.api_version import APIVersion
from app.dependencies.cache import UserCacheService
from app.dependencies.client_verification import ClientVerificationService
from app.dependencies.database import Database, Redis, get_redis, with_db
from app.dependencies.fetcher import Fetcher, get_fetcher
from app.dependencies.storage import StorageService
from app.dependencies.user import ClientUser, get_current_user
from app.log import log
from app.models.beatmap import BeatmapRankStatus
from app.models.room import RoomCategory
from app.models.score import (
    GameMode,
    HitResult,
    LeaderboardType,
    Rank,
    SoloScoreSubmissionInfo,
)
from app.models.version import VersionCheckResult
from app.service.beatmap_cache_service import get_beatmap_cache_service
from app.service.login_log_service import LoginLogService
from app.service.pp_variant_service import (
    apply_pp_variant_to_score_responses,
    get_score_pp_variant_batch,
    normalize_pp_variant,
)
from app.service.user_cache_service import refresh_user_cache_background
from app.utils import api_doc, utcnow

from .router import router

from fastapi import (
    BackgroundTasks,
    Body,
    Depends,
    Form,
    HTTPException,
    Path,
    Query,
    Request,
    Security,
)
from fastapi.responses import RedirectResponse
from fastapi_limiter.depends import RateLimiter
from httpx import HTTPError
from pydantic import BaseModel
from sqlalchemy.orm import joinedload
from sqlmodel import col, delete, exists, func, select
from sqlmodel.ext.asyncio.session import AsyncSession

READ_SCORE_TIMEOUT = 10
# torii: el aura + name colour + grupos del jugador viajan en cada score para que el leaderboard de
# song-select (y el score detail) muestren el cosmetico de CUALQUIER jugador, no solo el local.
_COSMETIC_USER_INCLUDES = ["user.equipped_aura", "user.equipped_name_colour", "user.groups"]
DEFAULT_SCORE_INCLUDES = ["user", "user.country", "user.cover", "user.team", *_COSMETIC_USER_INCLUDES]
SCORE_DETAIL_INCLUDES = [
    "beatmap",
    "beatmapset",
    "position",
    "rank_global",
    "rank_country",
    "user",
    "user.country",
    "user.cover",
    "user.team",
    *_COSMETIC_USER_INCLUDES,
]
logger = log("Score")
LAST_CLIENT_HASH_KEY = "metadata:user:last_client_hash:{user_id}"


async def _store_last_client_hash(redis: Redis, user_id: int, version_hash: str) -> None:
    hash_value = (version_hash or "").strip().lower()
    if not hash_value:
        return
    try:
        await redis.set(
            LAST_CLIENT_HASH_KEY.format(user_id=user_id),
            hash_value,
            ex=60 * 60 * 24 * 120,  # 120 days
        )
    except Exception as e:
        logger.debug(f"Failed to store last client hash for user {user_id}: {e}")


def _format_client_version_label(client_version_result: VersionCheckResult) -> str | None:
    name = (client_version_result.client_name or "").strip()
    version = (client_version_result.version or "").strip()
    os_name = (client_version_result.os or "").strip()
    if not any((name, version, os_name)):
        return None
    base = " ".join(part for part in (name, version) if part).strip()
    if os_name:
        return f"{base} ({os_name})" if base else os_name
    return base or None


def _extract_user_agent_client_hint(user_agent: str) -> str | None:
    ua = (user_agent or "").strip()
    if not ua:
        return None

    lower = ua.lower()
    compact = "".join(lower.split())
    # Generic client UAs have no useful build information.
    if compact in {"osu!", "osu", "osu!lazer", "lazer"}:
        return None

    # Skip common browser UAs to avoid polluting DB with irrelevant long strings.
    if "mozilla/" in lower and all(marker not in lower for marker in ("osu", "tachyon", "shigetiro")):
        return None

    return ua[:180]


def _derive_client_version_label(
    client_version_result: VersionCheckResult,
    request: Request,
    version_hash: str,
) -> str | None:
    mapped = _format_client_version_label(client_version_result)

    user_agent_hint = _extract_user_agent_client_hint(request.headers.get("user-agent") or "")
    hash_value = (version_hash or "").strip()

    # If verification only produced a generic name (e.g. "osu!") and no explicit
    # version, prefer a richer client hint from user-agent when available.
    has_explicit_version = bool((client_version_result.version or "").strip())
    if mapped and has_explicit_version:
        return mapped
    if mapped and user_agent_hint and user_agent_hint.lower() != mapped.lower():
        return user_agent_hint
    if mapped and hash_value:
        return f"{mapped} (hash:{hash_value[:12]})"
    if mapped:
        return mapped
    if user_agent_hint:
        return user_agent_hint

    if hash_value:
        return f"hash:{hash_value[:20]}"

    return None


async def _process_user_achievement(score_id: int):
    async with with_db() as session:
        await process_achievements(session, get_redis(), score_id)


async def _process_user(score_id: int, user_id: int, redis: Redis, fetcher: Fetcher):
    # Use expire_on_commit=False here. process_user calls session.commit()
    # multiple times during stat / pp / leaderboard processing, and the
    # default behaviour expires every loaded attribute on managed objects.
    # Subsequent attribute reads (e.g. score.total_score, user.username)
    # then trigger a synchronous lazy-load, which crashes with
    # `greenlet_spawn has not been called` because we're not inside a
    # greenlet when accessed. Disabling expiration keeps the in-memory
    # attributes valid after commit and avoids the unnecessary refetch.
    from app.dependencies.database import engine as _engine
    from app.dependencies.database import release_session as _release_session
    from sqlmodel.ext.asyncio.session import AsyncSession as _AsyncSession

    # Explicit try/finally instead of `async with`. _process_user is awaited INLINE
    # in the submit-score request (and also scheduled as a background task). If the
    # osu! client disconnects while a slow pp calc runs the task gets cancelled, and
    # a bare `async with` would have its __aexit__ close() cancelled too, leaking the
    # connection idle-in-transaction with its row locks held. That is exactly what
    # produced the 2026-06 "Lock wait timeout" that blocked admin bans. release_session
    # shields rollback+close so the connection is always returned to the pool.
    session = _AsyncSession(_engine, expire_on_commit=False)
    try:
        user = await session.get(User, user_id)
        if not user:
            logger.warning(
                "User {user_id} not found when processing score {score_id}", user_id=user_id, score_id=score_id
            )
            return
        score = await session.get(Score, score_id)
        if not score:
            logger.warning(
                "Score {score_id} not found when processing user {user_id}", score_id=score_id, user_id=user_id
            )
            return
        score_token = (await session.exec(select(ScoreToken.id).where(ScoreToken.score_id == score_id))).first()
        if not score_token:
            logger.info(
                "ScoreToken for score {score_id} already expired/cleaned when processing user {user_id}; falling back to score_id",
                score_id=score_id,
                user_id=user_id,
            )
            score_token = score_id
        beatmap = (
            await session.exec(
                select(Beatmap.total_length, Beatmap.beatmap_status).where(Beatmap.id == score.beatmap_id)
            )
        ).first()
        if not beatmap:
            logger.warning(
                "Beatmap {beatmap_id} not found when processing user {user_id} for score {score_id}",
                beatmap_id=score.beatmap_id,
                user_id=user_id,
                score_id=score_id,
            )
            return
        await process_user(session, redis, fetcher, user, score, score_token, beatmap[0], BeatmapRankStatus(beatmap[1]))
    finally:
        await _release_session(session)


async def _process_user_background(score_id: int, user_id: int, redis: Redis, fetcher: Fetcher):
    t0 = time.time()
    try:
        await _process_user(score_id, user_id, redis, fetcher)
        logger.info(
            "[submit_score] background _process_user finished in {:.3f}s score_id={} user_id={}",
            time.time() - t0,
            score_id,
            user_id,
        )
    except Exception as e:
        logger.warning(
            "[submit_score] background _process_user FAILED in {:.3f}s score_id={} user_id={} err={}",
            time.time() - t0,
            score_id,
            user_id,
            e,
        )


async def _auto_restrict_exploit(
    db: AsyncSession,
    redis: Redis,
    user: User,
    request: Request | None,
    reason: str,
) -> None:
    """Automatically restrict accounts submitting unmistakably forged API payloads
    and blacklist their IP + hardware identifiers in Redis."""
    user_id = user.id
    if getattr(user, "is_admin", False) or user_id in settings.client_check_exempt_user_ids:
        logger.warning("[auto_restrict] skipped for exempt/admin user_id={} reason={}", user_id, reason)
        return

    client_ip = get_client_ip(request) if request is not None else None
    blacklisted_hwids: list[str] = []
    try:
        user.priv = 0
        db.add(user)
        db.add(
            UserAccountHistory(
                user_id=user_id,
                type=UserAccountHistoryType.RESTRICTION,
                permanent=True,
                length=0,
                description=f"[Auto-Anticheat] {reason[:450]}",
            )
        )
        await db.exec(
            delete(OAuthToken).where(
                OAuthToken.user_id == user_id,
                OAuthToken.client_id == settings.osu_client_id,
            )
        )
        await db.commit()
    except Exception as db_err:
        logger.warning("[auto_restrict] DB restriction failed user_id={} err={}", user_id, db_err)
        try:
            await db.rollback()
        except Exception:
            pass

    try:
        if client_ip and client_ip not in ("127.0.0.1", "::1", "unknown"):
            await redis.sadd("ip:blacklist", client_ip)
        if request is not None:
            blacklisted_hwids = await hwid_tracker.blacklist_headers(redis, request.headers)
        await redis.publish("osu-channel:user:invalidate", f'{{"user_id": {user_id}}}')
    except Exception as r_err:
        logger.warning("[auto_restrict] Redis blacklist failed user_id={} err={}", user_id, r_err)

    logger.warning(
        "[auto_restrict] RESTRICTED user_id={} ip={} hwids={} reason={}",
        user_id,
        client_ip,
        blacklisted_hwids,
        reason,
    )


async def _wait_for_replay_then_process(
    score_id: int,
    user_id: int,
    score_gamemode: GameMode,
    redis: Redis,
    fetcher: Fetcher,
) -> None:
    """Replay-gated PP & leaderboard processing for passed ranked scores.

    The Torii client submits PUT /solo/scores/{token} first and immediately calls
    Spectator.EndPlaying(), which writes the .osr replay and sets scores.has_replay=1
    within ~0.4-2.0s. API scripts never run a Spectator session and never upload a
    replay, so they permanently receive 0 PP and zero leaderboard placement.
    """
    # Wait up to ~75s for slow Wi-Fi / SignalR Spectator uploads or immediate client HTTPS fallback
    poll_delays = [0.4, 0.4, 0.5, 0.7] + [1.0] * 33 + [2.0] * 20
    replay_confirmed = False
    for delay in poll_delays:
        await asyncio.sleep(delay)
        try:
            async with with_db() as check_session:
                has_rep = (
                    await check_session.exec(select(Score.has_replay).where(Score.id == score_id))
                ).first()
            if has_rep:
                replay_confirmed = True
                break
        except Exception as poll_err:
            logger.debug("[replay_gate] poll failed score_id={} err={}", score_id, poll_err)

    if replay_confirmed:
        # Note: if client HTTPS fallback uploaded the replay during this window, it may have
        # already marked processed=True; check before running duplicate PP/stat passes.
        already_processed = False
        try:
            async with with_db() as check_proc:
                proc_row = (
                    await check_proc.exec(select(Score.processed).where(Score.id == score_id))
                ).first()
                already_processed = bool(proc_row)
        except Exception:
            pass
        if already_processed:
            logger.info("[replay_gate] score_id={} user_id={} already processed by HTTPS replay fallback", score_id, user_id)
            return

        logger.info("[replay_gate] replay confirmed score_id={} user_id={} -> processing PP/leaderboard", score_id, user_id)
        await _process_user_background(score_id, user_id, redis, fetcher)
        try:
            await refresh_user_cache_background(redis, user_id, score_gamemode)
        except Exception as c_err:
            logger.warning("[replay_gate] cache refresh failed score_id={} err={}", score_id, c_err)
        try:
            await _process_user_achievement(score_id)
        except Exception as a_err:
            logger.warning("[replay_gate] achievement check failed score_id={} err={}", score_id, a_err)
        return

    logger.warning(
        "[replay_gate] NO REPLAY after 75s score_id={} user_id={} -> withholding PP and leaderboard (0 PP, pending client recovery)",
        score_id,
        user_id,
    )
    try:
        async with with_db() as s:
            sc = await s.get(Score, score_id)
            if sc is not None and not sc.has_replay:
                sc.ranked = False
                sc.pp = 0
                sc.processed = True
                s.add(sc)
                await s.commit()
        await redis.publish("osu-channel:score:processed", f'{{"ScoreId": {score_id}}}')
    except Exception as fin_err:
        logger.warning("[replay_gate] finalize unranked failed score_id={} err={}", score_id, fin_err)

    # Track unsubmitted-replay count on the user's anti-cheat profile for Admin Panel visibility
    # (never auto-restricts the account; score remains 0 PP until client uploads verified .osr).
    try:
        from app.service import anticheat_telemetry_service
        async with with_db() as ac_db:
            await anticheat_telemetry_service.refresh_user_no_replay_metrics(ac_db, int(user_id))
    except Exception as nr_err:
        logger.warning("[replay_gate] no-replay telemetry update failed user_id={} err={}", user_id, nr_err)


async def submit_score(
    background_task: BackgroundTasks,
    info: SoloScoreSubmissionInfo,
    token: int,
    current_user: User,
    db: AsyncSession,
    redis: Redis,
    fetcher: Fetcher,
    request: Request | None = None,
    expected_beatmap_id: int | None = None,
):
    # 立即获取用户ID，避免后续的懒加载问题
    user_id = current_user.id

    logger.info(
        "[submit_score] start user_id={} token={} passed={} rank={}",
        user_id,
        token,
        info.passed,
        getattr(info, "rank", None),
    )

    if await current_user.is_restricted(db):
        raise HTTPException(
            status_code=403,
            detail="You are restricted from logging in or submitting scores on Torii.",
        )

    # Maintenance-mode gate. Admins are exempt so an admin can verify
    # the server is healthy mid-maintenance without flipping the toggle
    # off; everyone else gets a 503 with the operator-supplied message
    # so the client UI can show *why* their submit was rejected. We
    # check the flag against Redis here (single HGET, sub-millisecond)
    # rather than storing it in a column anyone has to refresh.
    if not getattr(current_user, "is_admin", False):
        from app.service.maintenance_mode import get_state
        m_state = await get_state(redis)
        if m_state.enabled:
            raise HTTPException(
                status_code=503,
                detail=m_state.message
                or "Score submission is temporarily disabled for maintenance.",
            )

    if not info.passed:
        info.rank = Rank.F

    score_token = (
        await db.exec(select(ScoreToken).options(joinedload(ScoreToken.beatmap)).where(ScoreToken.id == token))
    ).first()
    if not score_token or score_token.user_id != user_id:
        raise HTTPException(status_code=404, detail="Score token not found")

    if score_token.score_id:
        score = (
            await db.exec(
                select(Score).where(
                    Score.id == score_token.score_id,
                    Score.user_id == user_id,
                )
            )
        ).first()
        if not score:
            raise HTTPException(status_code=404, detail="Score not found")
    else:
        # Distributed lock: prevents two concurrent requests for the same token
        # from both seeing score_token.score_id=None and creating duplicate scores.
        lock_key = f"score:submit:lock:{token}"
        lock_acquired = await redis.set(lock_key, "1", nx=True, ex=30)

        if not lock_acquired:
            # Another request is already processing this token.
            # Wait briefly and re-check — the other request should have committed
            # score_token.score_id atomically inside process_score by now.
            await asyncio.sleep(0.5)
            await db.refresh(score_token)
            if not score_token.score_id:
                raise HTTPException(status_code=409, detail="Score submission already in progress")
            score = (
                await db.exec(
                    select(Score).where(
                        Score.id == score_token.score_id,
                        Score.user_id == user_id,
                    )
                )
            ).first()
            if not score:
                raise HTTPException(status_code=409, detail="Score not found after concurrent submission")
            logger.info(
                "[submit_score] concurrent request resolved via lock check, returning existing score_id={}",
                score_token.score_id,
            )
        else:
            try:
                beatmap = score_token.beatmap_id

                try:
                    cache_service = get_beatmap_cache_service(redis, fetcher)
                    await cache_service.smart_preload_for_score(beatmap)
                except Exception as e:
                    logger.debug(f"Beatmap preload failed for {beatmap}: {e}")

                try:
                    db_beatmap = await Beatmap.get_or_fetch(db, fetcher, bid=beatmap)
                except HTTPError:
                    raise HTTPException(status_code=404, detail="Beatmap not found")

                # Torii anti-exploit sanity checks + auto-restrict trap
                if expected_beatmap_id is not None and score_token.beatmap_id != expected_beatmap_id:
                    await _auto_restrict_exploit(
                        db, redis, current_user, request,
                        f"Score token beatmap_id swap (token={score_token.beatmap_id} path={expected_beatmap_id})",
                    )
                    raise HTTPException(status_code=403, detail="Score rejected: beatmap mismatch.")

                if request is not None and user_id not in settings.client_check_exempt_user_ids:
                    bound_hwid = await redis.get(f"score_token:hwid:{token}")
                    if isinstance(bound_hwid, bytes):
                        bound_hwid = bound_hwid.decode("utf-8", errors="ignore")
                    req_hwid = (request.headers.get("x-torii-hwid") or "").strip().lower()
                    if bound_hwid and req_hwid and bound_hwid != req_hwid:
                        logger.warning(
                            "[submit_score] REJECTED token HWID mismatch user_id={} token={}",
                            user_id, token,
                        )
                        raise HTTPException(status_code=403, detail="Score rejected: session device mismatch.")

                if info.accuracy < 0.0 or info.accuracy > 1.0001 or any((v or 0) < 0 for v in (info.statistics or {}).values()):
                    await _auto_restrict_exploit(
                        db, redis, current_user, request,
                        f"Forged accuracy or negative hit stats (acc={info.accuracy}, beatmap={beatmap})",
                    )
                    raise HTTPException(status_code=403, detail="Score rejected: invalid statistics.")

                _s_great = int((info.statistics or {}).get(HitResult.GREAT, 0) or 0)
                _s_ok = int((info.statistics or {}).get(HitResult.OK, 0) or 0)
                _s_meh = int((info.statistics or {}).get(HitResult.MEH, 0) or 0)
                _s_miss = int((info.statistics or {}).get(HitResult.MISS, 0) or 0)
                _s_perf = int((info.statistics or {}).get(HitResult.PERFECT, 0) or 0)
                _s_good = int((info.statistics or {}).get(HitResult.GOOD, 0) or 0)

                if info.passed and _s_miss > 0 and info.accuracy >= 0.9999:
                    await _auto_restrict_exploit(
                        db, redis, current_user, request,
                        f"Impossible 100% accuracy with misses={_s_miss} on beatmap={beatmap}",
                    )
                    raise HTTPException(status_code=403, detail="Score rejected: impossible accuracy.")

                if info.total_score_without_mods < 0 or info.total_score_without_mods > 2_500_000 or info.total_score < 0 or info.total_score > 6_000_000:
                    await _auto_restrict_exploit(
                        db, redis, current_user, request,
                        f"Forged score bounds total={info.total_score} base={info.total_score_without_mods} beatmap={beatmap}",
                    )
                    raise HTTPException(status_code=403, detail="Score rejected: invalid score bounds.")

                max_allowed_combo = max((db_beatmap.max_combo or 0) * 3, 50_000)
                if info.max_combo < 0 or info.max_combo > max_allowed_combo:
                    await _auto_restrict_exploit(
                        db, redis, current_user, request,
                        f"Forged max_combo={info.max_combo} map_max={db_beatmap.max_combo} beatmap={beatmap}",
                    )
                    raise HTTPException(status_code=403, detail="Score rejected: invalid max combo.")

                _mod_acronyms = {str((_m.get("acronym") or "")).upper() for _m in (info.mods or []) if isinstance(_m, dict)}
                _has_early_pass_mod = bool(_mod_acronyms & {"NF", "AT", "CN", "TP"})
                _is_ranked_map = db_beatmap.beatmap_status.has_pp()

                # Reject absurdly instant (<5s) ranked passes without auto-restricting:
                # legitimate players can finish early with NF quit, Torii Skip Breaks,
                # or high DT/WU speed multipliers, so wall-clock duration must NEVER auto-ban.
                if (
                    info.passed
                    and _is_ranked_map
                    and not _has_early_pass_mod
                    and getattr(db_beatmap, "hit_length", 0)
                    and db_beatmap.hit_length >= 45
                    and score_token.created_at is not None
                ):
                    _now_utc = utcnow()
                    if _now_utc.tzinfo is None:
                        _now_utc = _now_utc.replace(tzinfo=UTC)
                    _created_utc = (
                        score_token.created_at.replace(tzinfo=UTC)
                        if score_token.created_at.tzinfo is None
                        else score_token.created_at.astimezone(UTC)
                    )
                    elapsed_sec = (_now_utc - _created_utc).total_seconds()
                    if elapsed_sec < 5.0:
                        logger.warning(
                            "[submit_score] Rejected instant ranked pass user_id={} beatmap={} elapsed={:.1f}s hit_length={}s",
                            user_id, beatmap, elapsed_sec, db_beatmap.hit_length,
                        )
                        raise HTTPException(status_code=400, detail="Score rejected: play duration too short.")

                _map_objects = int((db_beatmap.count_circles or 0) + (db_beatmap.count_sliders or 0) + (db_beatmap.count_spinners or 0))
                if info.passed and _map_objects >= 20:
                    if info.ruleset_id == 0:
                        _tot_hits = _s_great + _s_ok + _s_meh + _s_miss
                        if _tot_hits > int(_map_objects * 1.5) + 40:
                            await _auto_restrict_exploit(
                                db, redis, current_user, request,
                                f"Forged osu hit count hits={_tot_hits} vs map_objects={_map_objects} beatmap={beatmap}",
                            )
                            raise HTTPException(status_code=403, detail="Score rejected: invalid hit object count.")
                        if not _has_early_pass_mod and _is_ranked_map and (_tot_hits == 0 or _tot_hits < int(_map_objects * 0.5) - 20):
                            logger.warning(
                                "[submit_score] Rejected incomplete ranked osu pass user_id={} beatmap={} hits={} map_objects={}",
                                user_id, beatmap, _tot_hits, _map_objects,
                            )
                            raise HTTPException(status_code=400, detail="Score rejected: incomplete hit object count.")
                        if _s_great == 0 and _s_ok == 0 and _s_meh == 0 and info.accuracy > 0.05:
                            await _auto_restrict_exploit(
                                db, redis, current_user, request,
                                f"Impossible accuracy={info.accuracy} with zero hits on beatmap={beatmap}",
                            )
                            raise HTTPException(status_code=403, detail="Score rejected: invalid accuracy.")
                    elif info.ruleset_id == 1:
                        _tot_hits = _s_great + _s_ok + _s_miss
                        if _tot_hits > int(_map_objects * 1.8) + 40:
                            await _auto_restrict_exploit(
                                db, redis, current_user, request,
                                f"Forged taiko hit count hits={_tot_hits} vs map_objects={_map_objects} beatmap={beatmap}",
                            )
                            raise HTTPException(status_code=403, detail="Score rejected: invalid hit object count.")
                    elif info.ruleset_id == 3:
                        _tot_hits = _s_perf + _s_great + _s_good + _s_ok + _s_meh + _s_miss
                        if _tot_hits > int(_map_objects * 3.5) + 60:
                            await _auto_restrict_exploit(
                                db, redis, current_user, request,
                                f"Forged mania hit count hits={_tot_hits} vs map_objects={_map_objects} beatmap={beatmap}",
                            )
                            raise HTTPException(status_code=403, detail="Score rejected: invalid hit object count.")

                status = db_beatmap.beatmap_status

                t0 = time.time()
                logger.info("[submit_score] calling process_score user_id={} beatmap_id={} status={}", user_id, beatmap, status)

                score = await process_score(
                    current_user,
                    beatmap,
                    status.has_pp() or settings.enable_all_beatmap_pp,
                    score_token,
                    info,
                    db,
                )

                logger.info(
                    "[submit_score] process_score done in {:.3f}s score_id={} user_id={} beatmap_id={}",
                    time.time() - t0,
                    score.id,
                    user_id,
                    beatmap,
                )
            finally:
                # Release the lock now. score_token.score_id was committed atomically
                # inside process_score, so any subsequent request for this token will
                # find score_id set and return the existing score (no duplicate).
                await redis.delete(lock_key)

            score_id = score.id
            score_beatmap_id = score.beatmap_id

            t_commit = time.time()
            # Refresh MySQL REPEATABLE READ snapshot so we see the committed state.
            await db.commit()
            await db.refresh(score)
            logger.info(
                "[submit_score] db commit+refresh done in {:.3f}s score_id={}",
                time.time() - t_commit,
                score_id,
            )

            if isinstance(getattr(info, "torii_raw_input", None), dict):
                try:
                    from app.service.anticheat_telemetry_service import persist_score_raw_hid_telemetry
                    async with with_db() as hid_db:
                        await persist_score_raw_hid_telemetry(
                            hid_db,
                            score_id=int(score_id),
                            user_id=int(user_id),
                            beatmap_id=int(score_beatmap_id) if score_beatmap_id is not None else None,
                            raw_input=info.torii_raw_input,
                        )
                except Exception as hid_err:
                    logger.warning("[submit_score] raw hid telemetry persist skipped score_id={} err={}", score_id, hid_err)

            # Replay-gated PP & leaderboard: for passed ranked scores (non-exempt users),
            # defer _process_user until Spectator uploads the real .osr replay (has_replay=1).
            _deferred_for_replay = False
            if score.passed and score.ranked and user_id not in settings.client_check_exempt_user_ids:
                _deferred_for_replay = True
                logger.info(
                    "[submit_score] deferring PP/leaderboard until Spectator replay arrives score_id={} user_id={}",
                    score_id,
                    user_id,
                )
                background_task.add_task(
                    _wait_for_replay_then_process, score_id, user_id, score.gamemode, redis, fetcher
                )
            elif score.passed:
                t_user = time.time()
                logger.info("[submit_score] BEFORE _process_user score_id={} user_id={}", score_id, user_id)
                _process_user_succeeded = False
                try:
                    # Bound inline user processing to 3.5s so client never hits the 30s timeout
                    # when beatmaps are slow to download or calculate. If it exceeds 3.5s,
                    # we return the score immediately and offload the rest to background_task.
                    await asyncio.wait_for(
                        _process_user(score_id, user_id, redis, fetcher),
                        timeout=3.5,
                    )
                    _process_user_succeeded = True
                    logger.info(
                        "[submit_score] AFTER _process_user in {:.3f}s score_id={} user_id={}",
                        time.time() - t_user,
                        score_id,
                        user_id,
                    )
                except asyncio.TimeoutError:
                    logger.warning(
                        "[submit_score] _process_user timed out after 3.5s for score_id={} user_id={} — offloading to background",
                        score_id,
                        user_id,
                    )
                    _process_user_succeeded = False
                except Exception as e:
                    logger.warning(
                        "[submit_score] _process_user FAILED in {:.3f}s score_id={} user_id={} err={}",
                        time.time() - t_user,
                        score_id,
                        user_id,
                        e,
                    )

                # ─── Self-heal: verify the leaderboard row landed ───
                #
                # _process_user is supposed to write a TotalScoreBestScore
                # for this (user, beatmap) so the leaderboard query sees
                # the just-submitted score. Several failure modes have
                # historically been swallowed silently inside that path
                # (greenlet errors mid-commit, transient DB hiccups,
                # subscriber publishes that raise after the row had
                # already been queued for insert but before the commit
                # landed, ...) and the next leaderboard fetch from the
                # client returned an empty "Overall Ranking" panel.
                #
                # The verify is a sanity check — if it misses, we schedule
                # a background retry. We DO NOT re-run _process_user inline
                # here: the previous version did and it was doubling the
                # response latency for every single submission (the verify
                # query referenced a non-existent column, AttributeError
                # was swallowed into "row missing", retry path triggered
                # unconditionally, scoring screen "Overall Ranking" hung
                # while we ran process_user a second time). Background
                # task is the right safety net — it doesn't block the
                # client's score-result UI.
                #
                # Subtlety: _process_user runs in a DEDICATED session and
                # commits there. The outer `db` session has a stale MVCC
                # snapshot under MySQL REPEATABLE READ — a fresh SELECT
                # won't see the row even though it's committed. We commit
                # `db` first to refresh the snapshot, then verify.
                if _process_user_succeeded:
                    await db.commit()

                    try:
                        leaderboard_row = (
                            await db.exec(
                                select(TotalScoreBestScore.score_id).where(
                                    TotalScoreBestScore.score_id == score_id,
                                )
                            )
                        ).first()
                    except Exception as verify_err:
                        leaderboard_row = None
                        logger.warning(
                            "[submit_score] verify-leaderboard query failed score_id={} err={}",
                            score_id,
                            verify_err,
                        )
                else:
                    leaderboard_row = None

                if not _process_user_succeeded:
                    # The inline call raised — schedule a background pass
                    # so the score eventually finishes processing without
                    # delaying the response.
                    logger.info(
                        "[submit_score] _process_user did not succeed for score_id={} "
                        "— scheduling background retry",
                        score_id,
                    )
                    background_task.add_task(
                        _process_user_background, score_id, user_id, redis, fetcher
                    )
                elif leaderboard_row is None:
                    # process_user claimed success and committed, but the
                    # row isn't visible. Either MVCC is still holding a
                    # stale snapshot (rare after the commit above, but
                    # possible across replication boundaries) or the row
                    # legitimately wasn't written (e.g. the score didn't
                    # improve the user's previous best on this beatmap,
                    # so no TotalScoreBestScore was created for this
                    # score_id). The latter is normal — DON'T block on
                    # a retry. Schedule a background pass as a cheap
                    # safety net for the rare bug case.
                    logger.info(
                        "[submit_score] no leaderboard row for score_id={} after "
                        "successful _process_user — likely a non-improving score; "
                        "scheduling background pass as safety net",
                        score_id,
                    )
                    background_task.add_task(
                        _process_user_background, score_id, user_id, redis, fetcher
                    )
            else:
                logger.info(
                    "[submit_score] scheduling background _process_user for failed score_id={} user_id={}",
                    score_id,
                    user_id,
                )
                background_task.add_task(_process_user_background, score_id, user_id, redis, fetcher)

    # _process_user runs in a dedicated session.
    # Commit before re-reading to avoid stale snapshots (e.g. MySQL REPEATABLE READ).
    # Use the cached score_id local instead of `score.id`: the verify-leaderboard
    # block above issues its own db.commit() to refresh the MVCC snapshot, and
    # the default expire_on_commit=True on this session expires every loaded
    # attribute on managed entities. Reading `score.id` here would then trigger
    # a sync lazy-load — which crashes with `greenlet_spawn has not been called`
    # in this async context and bubbles up as a 500. score_id was captured
    # earlier as a plain int, so it sidesteps the expired state entirely.
    response_score_id = score_id
    t_commit2 = time.time()
    await db.commit()
    logger.info(
        "[submit_score] pre-response db.commit done in {:.3f}s score_id={}",
        time.time() - t_commit2,
        response_score_id,
    )

    # Build response from final score object (after processing).
    await db.refresh(score)

    # Build response from final score object (after processing)
    t_resp = time.time()
    resp = await ScoreModel.transform(score)
    logger.info("[submit_score] ScoreModel.transform done in {:.3f}s score_id={}", time.time() - t_resp, resp["id"])

    score_gamemode = score.gamemode

    # Kick off cache refresh & achievements as background tasks unless deferred for replay verification
    if not locals().get("_deferred_for_replay", False):
        if user_id is not None:
            background_task.add_task(refresh_user_cache_background, redis, user_id, score_gamemode)

        # Achievements can stay async
        background_task.add_task(_process_user_achievement, resp["id"])

    logger.info("[submit_score] END user_id={} score_id={}", user_id, resp["id"])
    return resp


async def _preload_beatmap_for_pp_calculation(beatmap_id: int) -> None:
    """
    预缓存beatmap文件以加速PP计算
    当玩家开始游玩时异步预加载beatmap原始文件到Redis缓存
    """
    # 检查是否启用了beatmap预加载功能
    if not settings.enable_beatmap_preload:
        return

    try:
        # 异步获取fetcher和redis连接
        fetcher = await get_fetcher()
        redis = get_redis()

        # 检查是否已经缓存，避免重复下载
        cache_key = f"beatmap:{beatmap_id}:raw"
        if await redis.exists(cache_key):
            logger.debug(f"Beatmap {beatmap_id} already cached, skipping preload")
            return

        await fetcher.get_or_fetch_beatmap_raw(redis, beatmap_id)
        logger.debug(f"Successfully preloaded beatmap {beatmap_id} for PP calculation")

    except Exception as e:
        # 预缓存失败不应该影响正常游戏流程
        logger.warning(f"Failed to preload beatmap {beatmap_id}: {e}")


LeaderboardScoreType = ScoreModel.generate_typeddict(tuple(DEFAULT_SCORE_INCLUDES)) | LegacyScoreResp
ScoreDetailType = ScoreModel.generate_typeddict(tuple(SCORE_DETAIL_INCLUDES)) | LegacyScoreResp


class BeatmapUserScore(BaseModel):
    position: int
    score: LeaderboardScoreType  # pyright: ignore[reportInvalidTypeForm]


class BeatmapScores(BaseModel):
    scores: list[LeaderboardScoreType]  # pyright: ignore[reportInvalidTypeForm]
    user_score: BeatmapUserScore | None = None
    score_count: int = 0


@router.get(
    "/scores/{score_id}",
    tags=["成绩"],
    responses={
        200: api_doc(
            "获取指定成绩详情。",
            ScoreDetailType,
            SCORE_DETAIL_INCLUDES,
        )
    },
    name="获取成绩详情",
    description="根据成绩 ID 获取完整成绩信息（含玩家、谱面与排行位置）。",
)
async def get_score_by_id(
    db: Database,
    api_version: APIVersion,
    score_id: Annotated[int, Path(description="成绩 ID")],
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    legacy_only: Annotated[bool | None, Query(description="是否只查询 Stable 分数")] = None,
):
    show_nsfw_media = await UserModel.viewer_allows_nsfw_media(current_user)
    score = (
        await db.exec(
            select(Score).where(
                Score.id == score_id,
                ~User.is_restricted_query(col(Score.user_id)),
            )
        )
    ).first()
    if not score:
        raise HTTPException(status_code=404, detail="Score not found")

    return await score.to_resp(
        db,
        api_version,
        includes=SCORE_DETAIL_INCLUDES,
        show_nsfw_media=show_nsfw_media,
    )


@router.get(
    "/beatmaps/{beatmap_id}/scores",
    tags=["成绩"],
    responses={
        200: {
            "model": BeatmapScores,
            "description": (
                "排行榜及当前用户成绩。\n\n"
                f"如果 `x-api-version >= 20220705`，返回值为 `BeatmapScores[Score]`"
                f" （包含：{', '.join([f'`{inc}`' for inc in DEFAULT_SCORE_INCLUDES])}），"
                "否则 for `BeatmapScores[LegacyScoreResp]`。"
            ),
        }
    },
    name="获取谱面排行榜",
    description="获取指定谱面在特定条件下的排行榜及当前用户成绩。",
)
async def get_beatmap_scores(
    db: Database,
    api_version: APIVersion,
    beatmap_id: Annotated[int, Path(description="谱面 ID")],
    mode: Annotated[GameMode, Query(description="指定 ruleset")],
    mods: Annotated[list[str], Query(default_factory=set, alias="mods[]", description="筛选使用的 Mods (可选，多值)")],
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    fetcher: Annotated[Fetcher, Depends(get_fetcher)],
    legacy_only: Annotated[bool | None, Query(description="是否只查询 Stable 分数")] = None,
    type: Annotated[
        LeaderboardType,
        Query(
            description=("排行榜类型：GLOBAL 全局 / COUNTRY 国家 / FRIENDS 好友 / TEAM 战队"),
        ),
    ] = LeaderboardType.GLOBAL,
    limit: Annotated[int, Query(ge=1, le=200, description="返回条数 (1-200)")] = 50,
    pp_variant: Annotated[str | None, Query(description="pp variant: stable / pp_dev")] = None,
):
    # Ensure beatmap exists in local DB, fetch if missing
    try:
        await Beatmap.get_or_fetch(db, fetcher, bid=beatmap_id)
    except Exception as e:
        logger.warning(f"Failed to fetch beatmap {beatmap_id} for leaderboard: {e}")

    resolved_pp_variant = normalize_pp_variant(pp_variant)

    show_nsfw_media = await UserModel.viewer_allows_nsfw_media(current_user)
    all_scores, user_score, count = await get_leaderboard(
        db,
        beatmap_id,
        mode,
        type=type,
        user=current_user,
        limit=limit,
        mods=sorted(mods),
    )

    # Build score responses
    all_score_resps = [
        await score.to_resp(
            db,
            api_version,
            includes=DEFAULT_SCORE_INCLUDES,
            show_nsfw_media=show_nsfw_media,
        )
        for score in all_scores
    ]

    user_score_resp = (
        await user_score.to_resp(
            db,
            api_version,
            includes=DEFAULT_SCORE_INCLUDES,
            show_nsfw_media=show_nsfw_media,
        )
        if user_score
        else None
    )

    # Apply pp-dev variant PP values if requested.
    # Scores are already sorted by stable PP from the leaderboard query;
    # pp-dev may reorder them visually but we leave the ordering as-is
    # since the leaderboard position is determined server-side by stable PP.
    if resolved_pp_variant == "pp_dev":
        all_scores_for_variant = list(all_scores)
        if user_score:
            all_scores_for_variant.append(user_score)
        all_resps_for_variant = list(all_score_resps)
        if user_score_resp:
            all_resps_for_variant.append(user_score_resp)

        pp_by_score_id = await get_score_pp_variant_batch(
            session=db,
            scores=all_scores_for_variant,
            pp_variant=resolved_pp_variant,
            redis=get_redis(),
            fetcher=fetcher,
            recalc_top_n=len(all_scores_for_variant),
        )
        apply_pp_variant_to_score_responses(
            scores=all_scores_for_variant,
            score_responses=all_resps_for_variant,
            pp_by_score_id=pp_by_score_id,
            add_weight=False,
        )

    return {
        "scores": all_score_resps,
        "user_score": (
            {
                "score": user_score_resp,
                "position": (
                    await get_score_position_by_id(
                        db,
                        user_score.beatmap_id,
                        user_score.id,
                        mode=user_score.gamemode,
                        user=user_score.user,
                    )
                    or 0
                ),
            }
            if user_score and user_score_resp
            else None
        ),
        "score_count": count,
    }


@router.get(
    "/beatmaps/{beatmap_id}/scores/users/{user_id}",
    tags=["成绩"],
    responses={
        200: {
            "model": BeatmapUserScore,
            "description": (
                "指定用户在指定谱面上的最高成绩\n\n"
                "如果 `x-api-version >= 20220705`，返回值为 `BeatmapUserScore[Score]`，"
                f" （包含：{', '.join([f'`{inc}`' for inc in DEFAULT_SCORE_INCLUDES])}），"
                "否则为 `BeatmapUserScore[LegacyScoreResp]`。"
            ),
        }
    },
    name="获取用户谱面最高成绩",
    description="获取指定用户在指定谱面上的最高成绩。",
)
async def get_user_beatmap_score(
    db: Database,
    api_version: APIVersion,
    beatmap_id: Annotated[int, Path(description="谱面 ID")],
    user_id: Annotated[int, Path(description="用户 ID")],
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    legacy_only: Annotated[bool | None, Query(description="是否只查询 Stable 分数")] = None,
    mode: Annotated[GameMode | None, Query(description="指定 ruleset (可选)")] = None,
    mods: Annotated[str | None, Query(description="筛选使用的 Mods (暂未实现)")] = None,
):
    show_nsfw_media = await UserModel.viewer_allows_nsfw_media(current_user)
    user_score = (
        await db.exec(
            select(Score)
            .where(
                Score.gamemode == mode if mode is not None else True,
                Score.beatmap_id == beatmap_id,
                Score.user_id == user_id,
                col(Score.passed).is_(True),
            )
            .order_by(col(Score.total_score).desc())
            .limit(1)
        )
    ).first()

    if not user_score:
        raise HTTPException(
            status_code=404,
            detail=f"Cannot find user {user_id}'s score on this beatmap",
        )
    else:
        resp = await user_score.to_resp(
            db,
            api_version=api_version,
            includes=DEFAULT_SCORE_INCLUDES,
            show_nsfw_media=show_nsfw_media,
        )
        return {
            "position": (
                await get_score_position_by_id(
                    db,
                    user_score.beatmap_id,
                    user_score.id,
                    mode=user_score.gamemode,
                    user=user_score.user,
                )
                or 0
            ),
            "score": resp,
        }


@router.get(
    "/beatmaps/{beatmap_id}/scores/users/{user_id}/all",
    tags=["成绩"],
    responses={
        200: api_doc(
            (
                "用户谱面全部成绩\n\n"
                "如果 `x-api-version >= 20220705`，返回值为 `Score`列表，"
                "否则为 `LegacyScoreResp`列表。"
            ),
            list[ScoreModel] | list[LegacyScoreResp],
            DEFAULT_SCORE_INCLUDES,
        )
    },
    name="获取用户谱面全部成绩",
    description="获取指定用户在指定谱面上的全部成绩列表。",
)
async def get_user_all_beatmap_scores(
    db: Database,
    api_version: APIVersion,
    beatmap_id: Annotated[int, Path(description="谱面 ID")],
    user_id: Annotated[int, Path(description="用户 ID")],
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    legacy_only: Annotated[bool | None, Query(description="是否只查询 Stable 分数")] = None,
    ruleset: Annotated[GameMode | None, Query(description="指定 ruleset (可选)")] = None,
):
    show_nsfw_media = await UserModel.viewer_allows_nsfw_media(current_user)
    all_user_scores = (
        await db.exec(
            select(Score)
            .where(
                Score.gamemode == ruleset if ruleset is not None else True,
                Score.beatmap_id == beatmap_id,
                Score.user_id == user_id,
                col(Score.passed).is_(True),
                ~User.is_restricted_query(col(Score.user_id)),
            )
            .order_by(col(Score.total_score).desc())
        )
    ).all()

    return [
        await score.to_resp(
            db,
            api_version,
            includes=DEFAULT_SCORE_INCLUDES,
            show_nsfw_media=show_nsfw_media,
        )
        for score in all_user_scores
    ]


@router.post(
    "/beatmaps/{beatmap_id}/solo/scores",
    tags=["游玩"],
    response_model=ScoreTokenResp,
    name="创建单曲成绩提交令牌",
    description="\n为指定谱面创建一次性的成绩提交令牌。",
)
async def create_solo_score(
    background_task: BackgroundTasks,
    request: Request,
    db: Database,
    redis: Redis,
    fetcher: Fetcher,
    verification_service: ClientVerificationService,
    beatmap_id: Annotated[int, Path(description="谱面 ID")],
    beatmap_hash: Annotated[str, Form(description="谱面文件哈希")],
    ruleset_id: Annotated[int, Form(..., description="ruleset 数字 ID (0-3)")],
    current_user: ClientUser,
    version_hash: Annotated[str, Form(description="游戏版本哈希")] = "",
    ruleset_hash: Annotated[str, Form(description="ruleset 版本哈希")] = "",
):
    # 立即获取用户ID，避免懒加载问题
    user_id = current_user.id

    try:
        gamemode = GameMode.from_int(ruleset_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid ruleset ID")

    _score_exempt = user_id in settings.client_check_exempt_user_ids
    if not _score_exempt:
        _hdr_ok, _hdr_reason = client_attestation.has_valid_torii_client_headers(
            request.headers,
            require_v2=settings.require_client_attestation,
        )
        if not _hdr_ok:
            raise HTTPException(
                status_code=403,
                detail="Only the official Torii client is allowed to submit scores.",
            )
    _att_ok, _att_reason = await client_attestation.verify_attestation(
        redis,
        request.headers,
        action=f"score:{beatmap_id}",
        version_hash=version_hash,
        require=(settings.require_client_attestation and not _score_exempt),
    )
    if not _att_ok:
        logger.warning(f"Solo score attestation failed for user {user_id} on beatmap {beatmap_id}: {_att_reason}")
        raise HTTPException(
            status_code=403,
            detail="Client integrity verification failed. Please update to the latest official Torii client.",
        )

    client_version = await verification_service.validate_client_version(version_hash)

    # torii: las cuentas de prueba propias corren builds compilados a mano, o sea
    # con un hash que por definicion no esta registrado. Se las exime aca tambien y
    # no solo en el login, si no entrarian pero no podrian mandar un score, que es
    # justo lo que hay que poder probar.
    if not client_version and user_id not in settings.client_check_exempt_user_ids:
        if version_hash:
            await verification_service.record_unknown_hash(
                version_hash,
                user_agent=request.headers.get("user-agent") or "",
                user_id=user_id,
                source="create_solo_score_blocked",
            )
        logger.info(
            f"Client version check failed for user {current_user.id} on beatmap {beatmap_id} "
            f"(version hash: {version_hash})"
        )
        raise HTTPException(status_code=422, detail="invalid client hash")
    if client_version and not any((client_version.client_name, client_version.version, client_version.os)) and version_hash:
        await verification_service.record_unknown_hash(
            version_hash,
            user_agent=request.headers.get("user-agent") or "",
            user_id=user_id,
            source="create_solo_score",
        )

    await _store_last_client_hash(redis, user_id, version_hash)

    if await current_user.is_restricted(db):
        raise HTTPException(
            status_code=403,
            detail="You are restricted from creating score tokens on Torii.",
        )

    # Per-user score token rate limit (prevents token farming / spam)
    if user_id not in settings.client_check_exempt_user_ids:
        _tok_rl_key = f"ratelimit:score_token:{user_id}"
        _tok_cnt = await redis.incr(_tok_rl_key)
        if _tok_cnt == 1:
            await redis.expire(_tok_rl_key, 60)
        elif _tok_cnt > 25:
            raise HTTPException(status_code=429, detail="Too many score token requests. Please slow down.")

    try:
        beatmap = await Beatmap.get_or_fetch(db, fetcher, bid=beatmap_id)
    except (ValueError, LookupError):
        beatmap = None
    if not beatmap:
        raise HTTPException(status_code=404, detail="beatmap not found")

    # Local uploads can end up with hash drift between editor/export/import paths.
    # For local maps we trust the beatmap_id and only enforce hash for non-local maps.
    if not beatmap.is_local and beatmap.checksum and beatmap.checksum.lower() != beatmap_hash.lower():
        try:
            fresh_resp = await fetcher.get_beatmap(beatmap_id, None)
            fresh_checksum = (fresh_resp.get("checksum") or "").lower()
            if fresh_checksum != beatmap_hash.lower():
                try:
                    by_md5 = await fetcher.get_beatmap(None, beatmap_hash.lower())
                    if int(by_md5.get("id") or 0) == beatmap_id:
                        fresh_resp = by_md5
                        fresh_checksum = (by_md5.get("checksum") or "").lower()
                except Exception:
                    pass
            if fresh_checksum and fresh_checksum == beatmap_hash.lower():
                beatmap.checksum = fresh_checksum
                fresh_ranked = fresh_resp.get("ranked")
                if fresh_ranked is not None:
                    try:
                        from app.database.beatmap import BeatmapRankStatus

                        beatmap.beatmap_status = BeatmapRankStatus(int(fresh_ranked))
                    except (TypeError, ValueError):
                        pass
                db.add(beatmap)
                await db.commit()
                await db.refresh(beatmap)
                try:
                    from app.database.beatmap import clear_cached_beatmap_raws
                    from app.dependencies.storage import get_storage_service
                    from app.service.beatmapset_cache_service import get_beatmapset_cache_service

                    cache_svc = get_beatmapset_cache_service(redis)
                    await cache_svc.invalidate_beatmapset_cache(beatmap.beatmapset_id)
                    await cache_svc.invalidate_beatmap_lookup_cache(beatmap_id)
                    await clear_cached_beatmap_raws(redis, [beatmap_id])
                    storage = get_storage_service()
                    osz_cache = f"cache/beatmapsets/{beatmap.beatmapset_id}.osz"
                    if await storage.is_exists(osz_cache):
                        await storage.delete_file(osz_cache)
                except Exception as cache_err:
                    logger.debug("Cache invalidation after score checksum heal failed: {}", cache_err)
                logger.info(
                    "Beatmap {} checksum updated from mirrors (client had newer version): {}",
                    beatmap_id,
                    fresh_checksum,
                )
            else:
                raise HTTPException(status_code=422, detail="invalid or missing beatmap_hash")
        except HTTPException:
            raise
        except Exception as refetch_err:
            logger.warning("Failed to re-fetch beatmap {} for checksum update: {}", beatmap_id, refetch_err)
            raise HTTPException(status_code=422, detail="invalid or missing beatmap_hash")

    if not (result := gamemode.check_ruleset_version(ruleset_hash)):
        logger.info(
            f"Ruleset version check failed for user {current_user.id} on beatmap {beatmap_id} "
            f"(ruleset: {ruleset_id}, hash: {ruleset_hash})"
        )
        raise HTTPException(
            status_code=422,
            detail=result.error_msg or "Ruleset version check failed",
        )

    # 确保谱面存在于数据库中，防止外键约束失败
    try:
        await Beatmap.get_or_fetch(db, fetcher, bid=beatmap_id)
    except (ValueError, LookupError):
        raise HTTPException(status_code=404, detail="beatmap not found")

    background_task.add_task(_preload_beatmap_for_pp_calculation, beatmap_id)
    client_version_label = _derive_client_version_label(client_version, request, version_hash)
    try:
        await LoginLogService.attach_client_identity_to_recent_login(
            db=db,
            user_id=user_id,
            request=request,
            client_hash=version_hash,
            client_label=client_version_label,
        )
    except Exception as e:
        logger.debug(f"Failed to backfill login client identity for user {user_id}: {e}")

    async with db:
        score_token = ScoreToken(
            user_id=user_id,
            beatmap_id=beatmap_id,
            ruleset_id=GameMode.from_int(ruleset_id),
            client_version=client_version_label,
        )
        db.add(score_token)
        await db.commit()
        await db.refresh(score_token)
        _req_hwid = (request.headers.get("x-torii-hwid") or "").strip().lower()
        if hwid_tracker.is_valid(_req_hwid):
            try:
                await redis.set(f"score_token:hwid:{score_token.id}", _req_hwid, ex=7200)
            except Exception:
                pass
        logger.debug(
            "User {user_id} created solo score {score_token} for beatmap {beatmap_id} "
            "(mode: {mode}), using client {client_version}",
            user_id=user_id,
            score_token=score_token.id,
            beatmap_id=beatmap_id,
            mode=ruleset_id,
            client_version=client_version_label or "unknown",
        )
        return ScoreTokenResp.from_db(score_token)


@router.put(
    "/beatmaps/{beatmap_id}/solo/scores/{token}",
    tags=["游玩"],
    name="提交单曲成绩",
    description="\n使用令牌提交单曲成绩。",
    responses={200: api_doc("单曲成绩提交结果。", ScoreModel)},
)
async def submit_solo_score(
    request: Request,
    background_task: BackgroundTasks,
    db: Database,
    beatmap_id: Annotated[int, Path(description="谱面 ID")],
    token: Annotated[int, Path(description="成绩令牌 ID")],
    info: Annotated[SoloScoreSubmissionInfo, Body(description="成绩提交信息")],
    current_user: ClientUser,
    redis: Redis,
    fetcher: Fetcher,
):
    return await submit_score(
        background_task,
        info,
        token,
        current_user,
        db,
        redis,
        fetcher,
        request=request,
        expected_beatmap_id=beatmap_id,
    )


@router.post(
    "/rooms/{room_id}/playlist/{playlist_id}/scores",
    tags=["游玩"],
    response_model=ScoreTokenResp,
    name="创建房间项目成绩令牌",
    description="\n为房间游玩项目创建成绩提交令牌。",
)
async def create_playlist_score(
    session: Database,
    background_task: BackgroundTasks,
    request: Request,
    redis: Redis,
    fetcher: Fetcher,
    room_id: int,
    playlist_id: int,
    verification_service: ClientVerificationService,
    beatmap_id: Annotated[int, Form(description="谱面 ID")],
    beatmap_hash: Annotated[str, Form(description="谱面文件哈希")],
    ruleset_id: Annotated[int, Form(..., description="ruleset 数字 ID (0-3)")],
    current_user: ClientUser,
    version_hash: Annotated[str, Form(description="谱面版本哈希")] = "",
    ruleset_hash: Annotated[str, Form(description="ruleset 版本哈希")] = "",
):
    try:
        gamemode = GameMode.from_int(ruleset_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid ruleset ID")

    if current_user.id not in settings.client_check_exempt_user_ids:
        _hdr_ok, _ = client_attestation.has_valid_torii_client_headers(
            request.headers,
            require_v2=settings.require_client_attestation,
        )
        if not _hdr_ok:
            raise HTTPException(
                status_code=403,
                detail="Only the official Torii client is allowed to submit scores.",
            )

    if not (
        client_version := await verification_service.validate_client_version(
            version_hash,
        )
    ):
        if version_hash:
            await verification_service.record_unknown_hash(
                version_hash,
                user_agent=request.headers.get("user-agent") or "",
                user_id=current_user.id,
                source="create_playlist_score_blocked",
            )
        logger.info(
            f"Client version check failed for user {current_user.id} on room {room_id}, playlist {playlist_id} "
            f"(version hash: {version_hash})"
        )
        raise HTTPException(status_code=422, detail="invalid client hash")
    if not any((client_version.client_name, client_version.version, client_version.os)) and version_hash:
        await verification_service.record_unknown_hash(
            version_hash,
            user_agent=request.headers.get("user-agent") or "",
            user_id=current_user.id,
            source="create_playlist_score",
        )

    await _store_last_client_hash(redis, current_user.id, version_hash)

    if not (result := gamemode.check_ruleset_version(ruleset_hash)):
        logger.info(
            f"Ruleset version check failed for user {current_user.id} on room {room_id}, playlist {playlist_id},"
            f" (ruleset: {ruleset_id}, hash: {ruleset_hash})"
        )
        raise HTTPException(
            status_code=422,
            detail=result.error_msg or "Ruleset version check failed",
        )

    if await current_user.is_restricted(session):
        raise HTTPException(status_code=403, detail="You are restricted from submitting multiplayer scores")

    # 确保谱面存在于数据库中，防止外键约束失败
    try:
        await Beatmap.get_or_fetch(session, fetcher, bid=beatmap_id)
    except (ValueError, LookupError):
        raise HTTPException(status_code=404, detail="beatmap not found")

    user_id = current_user.id

    room = await session.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    db_room_time = room.ends_at.replace(tzinfo=UTC) if room.ends_at else None
    if db_room_time and db_room_time < utcnow().replace(tzinfo=UTC):
        raise HTTPException(status_code=400, detail="Room has ended")
    item = (await session.exec(select(Playlist).where(Playlist.id == playlist_id, Playlist.room_id == room_id))).first()
    if not item:
        raise HTTPException(status_code=404, detail="Playlist not found")

    # validate
    if not item.freestyle:
        if item.ruleset_id != ruleset_id:
            raise HTTPException(status_code=400, detail="Ruleset mismatch in playlist item")
        if item.beatmap_id != beatmap_id:
            raise HTTPException(status_code=400, detail="Beatmap ID mismatch in playlist item")
    agg = await session.exec(
        select(ItemAttemptsCount).where(
            ItemAttemptsCount.room_id == room_id,
            ItemAttemptsCount.user_id == user_id,
        )
    )
    agg = agg.first()
    if agg and room.max_attempts and agg.attempts >= room.max_attempts:
        raise HTTPException(
            status_code=422,
            detail="You have reached the maximum attempts for this room",
        )
    if item.expired:
        raise HTTPException(status_code=400, detail="Playlist item has expired")
    if item.played_at:
        raise HTTPException(status_code=400, detail="Playlist item has already been played")
    # 这里应该不用验证mod了吧。。。
    background_task.add_task(_preload_beatmap_for_pp_calculation, beatmap_id)
    client_version_label = _derive_client_version_label(client_version, request, version_hash)
    try:
        await LoginLogService.attach_client_identity_to_recent_login(
            db=session,
            user_id=user_id,
            request=request,
            client_hash=version_hash,
            client_label=client_version_label,
        )
    except Exception as e:
        logger.debug(f"Failed to backfill login client identity for user {user_id}: {e}")

    score_token = ScoreToken(
        user_id=user_id,
        beatmap_id=beatmap_id,
        ruleset_id=GameMode.from_int(ruleset_id),
        playlist_item_id=playlist_id,
        room_id=room_id,
        client_version=client_version_label,
    )
    session.add(score_token)
    await session.commit()
    await session.refresh(score_token)
    logger.debug(
        "User {user_id} created playlist score {score_token} for beatmap {beatmap_id} "
        "(mode: {mode}, room {room_id}, item {playlist_id}), using client {client_version}",
        user_id=user_id,
        score_token=score_token.id,
        beatmap_id=beatmap_id,
        mode=ruleset_id,
        room_id=room_id,
        playlist_id=playlist_id,
        client_version=client_version_label or "unknown",
    )
    return ScoreTokenResp.from_db(score_token)


@router.put(
    "/rooms/{room_id}/playlist/{playlist_id}/scores/{token}",
    tags=["游玩"],
    name="提交房间项目成绩",
    description="\n提交房间游玩项目成绩。",
    responses={200: api_doc("单曲成绩提交结果。", ScoreModel)},
)
async def submit_playlist_score(
    request: Request,
    background_task: BackgroundTasks,
    session: Database,
    room_id: int,
    playlist_id: int,
    token: int,
    info: SoloScoreSubmissionInfo,
    current_user: ClientUser,
    redis: Redis,
    fetcher: Fetcher,
):
    if await current_user.is_restricted(session):
        raise HTTPException(status_code=403, detail="You are restricted from submitting multiplayer scores")

    user_id = current_user.id

    item = (await session.exec(select(Playlist).where(Playlist.id == playlist_id, Playlist.room_id == room_id))).first()
    if not item:
        raise HTTPException(status_code=404, detail="Playlist item not found")
    room = await session.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")
    room_category = room.category
    score_resp = await submit_score(
        background_task,
        info,
        token,
        current_user,
        session,
        redis,
        fetcher,
        request=request,
        expected_beatmap_id=item.beatmap_id if not item.freestyle else None,
    )
    await process_playlist_best_score(
        room_id,
        playlist_id,
        user_id,
        score_resp["id"],
        score_resp["total_score"],
        session,
        redis,
    )
    await session.commit()
    if room_category == RoomCategory.DAILY_CHALLENGE and score_resp["passed"]:
        await process_daily_challenge_score(session, user_id, room_id)
    await ItemAttemptsCount.get_or_create(room_id, user_id, session)
    await session.commit()
    return score_resp


class IndexedScoreResp(MultiplayerScores):
    total: int
    user_score: MultiplayScoreDict | None = None  # pyright: ignore[reportInvalidTypeForm]


@router.get(
    "/rooms/{room_id}/playlist/{playlist_id}/scores",
    # response_model=IndexedScoreResp,
    name="获取房间项目排行榜",
    description="获取房间游玩项目排行榜。",
    tags=["成绩"],
    responses={
        200: {
            "description": (
                f"房间项目排行榜。\n\n包含：{', '.join([f'`{inc}`' for inc in Score.MULTIPLAYER_BASE_INCLUDES])}"
            ),
            "model": IndexedScoreResp,
        }
    },
)
async def index_playlist_scores(
    session: Database,
    room_id: int,
    playlist_id: int,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    limit: Annotated[int, Query(ge=1, le=50, description="返回条数 (1-50)")] = 50,
    cursor: Annotated[int, Query(alias="cursor[total_score]", description="分页游标（上一页最低分）")] = 2000000,
):
    # 立即获取用户ID，避免懒加载问题
    user_id = current_user.id

    room = await session.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    limit = clamp(limit, 1, 50)

    scores = (
        await session.exec(
            select(PlaylistBestScore)
            .where(
                PlaylistBestScore.playlist_id == playlist_id,
                PlaylistBestScore.room_id == room_id,
                PlaylistBestScore.total_score < cursor,
                ~User.is_restricted_query(col(PlaylistBestScore.user_id)),
            )
            .order_by(col(PlaylistBestScore.total_score).desc())
            .limit(limit + 1)
        )
    ).all()
    has_more = len(scores) > limit
    if has_more:
        scores = scores[:-1]

    user_score = None
    score_resp = [await ScoreModel.transform(score.score, includes=Score.MULTIPLAYER_BASE_INCLUDES) for score in scores]
    for score in score_resp:
        if (room.category == RoomCategory.DAILY_CHALLENGE and score["user_id"] == user_id and score["passed"]) or score[
            "user_id"
        ] == user_id:
            user_score = score
            user_score["position"] = await get_position(room_id, playlist_id, score["id"], session)
            break

    resp = IndexedScoreResp(
        scores=score_resp,
        user_score=user_score,
        total=len(scores),
        params={
            "limit": limit,
        },
    )
    if has_more:
        resp.cursor = {
            "total_score": scores[-1].total_score,
        }
    return resp


@router.get(
    "/rooms/{room_id}/playlist/{playlist_id}/scores/{score_id}",
    name="获取房间项目单个成绩",
    description="获取指定房间游玩项目中单个成绩详情。",
    tags=["成绩"],
    responses={
        200: api_doc(
            "房间项目单个成绩详情。",
            ScoreModel,
            [*Score.MULTIPLAYER_BASE_INCLUDES, "position", "scores_around"],
        )
    },
)
async def show_playlist_score(
    session: Database,
    room_id: int,
    playlist_id: int,
    score_id: int,
    current_user: ClientUser,
    redis: Redis,
):
    room = await session.get(Room, room_id)
    if not room:
        raise HTTPException(status_code=404, detail="Room not found")

    start_time = time.time()
    score_record = None
    is_playlist = room.category != RoomCategory.REALTIME
    completed = is_playlist

    while time.time() - start_time < READ_SCORE_TIMEOUT:
        if score_record is None:
            score_record = (
                await session.exec(
                    select(PlaylistBestScore).where(
                        PlaylistBestScore.score_id == score_id,
                        PlaylistBestScore.playlist_id == playlist_id,
                        PlaylistBestScore.room_id == room_id,
                        ~User.is_restricted_query(col(PlaylistBestScore.user_id)),
                    )
                )
            ).first()

        # solo usamos "completed" para decidir si agregar scores_around,
        # pero NO bloqueamos la respuesta esperando a que sea true.
        if not completed:
            if completed_players := await redis.get(f"multiplayer:{room_id}:gameplay:players"):
                completed = completed_players == "0"

        # ✅ clave: si el score ya existe, respondemos ya.
        if score_record:
            break

        await asyncio.sleep(0.05)

    if not score_record:
        raise HTTPException(status_code=404, detail="Score not found")

    includes = [
        *Score.MULTIPLAYER_BASE_INCLUDES,
        "position",
    ]
    if completed:
        includes.append("scores_around")

    resp = await ScoreModel.transform(
        score_record.score,
        includes=includes,
        playlist_id=playlist_id,
        room_id=room_id,
        is_playlist=is_playlist,
    )
    return resp


@router.get(
    "/rooms/{room_id}/playlist/{playlist_id}/scores/users/{user_id}",
    responses={
        200: api_doc(
            "房间项目单个成绩详情。",
            ScoreModel,
            [*Score.MULTIPLAYER_BASE_INCLUDES, "position", "scores_around"],
        )
    },
    name="获取房间项目用户成绩",
    description="获取指定用户在房间游玩项目中的成绩。",
    tags=["成绩"],
)
async def get_user_playlist_score(
    session: Database,
    room_id: int,
    playlist_id: int,
    user_id: int,
    current_user: ClientUser,
):
    score_record = None
    start_time = time.time()
    while time.time() - start_time < READ_SCORE_TIMEOUT:
        score_record = (
            await session.exec(
                select(PlaylistBestScore).where(
                    PlaylistBestScore.user_id == user_id,
                    PlaylistBestScore.playlist_id == playlist_id,
                    PlaylistBestScore.room_id == room_id,
                    ~User.is_restricted_query(col(PlaylistBestScore.user_id)),
                )
            )
        ).first()
        if score_record:
            break
        await asyncio.sleep(0.05)
    if not score_record:
        raise HTTPException(status_code=404, detail="Score not found")

    # scores_around necesita saber la sala y si es playlist; sin estos kwargs el
    # resolver revienta con TypeError y el 500 hace que el cliente no pueda
    # mostrar el resultado: el score SI estaba guardado, pero el jugador veia
    # "not submitted". El otro endpoint (show_playlist_score) ya los pasaba;
    # este quedo con la llamada vieja cuando se le agregaron los parametros.
    room = await session.get(Room, room_id)
    is_playlist = room is not None and room.category != RoomCategory.REALTIME

    resp = await ScoreModel.transform(
        score_record.score,
        includes=[
            *Score.MULTIPLAYER_BASE_INCLUDES,
            "position",
            "scores_around",
        ],
        playlist_id=playlist_id,
        room_id=room_id,
        is_playlist=is_playlist,
    )
    return resp


@router.put(
    "/score-pins/{score_id}",
    status_code=204,
    name="置顶成绩",
    description="\n将指定成绩置顶到用户主页 (按顺序)。",
    tags=["成绩"],
)
async def pin_score(
    db: Database,
    current_user: ClientUser,
    user_cache_service: UserCacheService,
    score_id: Annotated[int, Path(description="成绩 ID")],
):
    # 立即获取用户ID，避免懒加载问题
    user_id = current_user.id

    score_record = (
        await db.exec(
            select(Score).where(
                Score.id == score_id,
                Score.user_id == user_id,
                col(Score.passed).is_(True),
            )
        )
    ).first()
    if not score_record:
        raise HTTPException(status_code=404, detail="Score not found")

    if score_record.pinned_order > 0:
        return

    next_order = (
        (
            await db.exec(
                select(func.max(Score.pinned_order)).where(
                    Score.user_id == current_user.id,
                    Score.gamemode == score_record.gamemode,
                )
            )
        ).first()
        or 0
    ) + 1
    score_record.pinned_order = next_order
    await user_cache_service.invalidate_user_scores_cache(user_id, score_record.gamemode)
    await db.commit()


@router.delete(
    "/score-pins/{score_id}",
    status_code=204,
    name="取消置顶成绩",
    description="\n取消置顶指定成绩。",
    tags=["成绩"],
)
async def unpin_score(
    db: Database,
    user_cache_service: UserCacheService,
    score_id: Annotated[int, Path(description="成绩 ID")],
    current_user: ClientUser,
):
    # 立即获取用户ID，避免懒加载问题
    user_id = current_user.id

    score_record = (await db.exec(select(Score).where(Score.id == score_id, Score.user_id == user_id))).first()
    if not score_record:
        raise HTTPException(status_code=404, detail="Score not found")

    if score_record.pinned_order == 0:
        return
    changed_score = (
        await db.exec(
            select(Score).where(
                Score.user_id == user_id,
                Score.pinned_order > score_record.pinned_order,
                Score.gamemode == score_record.gamemode,
            )
        )
    ).all()
    for s in changed_score:
        s.pinned_order -= 1
    score_record.pinned_order = 0
    await user_cache_service.invalidate_user_scores_cache(user_id, score_record.gamemode)
    await db.commit()


@router.post(
    "/score-pins/{score_id}/reorder",
    status_code=204,
    name="调整置顶成绩顺序",
    description=("\n调整已置顶成绩的展示顺序。仅提供 after_score_id 或 before_score_id 之一。"),
    tags=["成绩"],
)
async def reorder_score_pin(
    db: Database,
    user_cache_service: UserCacheService,
    current_user: ClientUser,
    score_id: Annotated[int, Path(description="成绩 ID")],
    after_score_id: Annotated[int | None, Body(description="放在该成绩之后")] = None,
    before_score_id: Annotated[int | None, Body(description="放在该成绩之前")] = None,
):
    # 立即获取用户ID，避免懒加载问题
    user_id = current_user.id

    score_record = (await db.exec(select(Score).where(Score.id == score_id, Score.user_id == user_id))).first()
    if not score_record:
        raise HTTPException(status_code=404, detail="Score not found")

    if score_record.pinned_order == 0:
        raise HTTPException(status_code=400, detail="Score is not pinned")

    if (after_score_id is None) == (before_score_id is None):
        raise HTTPException(
            status_code=400,
            detail="Either after_score_id or before_score_id must be provided (but not both)",
        )

    all_pinned_scores = (
        await db.exec(
            select(Score)
            .where(
                Score.user_id == current_user.id,
                Score.pinned_order > 0,
                Score.gamemode == score_record.gamemode,
            )
            .order_by(col(Score.pinned_order))
        )
    ).all()

    target_order = None
    reference_score_id = after_score_id or before_score_id

    reference_score = next((s for s in all_pinned_scores if s.id == reference_score_id), None)
    if not reference_score:
        detail = "After score not found" if after_score_id else "Before score not found"
        raise HTTPException(status_code=404, detail=detail)

    target_order = reference_score.pinned_order + 1 if after_score_id else reference_score.pinned_order

    current_order = score_record.pinned_order

    if current_order == target_order:
        return

    updates = []

    if current_order < target_order:
        for s in all_pinned_scores:
            if current_order < s.pinned_order <= target_order and s.id != score_id:
                updates.append((s.id, s.pinned_order - 1))
        if after_score_id:
            final_target = target_order - 1 if target_order > current_order else target_order
        else:
            final_target = target_order
    else:
        for s in all_pinned_scores:
            if target_order <= s.pinned_order < current_order and s.id != score_id:
                updates.append((s.id, s.pinned_order + 1))
        final_target = target_order

    for score_id, new_order in updates:
        await db.exec(select(Score).where(Score.id == score_id))
        score_to_update = (await db.exec(select(Score).where(Score.id == score_id))).first()
        if score_to_update:
            score_to_update.pinned_order = new_order

    score_record.pinned_order = final_target
    await user_cache_service.invalidate_user_scores_cache(user_id, score_record.gamemode)
    await db.commit()


@router.get(
    "/scores/{score_id}/download",
    name="下载成绩回放",
    description="下载指定成绩的回放文件。",
    tags=["成绩"],
    dependencies=[Depends(RateLimiter(times=10, minutes=1))],
)
async def download_score_replay(
    score_id: int,
    db: Database,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    storage_service: StorageService,
):
    # 立即获取用户ID，避免懒加载问题
    user_id = current_user.id

    score = (await db.exec(select(Score).where(Score.id == score_id))).first()
    if not score:
        raise HTTPException(status_code=404, detail="Score not found")

    filepath = score.replay_filename

    if not await storage_service.is_exists(filepath):
        raise HTTPException(status_code=404, detail="Replay file not found")

    is_friend = (
        score.user_id == user_id
        or (
            await db.exec(
                select(exists()).where(
                    Relationship.user_id == user_id,
                    Relationship.target_id == score.user_id,
                    Relationship.type == RelationshipType.FOLLOW,
                )
            )
        ).first()
    )
    if not is_friend:
        replay_watched_count = (
            await db.exec(
                select(ReplayWatchedCount).where(
                    ReplayWatchedCount.user_id == score.user_id,
                    ReplayWatchedCount.year == date.today().year,
                    ReplayWatchedCount.month == date.today().month,
                )
            )
        ).first()
        if replay_watched_count is None:
            replay_watched_count = ReplayWatchedCount(
                user_id=score.user_id, year=date.today().year, month=date.today().month
            )
            db.add(replay_watched_count)
        replay_watched_count.count += 1
        await db.commit()
    return RedirectResponse(
        await storage_service.get_file_url(filepath), 301, headers={"Content-Type": "application/x-osu-replay"}
    )
