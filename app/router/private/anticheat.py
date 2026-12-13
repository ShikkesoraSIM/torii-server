"""Admin endpoints for the anti-cheat audit trail.

These are read-mostly endpoints that let an admin:

- Page through the anti-cheat-generated SuspiciousAlert rows with
  filtering by severity, user, beatmap, score, or kind.
- Inspect the rolling HWID correlation for a specific user (which
  machines they've been seen on and which other accounts share each).
- Reset (resolve) the anti-cheat alerts for a user when manual review
  determines they're legit — e.g. an LAN-party or family-shared PC
  case the HWID detector flagged.

All write-side endpoints require admin auth (same check as the
matchmaking / user-mod admin surfaces). Read endpoints follow the
same convention for consistency, even though the data is not
sensitive in a "user privacy" sense.
"""

from __future__ import annotations

from typing import Annotated, Any

from app.database.beatmap import Beatmap
from app.database.score import Score
from app.database.score_anticheat_analysis import ScoreAnticheatAnalysis
from app.database.suspicious_alert import SuspiciousAlert
from app.database.user import User
from app.dependencies.database import Database, Redis, get_redis
from app.dependencies.user import UserAndToken, get_client_user_and_token
from app.log import log
from app.service import hwid_tracker
from app.utils import utcnow

from fastapi import HTTPException, Query, Security
from sqlalchemy.orm import joinedload
from sqlmodel import col, func, select

from .admin import require_admin
from .router import router

logger = log("AnticheatAdmin")


def _serialize_alert(alert: SuspiciousAlert) -> dict[str, Any]:
    return {
        "id": alert.id,
        "kind": alert.kind,
        "severity": alert.severity,
        "user_id": alert.user_id,
        "score_id": alert.score_id,
        "beatmap_id": alert.beatmap_id,
        "title": alert.title,
        "body": alert.body,
        "payload": alert.payload,
        "created_at": alert.created_at.isoformat() if alert.created_at else None,
        "dispatched_at": alert.dispatched_at.isoformat() if alert.dispatched_at else None,
        "resolved_at": alert.resolved_at.isoformat() if alert.resolved_at else None,
    }


@router.get("/admin/anticheat/alerts", tags=["Admin Anti-cheat"])
async def admin_search_anticheat_alerts(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    kind: Annotated[
        str | None,
        Query(description="Filter on alert kind. Defaults to anticheat_score; pass blank for all kinds."),
    ] = "anticheat_score",
    severity: str | None = None,
    user_id: int | None = None,
    score_id: int | None = None,
    beatmap_id: int | None = None,
    unresolved_only: bool = True,
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Page through anti-cheat alert rows with filters.

    Default behaviour returns the most recent UNRESOLVED anticheat_score
    rows so the admin lands on actionable alerts. Pass `unresolved_only=
    false` to include resolved ones (useful for audit lookups).
    """
    await require_admin(session, user_and_token)

    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    stmt = select(SuspiciousAlert)
    if kind:
        stmt = stmt.where(SuspiciousAlert.kind == kind)
    if severity:
        stmt = stmt.where(SuspiciousAlert.severity == severity)
    if user_id is not None:
        stmt = stmt.where(SuspiciousAlert.user_id == int(user_id))
    if score_id is not None:
        stmt = stmt.where(SuspiciousAlert.score_id == int(score_id))
    if beatmap_id is not None:
        stmt = stmt.where(SuspiciousAlert.beatmap_id == int(beatmap_id))
    if unresolved_only:
        stmt = stmt.where(SuspiciousAlert.resolved_at.is_(None))

    total_stmt = select(func.count()).select_from(stmt.subquery())
    total = int((await session.exec(total_stmt)).first() or 0)

    rows = (
        await session.exec(
            stmt.order_by(col(SuspiciousAlert.created_at).desc())
            .limit(limit)
            .offset(offset)
        )
    ).all()

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "alerts": [_serialize_alert(a) for a in rows],
    }


@router.get("/admin/anticheat/users/{user_id}/summary", tags=["Admin Anti-cheat"])
async def admin_anticheat_user_summary(
    user_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Per-user anti-cheat snapshot: alert counts + HWID correlations."""
    await require_admin(session, user_and_token)

    user = await session.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="user not found")

    total_alerts = int(
        (
            await session.exec(
                select(func.count())
                .select_from(SuspiciousAlert)
                .where(SuspiciousAlert.user_id == user_id)
            )
        ).first()
        or 0
    )
    unresolved_alerts = int(
        (
            await session.exec(
                select(func.count())
                .select_from(SuspiciousAlert)
                .where(SuspiciousAlert.user_id == user_id)
                .where(SuspiciousAlert.resolved_at.is_(None))
            )
        ).first()
        or 0
    )

    hwids = await hwid_tracker.hwids_for(redis, user_id)
    hwid_breakdown = []
    correlated: set[int] = set()
    for h in hwids:
        peers = await hwid_tracker.users_for(redis, h)
        peer_others = [u for u in peers if u != user_id]
        correlated.update(peer_others)
        hwid_breakdown.append(
            {
                "hwid": h,
                "peer_count": len(peer_others),
                "peer_user_ids": peer_others[:50],
            }
        )

    return {
        "user_id": user_id,
        "username": user.username,
        "alert_counts": {
            "total": total_alerts,
            "unresolved": unresolved_alerts,
        },
        "hwid": {
            "known_hwids": hwids,
            "breakdown": hwid_breakdown,
            "correlated_account_count": len(correlated),
            "correlated_user_ids": sorted(correlated)[:200],
        },
    }


@router.post("/admin/anticheat/users/{user_id}/reset-alerts", tags=["Admin Anti-cheat"])
async def admin_reset_anticheat_alerts(
    user_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    kind: Annotated[
        str | None,
        Query(description="Only resolve alerts of this kind. Default: anticheat_score."),
    ] = "anticheat_score",
) -> dict[str, Any]:
    """Mark all matching alerts for a user as resolved (manual review
    cleared). Does NOT delete rows — the audit trail stays intact, the
    alerts just stop counting as 'open'."""
    admin_user = await require_admin(session, user_and_token)

    stmt = select(SuspiciousAlert).where(SuspiciousAlert.user_id == user_id)
    if kind:
        stmt = stmt.where(SuspiciousAlert.kind == kind)
    stmt = stmt.where(SuspiciousAlert.resolved_at.is_(None))
    rows = (await session.exec(stmt)).all()

    now = utcnow()
    for alert in rows:
        alert.resolved_at = now
        session.add(alert)
    await session.commit()

    logger.info(
        f"admin {admin_user.username}#{admin_user.id} reset {len(rows)} "
        f"anti-cheat alert(s) for user {user_id} (kind={kind or 'any'})"
    )
    return {
        "user_id": user_id,
        "kind": kind,
        "resolved_count": len(rows),
        "resolved_at": now.isoformat(),
    }


@router.delete("/admin/anticheat/users/{user_id}/hwid", tags=["Admin Anti-cheat"])
async def admin_clear_user_hwid(
    user_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Forget a user's recorded HWIDs from Redis. Used when a user
    legitimately changes machines or when an admin verifies a flagged
    HWID overlap was a false positive (shared PC, LAN cafe). The
    middleware will start collecting new HWIDs on the next request."""
    admin_user = await require_admin(session, user_and_token)

    hwids = await hwid_tracker.hwids_for(redis, user_id)
    for h in hwids:
        await redis.srem(f"hwid:hash:{h}", user_id)
    await redis.delete(f"hwid:user:{user_id}")

    logger.info(
        f"admin {admin_user.username}#{admin_user.id} cleared "
        f"{len(hwids)} HWID(s) for user {user_id}"
    )
    return {
        "user_id": user_id,
        "cleared_hwids": hwids,
        "count": len(hwids),
    }


@router.get("/admin/anticheat/hwid/{hwid}", tags=["Admin Anti-cheat"])
async def admin_get_hwid_info(
    hwid: str,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Inspect a HWID: whitelisted status, registered accounts in MySQL, and active sessions in Redis."""
    await require_admin(session, user_and_token)

    if not hwid_tracker.is_valid(hwid):
        raise HTTPException(status_code=400, detail="Invalid HWID format (expected 16-64 hex chars)")

    is_whitelisted = await hwid_tracker.is_whitelisted(redis, hwid)

    # Cuentas registradas históricamente con este HWID en MySQL
    users_stmt = select(User).where(User.registration_hwid == hwid)
    registered_users = (await session.exec(users_stmt)).all()

    # Usuarios activos observados recientemente en Redis
    active_user_ids = await hwid_tracker.users_for(redis, hwid)

    return {
        "hwid": hwid,
        "is_whitelisted": is_whitelisted,
        "historic_registration_count": len(registered_users),
        "registration_limit": "unlimited (whitelisted)" if is_whitelisted else 2,
        "registered_users": [
            {
                "id": u.id,
                "username": u.username,
                "country_code": u.country_code,
                "join_date": u.join_date.isoformat() if u.join_date else None,
            }
            for u in registered_users
        ],
        "active_session_user_ids": active_user_ids,
    }


@router.post("/admin/anticheat/hwid/{hwid}/whitelist", tags=["Admin Anti-cheat"])
async def admin_whitelist_hwid(
    hwid: str,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Whitelist a HWID to allow more than 2 accounts to register from this machine."""
    admin_user = await require_admin(session, user_and_token)

    if not hwid_tracker.is_valid(hwid):
        raise HTTPException(status_code=400, detail="Invalid HWID format (expected 16-64 hex chars)")

    await hwid_tracker.add_whitelist(redis, hwid)
    logger.info(f"admin {admin_user.username}#{admin_user.id} whitelisted HWID {hwid}")

    return {
        "hwid": hwid,
        "whitelisted": True,
        "message": f"HWID {hwid} has been whitelisted. New registrations from this machine are now permitted.",
    }


@router.delete("/admin/anticheat/hwid/{hwid}/whitelist", tags=["Admin Anti-cheat"])
async def admin_unwhitelist_hwid(
    hwid: str,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Remove a HWID from the whitelist, enforcing the standard 2-account limit again."""
    admin_user = await require_admin(session, user_and_token)

    if not hwid_tracker.is_valid(hwid):
        raise HTTPException(status_code=400, detail="Invalid HWID format (expected 16-64 hex chars)")

    await hwid_tracker.remove_whitelist(redis, hwid)
    logger.info(f"admin {admin_user.username}#{admin_user.id} removed HWID {hwid} from whitelist")

    return {
        "hwid": hwid,
        "whitelisted": False,
        "message": f"HWID {hwid} whitelist removed.",
    }



# ─── Replay browser ────────────────────────────────────────────────────────


def _serialize_replay_row(score: Score, beatmap: Beatmap | None, user: User | None,
                          analysis: ScoreAnticheatAnalysis | None) -> dict[str, Any]:
    # Beatmap rows don't carry artist/title (those live on Beatmapset).
    # Use the difficulty name + id rather than join through to keep
    # the list query cheap.
    return {
        "score_id": score.id,
        "user_id": score.user_id,
        "username": user.username if user else None,
        "beatmap_id": score.beatmap_id,
        "beatmap_title": (
            f"{beatmap.version} (#{beatmap.id})"
            if beatmap else None
        ),
        "gamemode": int(getattr(score, "gamemode", 0) or 0),
        "mods": getattr(score, "mods", None) or [],
        "pp": float(getattr(score, "pp", 0.0) or 0.0),
        "accuracy": float(getattr(score, "accuracy", 0.0) or 0.0),
        "max_combo": int(getattr(score, "max_combo", 0) or 0),
        "rank": getattr(score, "rank", None),
        "passed": bool(getattr(score, "passed", False)),
        "has_replay": bool(getattr(score, "has_replay", False)),
        "ended_at": (
            score.ended_at.isoformat()
            if getattr(score, "ended_at", None) else None
        ),
        "analysis": (
            {
                "verdict": analysis.verdict,
                "confidence": analysis.confidence,
                "trust_factor_applied": analysis.trust_factor_applied,
                "detectors_fired": analysis.detectors_fired,
                "replay_was_available": analysis.replay_was_available,
                "analyzer_version": analysis.analyzer_version,
                "error": analysis.error,
                "analyzed_at": analysis.analyzed_at.isoformat() if analysis.analyzed_at else None,
            }
            if analysis else None
        ),
    }


@router.get("/admin/anticheat/replays", tags=["Admin Anti-cheat"])
async def admin_list_replays(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    user_id: int | None = None,
    beatmap_id: int | None = None,
    gamemode: int | None = None,
    verdict: Annotated[
        str | None,
        Query(description="Filter by cached verdict (ok / low_concern / suspicious / critical / errored). 'unanalyzed' = no row."),
    ] = None,
    has_replay: bool | None = None,
    min_pp: float | None = None,
    passed_only: bool = True,
    sort: Annotated[
        str,
        Query(description="latest | top_pp | low_trust"),
    ] = "latest",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    """Page through scores with their cached anti-cheat analysis joined.

    Filters compose: pick a verdict, a user, a beatmap, a min pp, etc.
    Sort modes give the common admin views without per-filter UI work
    on the client.
    """
    await require_admin(session, user_and_token)

    limit = max(1, min(int(limit), 200))
    offset = max(0, int(offset))

    stmt = (
        select(Score, ScoreAnticheatAnalysis)
        .outerjoin(
            ScoreAnticheatAnalysis,
            ScoreAnticheatAnalysis.score_id == Score.id,
        )
        .options(joinedload(Score.beatmap), joinedload(Score.user))
    )
    if user_id is not None:
        stmt = stmt.where(Score.user_id == int(user_id))
    if beatmap_id is not None:
        stmt = stmt.where(Score.beatmap_id == int(beatmap_id))
    if gamemode is not None:
        stmt = stmt.where(Score.gamemode == int(gamemode))
    if has_replay is not None:
        stmt = stmt.where(Score.has_replay == bool(has_replay))
    if min_pp is not None:
        stmt = stmt.where(Score.pp >= float(min_pp))
    if passed_only:
        stmt = stmt.where(Score.passed == True)  # noqa: E712
    if verdict:
        v = verdict.lower()
        if v == "unanalyzed":
            stmt = stmt.where(ScoreAnticheatAnalysis.score_id.is_(None))
        else:
            stmt = stmt.where(ScoreAnticheatAnalysis.verdict == v)

    # Count BEFORE sorting / limit, so the pager has the right total.
    count_stmt = select(func.count()).select_from(stmt.subquery())
    total = int((await session.exec(count_stmt)).first() or 0)

    if sort == "top_pp":
        stmt = stmt.order_by(col(Score.pp).desc())
    elif sort == "low_trust":
        stmt = stmt.order_by(col(ScoreAnticheatAnalysis.trust_factor_applied).asc().nulls_last())
    else:
        stmt = stmt.order_by(col(Score.ended_at).desc())

    rows = (await session.exec(stmt.limit(limit).offset(offset))).all()
    out = []
    for score, analysis in rows:
        out.append(_serialize_replay_row(score, score.beatmap, score.user, analysis))

    return {
        "total": total,
        "limit": limit,
        "offset": offset,
        "items": out,
    }


@router.get("/admin/anticheat/scores/{score_id}/detail", tags=["Admin Anti-cheat"])
async def admin_replay_detail(
    score_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Everything we have about one score: score row, cached verdict
    with full reasons + metrics, beatmap, user, HWID context, and the
    list of OTHER scores this same user has on the same beatmap."""
    await require_admin(session, user_and_token)

    score = (
        await session.exec(
            select(Score)
            .where(Score.id == score_id)
            .options(joinedload(Score.beatmap), joinedload(Score.user))
        )
    ).first()
    if score is None:
        raise HTTPException(status_code=404, detail="score not found")

    analysis = (
        await session.exec(
            select(ScoreAnticheatAnalysis).where(
                ScoreAnticheatAnalysis.score_id == score_id
            )
        )
    ).first()

    # Other scores by the same user on the same beatmap — useful for
    # "is this an outlier on this map or a steady improvement?"
    sibling_rows = (
        await session.exec(
            select(Score)
            .where(Score.user_id == score.user_id)
            .where(Score.beatmap_id == score.beatmap_id)
            .where(Score.id != score_id)
            .order_by(col(Score.ended_at).desc())
            .limit(20)
        )
    ).all()
    siblings = [
        {
            "score_id": s.id,
            "pp": float(getattr(s, "pp", 0.0) or 0.0),
            "accuracy": float(getattr(s, "accuracy", 0.0) or 0.0),
            "max_combo": int(getattr(s, "max_combo", 0) or 0),
            "rank": getattr(s, "rank", None),
            "passed": bool(getattr(s, "passed", False)),
            "ended_at": s.ended_at.isoformat() if getattr(s, "ended_at", None) else None,
        }
        for s in sibling_rows
    ]

    # HWIDs the user has shown up on
    user_hwids = await hwid_tracker.hwids_for(redis, score.user_id)

    # Alerts that reference this score (any kind)
    alert_rows = (
        await session.exec(
            select(SuspiciousAlert)
            .where(SuspiciousAlert.score_id == score_id)
            .order_by(col(SuspiciousAlert.created_at).desc())
        )
    ).all()

    return {
        "score": _serialize_replay_row(score, score.beatmap, score.user, analysis),
        "analysis_full": (
            {
                "verdict": analysis.verdict,
                "confidence": analysis.confidence,
                "trust_factor_applied": analysis.trust_factor_applied,
                "detectors_fired": analysis.detectors_fired,
                "reasons": analysis.reasons,
                "metrics": analysis.metrics,
                "replay_was_available": analysis.replay_was_available,
                "analyzer_version": analysis.analyzer_version,
                "error": analysis.error,
                "analyzed_at": analysis.analyzed_at.isoformat() if analysis.analyzed_at else None,
            }
            if analysis else None
        ),
        "siblings_same_map": siblings,
        "hwid": {
            "known_hwids": user_hwids,
        },
        "alerts": [_serialize_alert(a) for a in alert_rows],
    }


@router.post("/admin/anticheat/scores/{score_id}/reanalyze", tags=["Admin Anti-cheat"])
async def admin_reanalyze_score(
    score_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    """Force the external detection service to re-evaluate a score.

    Runs synchronously so the admin sees the verdict right away. The
    upsert path inside `_submit_to_anticheat_background` overwrites
    the cached analysis row with the new result.
    """
    admin_user = await require_admin(session, user_and_token)

    score = await session.get(Score, score_id)
    if score is None:
        raise HTTPException(status_code=404, detail="score not found")

    from app.database.score import _submit_to_anticheat_background
    from app.dependencies.database import engine

    try:
        await _submit_to_anticheat_background(engine, score_id)
    except Exception as e:
        logger.warning(f"manual reanalyze failed for score {score_id}: {e}")
        raise HTTPException(status_code=500, detail=f"reanalyze failed: {e}")

    # Re-read the row so we can return the fresh verdict.
    analysis = (
        await session.exec(
            select(ScoreAnticheatAnalysis).where(
                ScoreAnticheatAnalysis.score_id == score_id
            )
        )
    ).first()

    logger.info(
        f"admin {admin_user.username}#{admin_user.id} re-analysed score {score_id}: "
        f"{analysis.verdict if analysis else 'no result'}"
    )

    return {
        "score_id": score_id,
        "analyzed_at": analysis.analyzed_at.isoformat() if analysis and analysis.analyzed_at else None,
        "verdict": analysis.verdict if analysis else None,
        "confidence": analysis.confidence if analysis else None,
        "detectors_fired": analysis.detectors_fired if analysis else [],
        "reasons": analysis.reasons if analysis else [],
        "metrics": analysis.metrics if analysis else {},
        "trust_factor_applied": analysis.trust_factor_applied if analysis else None,
        "replay_was_available": analysis.replay_was_available if analysis else None,
        "error": analysis.error if analysis else None,
    }


# ─── Bulk re-analyze job ───────────────────────────────────────────────────
#
# State lives in Redis under `ac:reanalyze_job:<id>` as a JSON dict. Jobs
# self-expire after 24h. The worker is an asyncio.create_task that walks
# the score table in batches and fires _submit_to_anticheat_background
# for each — same code path the live score-submit hook uses.

import asyncio as _asyncio
import json as _json
import uuid as _uuid


_BULK_JOB_TTL_SECONDS = 24 * 3600


def _bulk_job_key(job_id: str) -> str:
    return f"ac:reanalyze_job:{job_id}"


async def _bulk_job_write(redis, job_id: str, state: dict[str, Any]) -> None:
    await redis.setex(_bulk_job_key(job_id), _BULK_JOB_TTL_SECONDS, _json.dumps(state))


async def _bulk_reanalyze_worker(
    engine,
    redis,
    job_id: str,
    *,
    user_id: int | None,
    beatmap_id: int | None,
    gamemode: int | None,
    only_unanalyzed: bool,
    only_with_replay: bool,
    min_pp: float | None,
    max_count: int,
):
    """Background worker. Walks matching scores in batches and reanalyses
    each. Writes progress to Redis every batch."""
    from sqlmodel.ext.asyncio.session import AsyncSession
    from app.database.score import _submit_to_anticheat_background
    from app.database.score_anticheat_analysis import ScoreAnticheatAnalysis as _SAA

    state = {
        "id": job_id,
        "status": "running",
        "total": 0,
        "processed": 0,
        "errors": 0,
        "started_at": utcnow().isoformat(),
        "finished_at": None,
        "filters": {
            "user_id": user_id,
            "beatmap_id": beatmap_id,
            "gamemode": gamemode,
            "only_unanalyzed": only_unanalyzed,
            "only_with_replay": only_with_replay,
            "min_pp": min_pp,
            "max_count": max_count,
        },
    }
    try:
        async with AsyncSession(engine, expire_on_commit=False) as s:
            stmt = (
                select(Score.id)
                .outerjoin(_SAA, _SAA.score_id == Score.id)
                .where(Score.passed == True)  # noqa: E712
            )
            if user_id is not None:
                stmt = stmt.where(Score.user_id == int(user_id))
            if beatmap_id is not None:
                stmt = stmt.where(Score.beatmap_id == int(beatmap_id))
            if gamemode is not None:
                stmt = stmt.where(Score.gamemode == int(gamemode))
            if only_with_replay:
                stmt = stmt.where(Score.has_replay == True)  # noqa: E712
            if only_unanalyzed:
                stmt = stmt.where(_SAA.score_id.is_(None))
            if min_pp is not None:
                stmt = stmt.where(Score.pp >= float(min_pp))
            stmt = stmt.order_by(col(Score.ended_at).desc()).limit(max_count)
            score_ids = list((await s.exec(stmt)).all())

        state["total"] = len(score_ids)
        await _bulk_job_write(redis, job_id, state)

        # Process in small batches so progress updates are responsive.
        BATCH = 5
        for i in range(0, len(score_ids), BATCH):
            chunk = score_ids[i : i + BATCH]
            results = await _asyncio.gather(
                *[_submit_to_anticheat_background(engine, sid) for sid in chunk],
                return_exceptions=True,
            )
            for r in results:
                state["processed"] += 1
                if isinstance(r, Exception):
                    state["errors"] += 1
            await _bulk_job_write(redis, job_id, state)

        state["status"] = "completed"
    except Exception as e:
        state["status"] = "failed"
        state["error"] = str(e)
    finally:
        state["finished_at"] = utcnow().isoformat()
        await _bulk_job_write(redis, job_id, state)


@router.post("/admin/anticheat/reanalyze-bulk", tags=["Admin Anti-cheat"])
async def admin_reanalyze_bulk(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
    user_id: int | None = None,
    beatmap_id: int | None = None,
    gamemode: int | None = None,
    only_unanalyzed: bool = True,
    only_with_replay: bool = True,
    min_pp: float | None = None,
    max_count: int = 1000,
) -> dict[str, Any]:
    """Kick off a background job that re-analyses matching scores.

    Defaults to "unanalyzed scores with a replay, capped at 1000" — a
    safe one-button "fill in the cache for everything new" action.
    Returns a job_id you can poll via GET /admin/anticheat/reanalyze-jobs/{job_id}.
    """
    admin_user = await require_admin(session, user_and_token)

    max_count = max(1, min(int(max_count), 50000))

    job_id = _uuid.uuid4().hex
    initial = {
        "id": job_id,
        "status": "queued",
        "total": 0,
        "processed": 0,
        "errors": 0,
        "started_at": utcnow().isoformat(),
        "finished_at": None,
        "filters": {
            "user_id": user_id,
            "beatmap_id": beatmap_id,
            "gamemode": gamemode,
            "only_unanalyzed": only_unanalyzed,
            "only_with_replay": only_with_replay,
            "min_pp": min_pp,
            "max_count": max_count,
        },
    }
    await _bulk_job_write(redis, job_id, initial)

    from app.dependencies.database import engine

    _asyncio.create_task(
        _bulk_reanalyze_worker(
            engine,
            redis,
            job_id,
            user_id=user_id,
            beatmap_id=beatmap_id,
            gamemode=gamemode,
            only_unanalyzed=only_unanalyzed,
            only_with_replay=only_with_replay,
            min_pp=min_pp,
            max_count=max_count,
        )
    )

    logger.info(
        f"admin {admin_user.username}#{admin_user.id} queued bulk reanalyze "
        f"job {job_id} (filters: {initial['filters']})"
    )
    return initial


@router.get("/admin/anticheat/reanalyze-jobs/{job_id}", tags=["Admin Anti-cheat"])
async def admin_get_reanalyze_job(
    job_id: str,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    """Poll the state of a bulk re-analyze job."""
    await require_admin(session, user_and_token)
    raw = await redis.get(_bulk_job_key(job_id))
    if not raw:
        raise HTTPException(status_code=404, detail="job not found or expired")
    try:
        return _json.loads(raw)
    except Exception:
        raise HTTPException(status_code=500, detail="job state corrupt")


# ---------------------------------------------------------------------------
# Admin Anti-cheat v2: Triage, Client Integrity, OTD/Peripherals,
# Multi-Account Hardware Graph, OTD Plugin Catalog & Per-User Dossier
# ---------------------------------------------------------------------------

import base64 as _b64
import struct as _struct
import zlib as _zlib

from app.database.anticheat_telemetry import (
    OtdPluginCatalog,
    OtdPluginSample,
    ScoreRawHidTelemetry,
    UserAnticheatProfile,
)
from app.service import anticheat_telemetry_service as _ac_telemetry
from pydantic import BaseModel as _PydanticBaseModel


class _ReviewUpdateBody(_PydanticBaseModel):
    review_status: str  # open | reviewed | watching
    review_note: str | None = None


class _WatchRawHidBody(_PydanticBaseModel):
    watch_raw_hid: bool


class _OtdCatalogUpdateBody(_PydanticBaseModel):
    plugin_key: str
    display_name: str | None = None
    sha256_prefix: str | None = None
    status: str  # approved | unknown | suspicious | banned
    notes: str | None = None


class _AdminOtdDissectBody(_PydanticBaseModel):
    file_name: str = "plugin.dll"
    dll_b64: str


async def _load_user_map(session: Database, user_ids: list[int]) -> dict[int, dict[str, Any]]:
    if not user_ids:
        return {}
    uniq = sorted({int(uid) for uid in user_ids if uid})
    rows = (await session.exec(select(User).where(col(User.id).in_(uniq)))).all()
    out: dict[int, dict[str, Any]] = {}
    for u in rows:
        is_restr = False
        try:
            is_restr = await u.is_restricted(session)
        except Exception:
            pass
        out[int(u.id)] = {
            "id": int(u.id),
            "username": u.username,
            "country_code": getattr(u, "country_code", None),
            "is_restricted": is_restr,
        }
    return out


def _serialize_profile(
    prof: UserAnticheatProfile,
    user_info: dict[str, Any] | None,
    catalog_map: dict[str, dict[str, Any]],
    sample_map: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    s_map = sample_map or {}
    enriched_plugins = []
    plugin_by_name_lower: dict[str, list[dict[str, Any]]] = {}
    for p in prof.otd_plugins or []:
        key = str(p.get("key") or "")
        name = str(p.get("name") or "")
        raw_hash = p.get("hash") or (key[4:] if key.startswith("sha:") else None)
        sha16 = str(raw_hash).strip().lower()[:16] if raw_hash else ""
        off = _ac_telemetry.get_official_otd_info(raw_hash)
        samp = s_map.get(sha16) if sha16 else None

        # Strict hash lookup: never inherit "approved" by plugin name alone.
        if key.startswith("sha:"):
            cat = catalog_map.get(key)
        else:
            cat = catalog_map.get(key) or catalog_map.get(f"name:{name.lower()}")

        ban_info = _ac_telemetry.get_banned_otd_info(raw_hash)
        is_ban_name = _ac_telemetry._is_banned_otd_name(name)
        if cat:
            eff_status = cat["status"]
            if cat.get("updated_by") is None:
                if eff_status == "unknown" and off is not None:
                    eff_status = "approved"
                elif eff_status in {"unknown", "suspicious"} and off is None and (ban_info is not None or is_ban_name):
                    eff_status = "banned"
            eff_notes = (
                cat["notes"]
                or (ban_info["note"] if ban_info else None)
                or (_ac_telemetry.format_official_otd_note(off) if off else None)
            )
        else:
            if off is not None:
                eff_status = "approved"
                eff_notes = _ac_telemetry.format_official_otd_note(off)
            elif ban_info is not None or is_ban_name:
                eff_status = "banned"
                eff_notes = ban_info["note"] if ban_info else f"AUTO-BANNED (RED): Prohibited cheat/StopAssist identifier in '{name}'"
            else:
                eff_status = "unknown"
                eff_notes = None

        hash_spoof = bool(off is None and raw_hash and _ac_telemetry.is_official_otd_plugin_name(name))
        item = {
            "name": name,
            "hash": p.get("hash"),
            "key": key,
            "status": eff_status,
            "notes": eff_notes,
            "is_official_otd": bool(off is not None),
            "hash_mismatch": hash_spoof,
            "has_sample": bool(samp is not None),
            "sample_threat_level": samp["threat_level"] if samp else None,
            "capability_flags": samp["capability_flags"] if samp else [],
            "dissect_summary": samp["summary"] if samp else None,
        }
        enriched_plugins.append(item)
        plugin_by_name_lower.setdefault(name.lower(), []).append(item)

    enriched_filter_details = []
    for fd in prof.otd_filter_details or []:
        fd_copy = dict(fd)
        src = str(fd_copy.get("source") or "")
        phash = str(fd_copy.get("plugin_hash") or "").strip().lower()
        off_f = _ac_telemetry.get_official_otd_info(phash) if phash else None
        ban_f = _ac_telemetry.get_banned_otd_info(phash) if phash else None
        is_ban_fname = (
            _ac_telemetry._is_banned_otd_name(str(fd_copy.get("name") or ""))
            or _ac_telemetry._is_banned_otd_name(str(fd_copy.get("full_path") or ""))
            or _ac_telemetry._is_banned_otd_name(str(fd_copy.get("plugin_dll") or ""))
        )
        cat_f = catalog_map.get(f"sha:{phash}") if phash else None
        if src == "builtin":
            f_status = "approved"
            f_official = True
        elif cat_f:
            f_status = cat_f["status"]
            if cat_f.get("updated_by") is None:
                if f_status == "unknown" and off_f is not None:
                    f_status = "approved"
                elif f_status in {"unknown", "suspicious"} and off_f is None and (ban_f is not None or is_ban_fname):
                    f_status = "banned"
            f_official = bool(off_f is not None)
        elif off_f is not None:
            f_status = "approved"
            f_official = True
        elif ban_f is not None or is_ban_fname:
            f_status = "banned"
            f_official = False
        else:
            f_status = "unknown"
            f_official = False
        fd_copy["plugin_status"] = f_status
        fd_copy["is_official_otd"] = f_official
        enriched_filter_details.append(fd_copy)

    return {
        "user_id": int(prof.user_id),
        "username": user_info["username"] if user_info else f"User #{prof.user_id}",
        "country_code": user_info["country_code"] if user_info else None,
        "is_restricted": user_info["is_restricted"] if user_info else False,
        "platform": prof.platform,
        "tablet_model": prof.tablet_model,
        "tablet_area": prof.tablet_area,
        "display_hz": prof.display_hz,
        "audio_offset_ms": prof.audio_offset_ms,
        "active_driver": prof.active_driver,
        "otd_output_mode": prof.otd_output_mode,
        "otd_daemon_hash": prof.otd_daemon_hash,
        "otd_version": prof.otd_version,
        "otd_settings_source": getattr(prof, "otd_settings_source", None),
        "otd_filters": prof.otd_filters or [],
        "otd_filter_details": enriched_filter_details,
        "otd_plugins": enriched_plugins,
        "detected_drivers": prof.detected_drivers or [],
        "hid_devices": prof.hid_devices or [],
        "watch_raw_hid": bool(getattr(prof, "watch_raw_hid", False)),
        "integrity_signals": prof.integrity_signals or [],
        "authguard_verified": bool(prof.authguard_verified),
        "authguard_signals": int(prof.authguard_signals or 0),
        "authguard_trap_flags": int(prof.authguard_trap_flags or 0),
        "authguard_hook_classes": prof.authguard_hook_classes or [],
        "authguard_hw_slots": prof.authguard_hw_slots or {},
        "hw_evasion_score": int(prof.hw_evasion_score or 0),
        "hw_evasion_verdict": prof.hw_evasion_verdict or "clean",
        "correlated_user_ids": prof.correlated_user_ids or [],
        "banned_peer_ids": prof.banned_peer_ids or [],
        "no_replay_count": int(getattr(prof, "no_replay_count", 0) or 0),
        "recovered_replay_count": int(getattr(prof, "recovered_replay_count", 0) or 0),
        "local_missing_replay_count": int(getattr(prof, "local_missing_replay_count", 0) or 0),
        "no_replay_details": list(getattr(prof, "no_replay_details", None) or []),
        "risk_level": prof.risk_level,
        "risk_tags": prof.risk_tags or [],
        "review_status": prof.review_status,
        "review_note": prof.review_note,
        "reviewed_by": prof.reviewed_by,
        "reviewed_at": prof.reviewed_at.isoformat() if prof.reviewed_at else None,
        "last_seen_at": prof.last_seen_at.isoformat() if prof.last_seen_at else None,
    }


async def _load_catalog_map(session: Database) -> dict[str, dict[str, Any]]:
    rows = (await session.exec(select(OtdPluginCatalog))).all()
    return {
        r.plugin_key: {
            "id": r.id,
            "plugin_key": r.plugin_key,
            "display_name": r.display_name,
            "sha256_prefix": r.sha256_prefix,
            "status": r.status,
            "notes": r.notes,
            "updated_by": r.updated_by,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        }
        for r in rows
    }


async def _load_sample_summary_map(session: Database) -> dict[str, dict[str, Any]]:
    rows = (
        await session.exec(
            select(
                OtdPluginSample.sha256_prefix,
                OtdPluginSample.threat_level,
                OtdPluginSample.capability_flags,
                OtdPluginSample.is_managed_dotnet,
                OtdPluginSample.summary,
                OtdPluginSample.file_size,
            )
        )
    ).all()
    return {
        str(r[0]): {
            "sha256_prefix": str(r[0]),
            "threat_level": str(r[1] or "clean"),
            "capability_flags": list(r[2] or []),
            "is_managed_dotnet": bool(r[3]),
            "summary": r[4],
            "file_size": int(r[5] or 0),
        }
        for r in rows
    }


@router.get("/admin/anticheat/overview", tags=["Admin Anti-cheat"])
async def admin_anticheat_overview(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    profiles = (await session.exec(select(UserAnticheatProfile))).all()
    total_profiles = len(profiles)
    by_risk = {"critical": 0, "suspicious": 0, "review": 0, "clean": 0}
    open_triage = 0
    integrity_flagged = 0
    otd_users = 0
    otd_flagged = 0
    multi_account_flagged = 0
    no_replay_flagged = 0
    local_missing_flagged = 0
    authguard_verified = 0
    watching_raw_hid = 0
    platforms: dict[str, int] = {}
    no_replay_candidates: list[UserAnticheatProfile] = []

    for p in profiles:
        rl = p.risk_level if p.risk_level in by_risk else "clean"
        by_risk[rl] += 1
        if rl != "clean" and p.review_status != "reviewed":
            open_triage += 1
        tags = set(p.risk_tags or [])
        if tags & {"integrity_tamper", "integrity_warning", "authguard_trap", "authguard_hook", "authguard_signal"}:
            integrity_flagged += 1
        if (p.otd_plugins or []) or (p.otd_filters or []) or (p.otd_filter_details or []) or p.active_driver:
            otd_users += 1
        if tags & {"otd_suspicious", "otd_banned", "otd_unknown_source", "virtual_hid_driver", "raw_hid_anomaly"}:
            otd_flagged += 1
        if tags & {"banned_peer", "hw_evasion", "hw_review", "multi_account"}:
            multi_account_flagged += 1
        nr_cnt = int(getattr(p, "no_replay_count", 0) or 0)
        lm_cnt = int(getattr(p, "local_missing_replay_count", 0) or 0)
        if nr_cnt > 0 or lm_cnt > 0 or (tags & {"local_replay_missing", "no_replay_spam"}):
            no_replay_flagged += 1
            no_replay_candidates.append(p)
        if lm_cnt > 0:
            local_missing_flagged += 1
        if p.authguard_verified:
            authguard_verified += 1
        if getattr(p, "watch_raw_hid", False):
            watching_raw_hid += 1
        plat = p.platform or "unknown"
        platforms[plat] = platforms.get(plat, 0) + 1

    no_replay_candidates.sort(
        key=lambda p: (
            -int(getattr(p, "local_missing_replay_count", 0) or 0),
            -int(getattr(p, "no_replay_count", 0) or 0),
            -(p.last_seen_at.timestamp() if p.last_seen_at else 0),
        )
    )
    top_nr_slice = no_replay_candidates[:12]
    nr_user_map = await _load_user_map(session, [int(p.user_id) for p in top_nr_slice]) if top_nr_slice else {}
    top_no_replay_users = [
        {
            "user_id": int(p.user_id),
            "username": (nr_user_map.get(int(p.user_id)) or {}).get("username") or f"User #{p.user_id}",
            "no_replay_count": int(getattr(p, "no_replay_count", 0) or 0),
            "local_missing_replay_count": int(getattr(p, "local_missing_replay_count", 0) or 0),
            "recovered_replay_count": int(getattr(p, "recovered_replay_count", 0) or 0),
            "risk_level": p.risk_level,
        }
        for p in top_nr_slice
    ]

    open_alerts = int(
        (
            await session.exec(
                select(func.count())
                .select_from(SuspiciousAlert)
                .where(col(SuspiciousAlert.resolved_at).is_(None))
            )
        ).one()
    )
    replay_critical = int(
        (
            await session.exec(
                select(func.count())
                .select_from(ScoreAnticheatAnalysis)
                .where(ScoreAnticheatAnalysis.verdict == "critical")
            )
        ).one()
    )
    replay_suspicious = int(
        (
            await session.exec(
                select(func.count())
                .select_from(ScoreAnticheatAnalysis)
                .where(ScoreAnticheatAnalysis.verdict == "suspicious")
            )
        ).one()
    )

    raw_hid_scores_count = int(
        (
            await session.exec(
                select(func.count()).select_from(ScoreRawHidTelemetry)
            )
        ).one()
    )

    return {
        "total_profiles": total_profiles,
        "open_triage": open_triage,
        "by_risk": by_risk,
        "integrity_flagged": integrity_flagged,
        "otd_users": otd_users,
        "otd_flagged": otd_flagged,
        "multi_account_flagged": multi_account_flagged,
        "no_replay_flagged": no_replay_flagged,
        "local_missing_flagged": local_missing_flagged,
        "top_no_replay_users": top_no_replay_users,
        "authguard_verified": authguard_verified,
        "watching_raw_hid": watching_raw_hid,
        "raw_hid_scores": raw_hid_scores_count,
        "open_alerts": open_alerts,
        "replay_critical": replay_critical,
        "replay_suspicious": replay_suspicious,
        "platforms": platforms,
    }


@router.get("/admin/anticheat/triage", tags=["Admin Anti-cheat"])
async def admin_anticheat_triage(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    category: Annotated[str, Query()] = "all",
    risk: Annotated[str, Query()] = "flagged",
    review_status: Annotated[str, Query()] = "open",
    search: Annotated[str, Query()] = "",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    profiles = (
        await session.exec(
            select(UserAnticheatProfile).order_by(col(UserAnticheatProfile.last_seen_at).desc())
        )
    ).all()
    catalog_map = await _load_catalog_map(session)
    sample_map = await _load_sample_summary_map(session)
    user_map = await _load_user_map(session, [int(p.user_id) for p in profiles])

    cat_tag_sets = {
        "integrity": {"integrity_tamper", "integrity_warning", "authguard_trap", "authguard_hook", "authguard_signal"},
        "otd": {"otd_suspicious", "otd_banned", "otd_unknown_source", "otd_unsaved_ram", "virtual_hid_driver", "raw_hid_anomaly", "input_remapper"},
        "multi_account": {"banned_peer", "hw_evasion", "hw_review", "multi_account"},
        "no_replay": {"local_replay_missing", "no_replay_spam"},
    }
    risk_order = {"critical": 3, "suspicious": 2, "review": 1, "clean": 0}
    q = search.strip().lower()

    filtered: list[UserAnticheatProfile] = []
    for p in profiles:
        nr_cnt = int(getattr(p, "no_replay_count", 0) or 0)
        lm_cnt = int(getattr(p, "local_missing_replay_count", 0) or 0)
        if category == "no_replay":
            if nr_cnt <= 0 and lm_cnt <= 0 and not (set(p.risk_tags or []) & cat_tag_sets["no_replay"]):
                continue
            if risk in risk_order and p.risk_level != risk:
                continue
        else:
            if risk == "flagged" and p.risk_level == "clean":
                continue
            elif risk in risk_order and p.risk_level != risk:
                continue

        if review_status and review_status != "all":
            if review_status == "unresolved" and p.review_status == "reviewed":
                continue
            elif review_status != "unresolved" and p.review_status != review_status:
                continue

        if category in cat_tag_sets and category != "no_replay":
            if not (set(p.risk_tags or []) & cat_tag_sets[category]):
                continue

        if q:
            u = user_map.get(int(p.user_id))
            uname = (u["username"] if u else "").lower()
            if q not in uname and q != str(p.user_id):
                continue

        filtered.append(p)

    if category == "no_replay":
        filtered.sort(
            key=lambda p: (
                -int(getattr(p, "local_missing_replay_count", 0) or 0),
                -int(getattr(p, "no_replay_count", 0) or 0),
                -risk_order.get(p.risk_level, 0),
            )
        )
    else:
        filtered.sort(
            key=lambda p: (
                -risk_order.get(p.risk_level, 0),
                -(p.last_seen_at.timestamp() if p.last_seen_at else 0),
            )
        )
    total = len(filtered)
    page_items = filtered[offset : offset + limit]

    return {
        "total": total,
        "items": [
            _serialize_profile(p, user_map.get(int(p.user_id)), catalog_map, sample_map)
            for p in page_items
        ],
    }


@router.post("/admin/anticheat/users/{user_id}/review", tags=["Admin Anti-cheat"])
async def admin_anticheat_set_review(
    user_id: int,
    body: _ReviewUpdateBody,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    admin_user = await require_admin(session, user_and_token)
    if body.review_status not in {"open", "reviewed", "watching"}:
        raise HTTPException(status_code=400, detail="review_status must be open, reviewed, or watching")

    prof = await session.get(UserAnticheatProfile, user_id)
    if prof is None:
        prof = UserAnticheatProfile(user_id=user_id, last_seen_at=utcnow(), updated_at=utcnow())
        session.add(prof)

    prof.review_status = body.review_status
    if body.review_note is not None:
        prof.review_note = body.review_note.strip()[:2000] or None
    prof.reviewed_by = int(admin_user.id)
    prof.reviewed_at = utcnow()
    prof.updated_at = utcnow()
    await session.commit()

    return {
        "user_id": user_id,
        "review_status": prof.review_status,
        "review_note": prof.review_note,
        "reviewed_by": prof.reviewed_by,
        "reviewed_at": prof.reviewed_at.isoformat() if prof.reviewed_at else None,
    }


@router.get("/admin/anticheat/integrity", tags=["Admin Anti-cheat"])
async def admin_anticheat_integrity(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    only_flagged: Annotated[bool, Query()] = True,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    profiles = (
        await session.exec(
            select(UserAnticheatProfile).order_by(col(UserAnticheatProfile.last_seen_at).desc())
        )
    ).all()
    catalog_map = await _load_catalog_map(session)
    sample_map = await _load_sample_summary_map(session)
    user_map = await _load_user_map(session, [int(p.user_id) for p in profiles])

    integ_tags = {"integrity_tamper", "integrity_warning", "authguard_trap", "authguard_hook", "authguard_signal"}
    matched = [
        p for p in profiles
        if (not only_flagged) or bool(set(p.risk_tags or []) & integ_tags) or bool(p.integrity_signals) or p.authguard_trap_flags or p.authguard_signals
    ]
    total = len(matched)
    return {
        "total": total,
        "items": [
            _serialize_profile(p, user_map.get(int(p.user_id)), catalog_map)
            for p in matched[offset : offset + limit]
        ],
    }


@router.get("/admin/anticheat/otd", tags=["Admin Anti-cheat"])
async def admin_anticheat_otd(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    search: Annotated[str, Query()] = "",
    status_filter: Annotated[str, Query()] = "all",
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    profiles = (
        await session.exec(
            select(UserAnticheatProfile).order_by(col(UserAnticheatProfile.last_seen_at).desc())
        )
    ).all()
    catalog_map = await _load_catalog_map(session)
    sample_map = await _load_sample_summary_map(session)
    user_map = await _load_user_map(session, [int(p.user_id) for p in profiles])

    q = search.strip().lower()
    filter_counts: dict[str, int] = {}
    filter_statuses: dict[str, set[str]] = {}
    plugin_counts: dict[str, int] = {}
    plugin_statuses: dict[str, set[str]] = {}
    driver_counts: dict[str, int] = {}
    matched: list[dict[str, Any]] = []

    def _agg_status(st_set: set[str] | None) -> str:
        if not st_set:
            return "unknown"
        if "banned" in st_set:
            return "banned"
        if "suspicious" in st_set:
            return "suspicious"
        if "unknown" in st_set:
            return "unknown"
        return "approved"

    for p in profiles:
        has_otd = (
            bool(p.otd_plugins)
            or bool(p.otd_filters)
            or bool(p.otd_filter_details)
            or bool(p.tablet_model)
            or bool(p.active_driver)
            or bool(p.detected_drivers)
            or bool(p.hid_devices)
        )
        if not has_otd:
            continue

        ser = _serialize_profile(p, user_map.get(int(p.user_id)), catalog_map, sample_map)
        drv_label = ser["active_driver"] or ("OpenTabletDriver" if (ser["otd_plugins"] or ser["otd_filters"]) else None)
        if drv_label:
            driver_counts[drv_label] = driver_counts.get(drv_label, 0) + 1

        detail_status_by_path: dict[str, str] = {}
        for fd in ser.get("otd_filter_details") or []:
            fp = str(fd.get("full_path") or fd.get("name") or "")
            src = str(fd.get("source") or "")
            if src == "builtin":
                fst = "approved"
            elif src == "unknown_source":
                fst = "suspicious"
            else:
                fst = str(fd.get("plugin_status") or "unknown")
            if fp:
                detail_status_by_path[fp] = fst

        for f in ser["otd_filters"]:
            filter_counts[f] = filter_counts.get(f, 0) + 1
            fst = detail_status_by_path.get(f)
            if not fst:
                f_low = f.lower()
                if f_low.startswith("opentabletdriver."):
                    fst = "approved"
                else:
                    root_ns = f_low.split(".")[0].strip()
                    matched_pls = [
                        pl["status"]
                        for pl in ser["otd_plugins"]
                        if pl.get("hash") and (pl["name"].strip().lower() == root_ns or f_low.startswith(f"{pl['name'].strip().lower()}."))
                    ]
                    fst = _agg_status(set(matched_pls)) if matched_pls else "unknown"
            filter_statuses.setdefault(f, set()).add(fst)

        for pl in ser["otd_plugins"]:
            p_name = pl["name"]
            plugin_counts[p_name] = plugin_counts.get(p_name, 0) + 1
            plugin_statuses.setdefault(p_name, set()).add(str(pl.get("status") or "unknown"))

        if status_filter != "all":
            statuses = {pl["status"] for pl in ser["otd_plugins"]}
            flagged_tags = {"otd_suspicious", "otd_banned", "otd_unknown_source", "otd_unsaved_ram", "virtual_hid_driver", "raw_hid_anomaly"}
            if status_filter == "flagged":
                if not (statuses & {"suspicious", "banned"}) and not (set(ser["risk_tags"]) & flagged_tags):
                    continue
            elif status_filter == "watching_hid":
                if not ser["watch_raw_hid"]:
                    continue
            elif status_filter == "official":
                if not any(pl.get("is_official_otd") for pl in ser["otd_plugins"]):
                    continue
            elif status_filter == "unlisted":
                if not any(not pl.get("is_official_otd") for pl in ser["otd_plugins"]):
                    continue
            elif status_filter not in statuses:
                continue

        if q:
            hay = " ".join(
                [
                    ser["username"],
                    str(ser["user_id"]),
                    ser["tablet_model"] or "",
                    ser["active_driver"] or "",
                    " ".join(ser["otd_filters"]),
                    " ".join(pl["name"] for pl in ser["otd_plugins"]),
                    " ".join(f"{h.get('vid_pid', '')} {h.get('name', '')}" for h in ser["hid_devices"]),
                    " ".join(str(d.get("name", "")) for d in ser["detected_drivers"]),
                ]
            ).lower()
            if q not in hay:
                continue

        matched.append(ser)

    top_filters = sorted(filter_counts.items(), key=lambda kv: -kv[1])[:20]
    top_plugins = sorted(plugin_counts.items(), key=lambda kv: -kv[1])[:20]
    top_drivers = sorted(driver_counts.items(), key=lambda kv: -kv[1])[:12]

    return {
        "total": len(matched),
        "items": matched[offset : offset + limit],
        "top_filters": [
            {"name": k, "count": v, "status": _agg_status(filter_statuses.get(k))}
            for k, v in top_filters
        ],
        "top_plugins": [
            {"name": k, "count": v, "status": _agg_status(plugin_statuses.get(k))}
            for k, v in top_plugins
        ],
        "top_drivers": [{"name": k, "count": v} for k, v in top_drivers],
    }


@router.get("/admin/anticheat/otd/catalog", tags=["Admin Anti-cheat"])
async def admin_anticheat_otd_catalog(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    await require_admin(session, user_and_token)
    rows = (
        await session.exec(
            select(OtdPluginCatalog).order_by(col(OtdPluginCatalog.updated_at).desc())
        )
    ).all()

    profiles = (await session.exec(select(UserAnticheatProfile))).all()
    sample_map = await _load_sample_summary_map(session)
    usage: dict[str, int] = {}
    for p in profiles:
        for pl in p.otd_plugins or []:
            k = str(pl.get("key") or "")
            if k:
                usage[k] = usage.get(k, 0) + 1

    items_out = []
    for r in rows:
        raw_h = r.sha256_prefix or (r.plugin_key[4:] if r.plugin_key.startswith("sha:") else None)
        sha16 = str(raw_h).strip().lower()[:16] if raw_h else ""
        off = _ac_telemetry.get_official_otd_info(raw_h)
        ban_c = _ac_telemetry.get_banned_otd_info(raw_h)
        samp = sample_map.get(sha16) if sha16 else None
        eff_status = r.status
        if r.updated_by is None:
            if eff_status == "unknown" and off is not None:
                eff_status = "approved"
            elif eff_status in {"unknown", "suspicious"} and off is None and (ban_c is not None or _ac_telemetry._is_banned_otd_name(r.display_name)):
                eff_status = "banned"
        items_out.append({
            "id": r.id,
            "plugin_key": r.plugin_key,
            "display_name": r.display_name,
            "sha256_prefix": r.sha256_prefix,
            "status": eff_status,
            "is_official_otd": bool(off is not None),
            "hash_mismatch": bool(off is None and raw_h and _ac_telemetry.is_official_otd_plugin_name(r.display_name)),
            "has_sample": bool(samp is not None),
            "sample_threat_level": samp["threat_level"] if samp else None,
            "capability_flags": samp["capability_flags"] if samp else [],
            "dissect_summary": samp["summary"] if samp else None,
            "notes": r.notes or (samp["summary"] if samp else None) or (_ac_telemetry.format_official_otd_note(off) if off else None),
            "user_count": usage.get(r.plugin_key, 0),
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
        })

    return {
        "official_hashes_count": len(_ac_telemetry._load_official_otd_hashes()),
        "dissected_samples_count": len(sample_map),
        "items": items_out,
    }


@router.post("/admin/anticheat/otd/catalog/sync-official", tags=["Admin Anti-cheat"])
async def admin_anticheat_sync_official_otd_catalog(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    fetch_remote: Annotated[bool, Query()] = True,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)
    return await _ac_telemetry.sync_official_otd_repository(session, fetch_remote=fetch_remote)


@router.put("/admin/anticheat/otd/catalog", tags=["Admin Anti-cheat"])
async def admin_anticheat_upsert_otd_catalog(
    body: _OtdCatalogUpdateBody,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    admin_user = await require_admin(session, user_and_token)
    if body.status not in {"approved", "unknown", "suspicious", "banned"}:
        raise HTTPException(status_code=400, detail="Invalid status")

    key = body.plugin_key.strip()[:128]
    if not key:
        raise HTTPException(status_code=400, detail="plugin_key required")

    row = (await session.exec(select(OtdPluginCatalog).where(OtdPluginCatalog.plugin_key == key))).first()
    now = utcnow()
    if row is None:
        row = OtdPluginCatalog(
            plugin_key=key,
            display_name=(body.display_name or key)[:160],
            sha256_prefix=body.sha256_prefix,
            status=body.status,
            notes=body.notes,
            updated_by=int(admin_user.id),
            created_at=now,
            updated_at=now,
        )
        session.add(row)
    else:
        if body.display_name:
            row.display_name = body.display_name[:160]
        if body.sha256_prefix is not None:
            row.sha256_prefix = body.sha256_prefix
        row.status = body.status
        if body.notes is not None:
            row.notes = body.notes.strip()[:1000] or None
        row.updated_by = int(admin_user.id)
        row.updated_at = now

    await session.commit()
    recomputed = await _ac_telemetry.recompute_all_profile_risks(session)
    return {
        "plugin_key": row.plugin_key,
        "status": row.status,
        "profiles_recomputed": recomputed,
    }


@router.get("/admin/anticheat/multi-account", tags=["Admin Anti-cheat"])
async def admin_anticheat_multi_account(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    only_banned_links: Annotated[bool, Query()] = False,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    profiles = (
        await session.exec(
            select(UserAnticheatProfile).order_by(col(UserAnticheatProfile.last_seen_at).desc())
        )
    ).all()
    catalog_map = await _load_catalog_map(session)

    relevant = []
    all_uids: list[int] = []
    for p in profiles:
        has_peers = bool(p.correlated_user_ids) or bool(p.banned_peer_ids) or p.hw_evasion_score > 0
        if not has_peers:
            continue
        if only_banned_links and not p.banned_peer_ids and p.hw_evasion_score < 35:
            continue
        relevant.append(p)
        all_uids.append(int(p.user_id))
        all_uids.extend(int(x) for x in (p.correlated_user_ids or []))
        all_uids.extend(int(x) for x in (p.banned_peer_ids or []))

    relevant.sort(
        key=lambda p: (
            -len(p.banned_peer_ids or []),
            -int(p.hw_evasion_score or 0),
            -len(p.correlated_user_ids or []),
        )
    )
    user_map = await _load_user_map(session, all_uids)

    items = []
    for p in relevant[offset : offset + limit]:
        ser = _serialize_profile(p, user_map.get(int(p.user_id)), catalog_map, sample_map)
        ser["correlated_users"] = [
            user_map.get(int(uid), {"id": int(uid), "username": f"User #{uid}", "is_restricted": False})
            for uid in (p.correlated_user_ids or [])
        ]
        ser["banned_peers"] = [
            user_map.get(int(uid), {"id": int(uid), "username": f"User #{uid}", "is_restricted": True})
            for uid in (p.banned_peer_ids or [])
        ]
        items.append(ser)

    return {"total": len(relevant), "items": items}


@router.get("/admin/anticheat/users/{user_id}/dossier", tags=["Admin Anti-cheat"])
async def admin_anticheat_user_dossier(
    user_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    prof = await session.get(UserAnticheatProfile, user_id)
    if prof is None:
        prof = await _ac_telemetry.upsert_user_profile(session, redis, user_id)

    catalog_map = await _load_catalog_map(session)
    sample_map = await _load_sample_summary_map(session)
    related_ids = [user_id]
    if prof:
        related_ids.extend(int(x) for x in (prof.correlated_user_ids or []))
        related_ids.extend(int(x) for x in (prof.banned_peer_ids or []))
    user_map = await _load_user_map(session, related_ids)

    hwids = await hwid_tracker.hwids_for(redis, user_id)
    hwid_v2s = await hwid_tracker.v2_for_user(redis, user_id)
    tokens = await hwid_tracker.tokens_for_user(redis, user_id)

    analyses = (
        await session.exec(
            select(ScoreAnticheatAnalysis)
            .where(ScoreAnticheatAnalysis.user_id == user_id)
            .order_by(col(ScoreAnticheatAnalysis.analyzed_at).desc())
            .limit(25)
        )
    ).all()

    alerts = (
        await session.exec(
            select(SuspiciousAlert)
            .where(SuspiciousAlert.user_id == user_id)
            .order_by(col(SuspiciousAlert.created_at).desc())
            .limit(25)
        )
    ).all()

    raw_hid_rows = (
        await session.exec(
            select(
                ScoreRawHidTelemetry.score_id,
                ScoreRawHidTelemetry.beatmap_id,
                ScoreRawHidTelemetry.has_tablet_correlation,
                ScoreRawHidTelemetry.primary_vid_pid,
                ScoreRawHidTelemetry.raw_sample_count,
                ScoreRawHidTelemetry.paired_sample_count,
                ScoreRawHidTelemetry.estimated_latency_ms,
                ScoreRawHidTelemetry.affine_r2,
                ScoreRawHidTelemetry.affine_rms_px,
                ScoreRawHidTelemetry.max_deviation_px,
                ScoreRawHidTelemetry.target_pull_score,
                ScoreRawHidTelemetry.lateral_pull_score,
                ScoreRawHidTelemetry.synthetic_mouse_ratio,
                ScoreRawHidTelemetry.hit_window_synthetic_ratio,
                ScoreRawHidTelemetry.distinct_pointer_handles,
                ScoreRawHidTelemetry.intermittent_synthetic,
                ScoreRawHidTelemetry.has_trace,
                ScoreRawHidTelemetry.created_at,
                ScoreRawHidTelemetry.raw_source,
                ScoreRawHidTelemetry.live_otd_filters,
            )
            .where(ScoreRawHidTelemetry.user_id == user_id)
            .order_by(col(ScoreRawHidTelemetry.created_at).desc())
            .limit(25)
        )
    ).all()

    profile_data = _serialize_profile(prof, user_map.get(user_id), catalog_map, sample_map) if prof else None
    if profile_data:
        profile_data["correlated_users"] = [
            user_map.get(int(uid), {"id": int(uid), "username": f"User #{uid}", "is_restricted": False})
            for uid in (prof.correlated_user_ids or [])
        ]
        profile_data["banned_peers"] = [
            user_map.get(int(uid), {"id": int(uid), "username": f"User #{uid}", "is_restricted": True})
            for uid in (prof.banned_peer_ids or [])
        ]

    return {
        "user": user_map.get(user_id, {"id": user_id, "username": f"User #{user_id}", "is_restricted": False}),
        "profile": profile_data,
        "hardware": {
            "hwids": hwids,
            "hwid_v2s": hwid_v2s,
            "device_tokens": tokens,
        },
        "recent_analyses": [
            {
                "score_id": int(a.score_id),
                "verdict": a.verdict,
                "confidence": float(a.confidence),
                "trust_factor_applied": float(a.trust_factor_applied),
                "detectors_fired": a.detectors_fired or [],
                "reasons": a.reasons or [],
                "replay_was_available": bool(a.replay_was_available),
                "analyzed_at": a.analyzed_at.isoformat() if a.analyzed_at else None,
            }
            for a in analyses
        ],
        "recent_raw_hid_scores": [
            {
                "score_id": int(r[0]),
                "beatmap_id": int(r[1]) if r[1] is not None else None,
                "has_tablet_correlation": bool(r[2]),
                "primary_vid_pid": r[3],
                "raw_sample_count": int(r[4] or 0),
                "paired_sample_count": int(r[5] or 0),
                "estimated_latency_ms": float(r[6] or 0.0),
                "affine_r2": float(r[7] or 0.0),
                "affine_rms_px": float(r[8] or 0.0),
                "max_deviation_px": float(r[9] or 0.0),
                "target_pull_score": float(r[10] or 0.0),
                "lateral_pull_score": float(r[11] or 0.0),
                "synthetic_mouse_ratio": float(r[12] or 0.0),
                "hit_window_synthetic_ratio": float(r[13] or 0.0),
                "distinct_pointer_handles": int(r[14] or 0),
                "intermittent_synthetic": bool(r[15]),
                "has_trace": bool(r[16]),
                "created_at": r[17].isoformat() if r[17] else None,
                "raw_source": r[18],
                "live_otd_filters": list(r[19] or []),
            }
            for r in raw_hid_rows
        ],
        "recent_alerts": [_serialize_alert(al) for al in alerts],
    }


def _decode_thid_trace(trace_b64: str) -> dict[str, Any]:
    raw_compressed = _b64.b64decode(trace_b64)
    buf = _zlib.decompress(raw_compressed)
    if len(buf) < 10 or buf[:4] != b"THID":
        raise ValueError("Invalid THID magic header")

    version = buf[4]
    if version != 1:
        raise ValueError(f"Unsupported THID version {version}")

    flags = buf[5]
    pt_count, hit_count = _struct.unpack_from("<HH", buf, 6)
    expected_len = 10 + pt_count * 12 + hit_count * 8
    if len(buf) < expected_len:
        raise ValueError("Truncated THID binary payload")

    offset = 10
    points: list[list[float]] = []
    for _ in range(pt_count):
        t_ms, rx10, ry10, gx10, gy10 = _struct.unpack_from("<ihhhh", buf, offset)
        points.append([t_ms, round(rx10 * 0.1, 1), round(ry10 * 0.1, 1), round(gx10 * 0.1, 1), round(gy10 * 0.1, 1)])
        offset += 12

    hits: list[list[float]] = []
    for _ in range(hit_count):
        t_ms, x10, y10 = _struct.unpack_from("<ihh", buf, offset)
        hits.append([t_ms, round(x10 * 0.1, 1), round(y10 * 0.1, 1)])
        offset += 8

    return {
        "version": int(version),
        "has_correlation": bool(flags & 1),
        "intermittent_synthetic": bool(flags & 2),
        "point_count": int(pt_count),
        "hit_count": int(hit_count),
        # Compact 5-tuples [t_ms, raw_mapped_x, raw_mapped_y, game_x, game_y] and 3-tuples [t_ms, hit_x, hit_y]
        "points": points,
        "hits": hits,
    }


@router.post("/admin/anticheat/users/{user_id}/watch-raw-hid", tags=["Admin Anti-cheat"])
async def admin_anticheat_set_watch_raw_hid(
    user_id: int,
    body: _WatchRawHidBody,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    admin_user = await require_admin(session, user_and_token)

    prof = await session.get(UserAnticheatProfile, user_id)
    if prof is None:
        prof = UserAnticheatProfile(user_id=user_id, last_seen_at=utcnow(), updated_at=utcnow())
        session.add(prof)

    prof.watch_raw_hid = bool(body.watch_raw_hid)
    if prof.watch_raw_hid and prof.review_status == "open":
        prof.review_status = "watching"
    prof.updated_at = utcnow()
    await session.commit()

    logger.info(
        f"admin {admin_user.username}#{admin_user.id} set watch_raw_hid={prof.watch_raw_hid} for user {user_id}"
    )
    return {
        "user_id": user_id,
        "watch_raw_hid": bool(prof.watch_raw_hid),
        "review_status": prof.review_status,
    }


@router.get("/admin/anticheat/scores/{score_id}/raw-hid", tags=["Admin Anti-cheat"])
async def admin_anticheat_get_score_raw_hid(
    score_id: int,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    await require_admin(session, user_and_token)

    row = await session.get(ScoreRawHidTelemetry, score_id)
    if row is None:
        raise HTTPException(status_code=404, detail="No Raw HID telemetry recorded for this score")

    trace_decoded: dict[str, Any] | None = None
    if row.trace_b64:
        try:
            trace_decoded = _decode_thid_trace(row.trace_b64)
        except Exception as exc:
            logger.warning(f"Failed to decode THID trace for score {score_id}: {exc}")

    return {
        "score_id": int(row.score_id),
        "user_id": int(row.user_id),
        "beatmap_id": int(row.beatmap_id) if row.beatmap_id is not None else None,
        "has_tablet_correlation": bool(row.has_tablet_correlation),
        "primary_vid_pid": row.primary_vid_pid,
        "raw_source": getattr(row, "raw_source", None),
        "live_otd_filters": list(getattr(row, "live_otd_filters", None) or []),
        "raw_sample_count": int(row.raw_sample_count or 0),
        "paired_sample_count": int(row.paired_sample_count or 0),
        "estimated_latency_ms": float(row.estimated_latency_ms or 0.0),
        "affine_r2": float(row.affine_r2 or 0.0),
        "affine_rms_px": float(row.affine_rms_px or 0.0),
        "max_deviation_px": float(row.max_deviation_px or 0.0),
        "target_pull_score": float(row.target_pull_score or 0.0),
        "lateral_pull_score": float(row.lateral_pull_score or 0.0),
        "synthetic_mouse_ratio": float(row.synthetic_mouse_ratio or 0.0),
        "hit_window_synthetic_ratio": float(row.hit_window_synthetic_ratio or 0.0),
        "distinct_pointer_handles": int(row.distinct_pointer_handles or 0),
        "intermittent_synthetic": bool(row.intermittent_synthetic),
        "has_trace": bool(row.has_trace and trace_decoded is not None),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "trace": trace_decoded,
    }


@router.post("/admin/anticheat/backfill-profiles", tags=["Admin Anti-cheat"])
async def admin_anticheat_backfill_profiles(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    redis: Redis,
    limit: Annotated[int, Query(ge=1, le=2000)] = 500,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)
    count = await _ac_telemetry.backfill_profiles_from_redis(redis, session, limit=limit)
    nr_res = await _ac_telemetry.backfill_no_replay_metrics(session, lookback_days=30)
    return {"backfilled": count, **nr_res}


@router.post("/admin/anticheat/backfill-no-replays", tags=["Admin Anti-cheat"])
async def admin_anticheat_backfill_no_replays(
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
    days: Annotated[int, Query(ge=1, le=180)] = 30,
) -> dict[str, Any]:
    await require_admin(session, user_and_token)
    return await _ac_telemetry.backfill_no_replay_metrics(session, lookback_days=days)


def _serialize_otd_sample(row: OtdPluginSample) -> dict[str, Any]:
    return {
        "sha256_prefix": row.sha256_prefix,
        "sha256_full": row.sha256_full,
        "file_name": row.file_name,
        "file_size": int(row.file_size or 0),
        "machine": row.machine,
        "uploaded_by_user_id": int(row.uploaded_by_user_id) if row.uploaded_by_user_id is not None else None,
        "is_managed_dotnet": bool(row.is_managed_dotnet),
        "assembly_name": row.assembly_name,
        "assembly_version": row.assembly_version,
        "threat_level": row.threat_level,
        "pipeline_positions": list(row.pipeline_positions or []),
        "plugin_classes": list(row.plugin_classes or []),
        "capability_flags": list(row.capability_flags or []),
        "suspicious_imports": list(row.suspicious_imports or []),
        "referenced_types": list(row.referenced_types or []),
        "user_strings": list(row.user_strings or []),
        "summary": row.summary,
        "decompiled_csharp": row.decompiled_csharp,
        "has_binary": bool(row.binary_zlib_b64),
        "created_at": row.created_at.isoformat() if row.created_at else None,
        "updated_at": row.updated_at.isoformat() if row.updated_at else None,
    }


@router.get("/admin/anticheat/otd/samples/{sha16}", tags=["Admin Anti-cheat"])
async def admin_anticheat_get_otd_sample(
    sha16: str,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    await require_admin(session, user_and_token)
    cleaned = sha16.strip().lower()
    if cleaned.startswith("sha:"):
        cleaned = cleaned[4:]
    cleaned = cleaned[:16]
    row = await session.get(OtdPluginSample, cleaned)
    if row is None:
        raise HTTPException(
            status_code=404,
            detail="Binary sample not collected yet. It will be uploaded automatically the next time a player with this unlisted DLL connects.",
        )
    return _serialize_otd_sample(row)


@router.post("/admin/anticheat/otd/samples/dissect", tags=["Admin Anti-cheat"])
async def admin_anticheat_dissect_uploaded_dll(
    body: _AdminOtdDissectBody,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    admin_user = await require_admin(session, user_and_token)
    try:
        raw_bytes = _b64.b64decode((body.dll_b64 or "").strip(), validate=False)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid base64 payload: {exc}") from exc

    try:
        res = await _ac_telemetry.ingest_otd_plugin_sample(
            db=session,
            file_name=(body.file_name or "plugin.dll").strip()[:160],
            dll_bytes=raw_bytes,
            uploaded_by_user_id=int(admin_user.id),
            allow_official=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    row = await session.get(OtdPluginSample, res["sha256_prefix"])
    if row is None:
        return res
    return _serialize_otd_sample(row)


@router.post("/admin/anticheat/otd/samples/{sha16}/redecompile", tags=["Admin Anti-cheat"])
async def admin_anticheat_redecompile_otd_sample(
    sha16: str,
    session: Database,
    user_and_token: Annotated[UserAndToken, Security(get_client_user_and_token)],
) -> dict[str, Any]:
    await require_admin(session, user_and_token)
    cleaned = sha16.strip().lower()
    if cleaned.startswith("sha:"):
        cleaned = cleaned[4:]
    cleaned = cleaned[:16]
    row = await session.get(OtdPluginSample, cleaned)
    if row is None or not row.binary_zlib_b64:
        raise HTTPException(status_code=404, detail="Stored binary sample not available")

    raw_bytes = _zlib.decompress(_b64.b64decode(row.binary_zlib_b64))
    res = await _ac_telemetry.ingest_otd_plugin_sample(
        db=session,
        file_name=row.file_name,
        dll_bytes=raw_bytes,
        uploaded_by_user_id=row.uploaded_by_user_id,
        allow_official=True,
    )
    refreshed = await session.get(OtdPluginSample, res["sha256_prefix"])
    return _serialize_otd_sample(refreshed) if refreshed else res
