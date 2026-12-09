"""Recalculate scores after the DA Extended Limits bounds + Deflate low-AR rebalance.

Handles three buckets idempotently:
  1. Legit DA Extended Limits scores (e.g. AR/OD 10.1..11) unfairly marked
     ranked=0 since 2026-12-07 20:50 UTC -> restored to ranked=1 with full PP.
  2. Existing ranked=1 DA scores outside valid client bounds or with AR < 0
     (e.g. CS=44, CS=-109, AR=-10, mania OD<=6) -> unranked (ranked=0, pp=0).
  3. Existing ranked=1 standard-family scores using Deflate (DF) with effective
     final AR < 6 -> recalculated via calculate_pp (40% PP multiplier).

Then rebuilds best_scores, total_score_best_scores, user_statistics (pp,
hit_accuracy, ranked_score), and invalidates Redis user/ranking caches.

Usage (inside osu_api_server):
    uv run --no-sync python scripts/recalc_da_deflate.py          # dry run
    uv run --no-sync python scripts/recalc_da_deflate.py --apply  # write changes
"""

from __future__ import annotations

import argparse
import asyncio
from datetime import datetime

from sqlalchemy import text
from sqlmodel import col, delete, func, select

from app.calculator import (
    DEFLATE_LOW_AR_THRESHOLD,
    effective_ar_with_mods,
    init_calculator,
    pre_fetch_and_calculate_pp,
)
from app.config import settings
from app.database.beatmap import Beatmap
from app.database.best_scores import BestScore
from app.database.score import Score, calculate_user_pp
from app.database.statistics import UserStatistics
from app.database.total_score_best_scores import TotalScoreBestScore
from app.dependencies.database import get_redis, with_db
from app.dependencies.fetcher import get_fetcher
from app.log import logger
from app.models.mods import init_ranked_mods, mod_to_save, mods_can_get_pp
from app.models.score import GameMode

PATCH_CUTOFF = datetime(2026, 12, 7, 20, 50, 0)


def _score_should_be_ranked(score: Score, beatmap: Beatmap | None) -> bool:
    if not score.passed:
        return False
    if not mods_can_get_pp(int(score.gamemode), score.mods or []):
        return False
    if score.gamemode == GameMode.OSUAP:
        status = beatmap.beatmap_status if beatmap is not None else None
        if status is None or not status.has_pp():
            return False
    if settings.enable_all_beatmap_pp:
        return True
    status = beatmap.beatmap_status if beatmap is not None else None
    return status is not None and status.ranked()


async def _rebuild_best_score(session, user_id: int, beatmap_id: int, gamemode: GameMode) -> None:
    await session.execute(
        delete(BestScore).where(
            col(BestScore.user_id) == user_id,
            col(BestScore.beatmap_id) == beatmap_id,
            col(BestScore.gamemode) == gamemode,
        )
    )
    top = (
        await session.exec(
            select(Score)
            .where(
                col(Score.user_id) == user_id,
                col(Score.beatmap_id) == beatmap_id,
                col(Score.gamemode) == gamemode,
                col(Score.passed).is_(True),
                col(Score.ranked).is_(True),
                col(Score.pp) > 0,
            )
            .order_by(col(Score.pp).desc(), col(Score.id).desc())
            .limit(1)
        )
    ).first()
    if top is not None:
        session.add(
            BestScore(
                user_id=user_id,
                score_id=top.id,
                beatmap_id=beatmap_id,
                gamemode=gamemode,
                pp=top.pp,
                acc=top.accuracy,
            )
        )


async def _rebuild_total_score_best(session, user_id: int, beatmap_id: int, gamemode: GameMode) -> None:
    await session.execute(
        delete(TotalScoreBestScore).where(
            col(TotalScoreBestScore.user_id) == user_id,
            col(TotalScoreBestScore.beatmap_id) == beatmap_id,
            col(TotalScoreBestScore.gamemode) == gamemode,
        )
    )
    candidates = (
        await session.exec(
            select(Score)
            .where(
                col(Score.user_id) == user_id,
                col(Score.beatmap_id) == beatmap_id,
                col(Score.gamemode) == gamemode,
                col(Score.passed).is_(True),
                col(Score.ranked).is_(True),
            )
            .order_by(col(Score.total_score).desc(), col(Score.id).desc())
        )
    ).all()
    if not candidates:
        return

    # Keep highest total_score per mod-combination key (matches score.py behavior).
    seen_mods: set[str] = set()
    for s in candidates:
        saved_mods = mod_to_save(s.mods or [])
        key = ",".join(saved_mods)
        if key in seen_mods:
            continue
        seen_mods.add(key)
        session.add(
            TotalScoreBestScore(
                user_id=user_id,
                beatmap_id=beatmap_id,
                gamemode=gamemode,
                score_id=s.id,
                total_score=s.total_score,
                rank=s.rank,
                mods=saved_mods,
            )
        )


async def run(apply: bool) -> None:
    init_ranked_mods()
    await init_calculator()
    redis = get_redis()
    fetcher = await get_fetcher() if apply else None

    try:
        async with with_db() as session:
            # Bucket A: legit DA Extended Limits scores wrongly unranked since Dec 7 20:50 UTC
            dec7_da = (
                await session.exec(
                    select(Score).where(
                        col(Score.passed).is_(True),
                        col(Score.ranked).is_(False),
                        col(Score.ended_at) >= PATCH_CUTOFF,
                        text("mods LIKE '%\"DA\"%'"),
                    )
                )
            ).all()

            to_restore: list[Score] = []
            for s in dec7_da:
                bm = await session.get(Beatmap, s.beatmap_id)
                if _score_should_be_ranked(s, bm):
                    to_restore.append(s)

            # Bucket B: existing ranked=1 DA scores violating new bounds (AR < 0, CS/HP/OD/AR > 11, etc.)
            ranked_da = (
                await session.exec(
                    select(Score).where(
                        col(Score.passed).is_(True),
                        col(Score.ranked).is_(True),
                        text("mods LIKE '%\"DA\"%'"),
                    )
                )
            ).all()

            to_unrank: list[Score] = []
            unrank_ids: set[int] = set()
            for s in ranked_da:
                if not mods_can_get_pp(int(s.gamemode), s.mods or []):
                    to_unrank.append(s)
                    unrank_ids.add(s.id)

            # Bucket C: existing ranked=1 standard-family DF scores with effective final AR < 6
            ranked_df = (
                await session.exec(
                    select(Score).where(
                        col(Score.passed).is_(True),
                        col(Score.ranked).is_(True),
                        col(Score.pp) > 0,
                        text("mods LIKE '%\"DF\"%'"),
                    )
                )
            ).all()

            to_nerf_df: list[tuple[Score, float]] = []
            for s in ranked_df:
                if s.id in unrank_ids:
                    continue
                if s.gamemode.to_base_ruleset() != GameMode.OSU:
                    continue
                bm = await session.get(Beatmap, s.beatmap_id)
                base_ar = float(bm.ar if (bm is not None and bm.ar is not None) else 5.0)
                final_ar = effective_ar_with_mods(base_ar, s.mods or [])
                if final_ar < DEFLATE_LOW_AR_THRESHOLD:
                    to_nerf_df.append((s, final_ar))

            affected_user_modes: set[tuple[int, GameMode]] = set()
            affected_best_keys: set[tuple[int, int, GameMode]] = set()
            affected_lb_keys: set[tuple[int, int, GameMode]] = set()

            for s in to_restore:
                affected_user_modes.add((s.user_id, s.gamemode))
                affected_best_keys.add((s.user_id, s.beatmap_id, s.gamemode))
                affected_lb_keys.add((s.user_id, s.beatmap_id, s.gamemode))
            for s in to_unrank:
                affected_user_modes.add((s.user_id, s.gamemode))
                affected_best_keys.add((s.user_id, s.beatmap_id, s.gamemode))
                affected_lb_keys.add((s.user_id, s.beatmap_id, s.gamemode))
            for s, _ in to_nerf_df:
                affected_user_modes.add((s.user_id, s.gamemode))
                affected_best_keys.add((s.user_id, s.beatmap_id, s.gamemode))

            print("==== DA + Deflate Recalc Summary ====")
            print(f"Bucket A (restore legit DA ext_limits): {len(to_restore)} scores")
            print(f"Bucket B (unrank invalid DA / AR < 0) : {len(to_unrank)} scores")
            print(f"Bucket C (recalc DF with final AR < 6): {len(to_nerf_df)} scores")
            print(f"Affected (user, gamemode) pairs       : {len(affected_user_modes)}")
            print(f"Affected best_scores triples          : {len(affected_best_keys)}")
            print(f"Affected leaderboard triples          : {len(affected_lb_keys)}")

            if not apply:
                for s in to_restore[:8]:
                    print(f"  [RESTORE] score={s.id} user={s.user_id} mode={s.gamemode.name} mods={s.mods}")
                for s in sorted(to_unrank, key=lambda x: -float(x.pp or 0))[:8]:
                    print(f"  [UNRANK]  score={s.id} user={s.user_id} mode={s.gamemode.name} old_pp={s.pp:.2f}")
                for s, far in sorted(to_nerf_df, key=lambda x: -float(x[0].pp or 0))[:8]:
                    print(f"  [DF_NERF] score={s.id} user={s.user_id} mode={s.gamemode.name} final_ar={far:.2f} old_pp={s.pp:.2f}")
                print("(dry-run: nothing written; re-run with --apply)")
                return

            # 1. Unrank Bucket B
            for s in to_unrank:
                s.ranked = False
                s.pp = 0.0
                session.add(s)
            await session.commit()
            logger.info(f"Bucket B committed: unranked {len(to_unrank)} invalid DA scores")

            # 2. Restore Bucket A (calculate real PP via performance server)
            restored_ok = 0
            restored_err = 0
            for s in to_restore:
                s.ranked = True
                try:
                    new_pp, _ = await pre_fetch_and_calculate_pp(s, session, redis, fetcher)
                    s.pp = float(new_pp or 0.0)
                    restored_ok += 1
                except Exception as exc:
                    restored_err += 1
                    logger.warning(f"Failed to calc PP for restored score {s.id}: {exc}")
                    s.pp = 0.0
                session.add(s)
            await session.commit()
            logger.info(f"Bucket A committed: restored={restored_ok} errors={restored_err}")

            # 3. Recalculate Bucket C (DF with final AR < 6 -> 40% via calculate_pp)
            df_ok = 0
            df_err = 0
            for s, far in to_nerf_df:
                old_pp = float(s.pp or 0.0)
                try:
                    new_pp, _ = await pre_fetch_and_calculate_pp(s, session, redis, fetcher)
                    s.pp = float(new_pp or 0.0)
                    df_ok += 1
                    logger.info(
                        f"DF recalc score={s.id} user={s.user_id} final_ar={far:.2f}: {old_pp:.2f} -> {s.pp:.2f}"
                    )
                except Exception as exc:
                    df_err += 1
                    logger.warning(f"Failed DF recalc score {s.id}: {exc}")
                session.add(s)
            await session.commit()
            logger.info(f"Bucket C committed: df_ok={df_ok} df_err={df_err}")

            # 4. Rebuild BestScore and TotalScoreBestScore for all affected triples
            for uid, bid, gm in affected_best_keys:
                await _rebuild_best_score(session, uid, bid, gm)
            for uid, bid, gm in affected_lb_keys:
                await _rebuild_total_score_best(session, uid, bid, gm)
            await session.commit()
            logger.info(
                f"Rebuilt {len(affected_best_keys)} best_scores and {len(affected_lb_keys)} leaderboard triples"
            )

            # 5. Recompute UserStatistics (pp, hit_accuracy, ranked_score)
            for uid, gm in sorted(affected_user_modes, key=lambda x: (x[0], x[1].name)):
                stat = (
                    await session.exec(
                        select(UserStatistics).where(
                            col(UserStatistics.user_id) == uid,
                            col(UserStatistics.mode) == gm,
                        )
                    )
                ).first()
                if stat is None:
                    continue
                old_pp = float(stat.pp or 0.0)
                stat.pp, stat.hit_accuracy = await calculate_user_pp(session, uid, gm)
                ranked_total = (
                    await session.exec(
                        select(func.coalesce(func.sum(Score.total_score), 0))
                        .select_from(TotalScoreBestScore)
                        .join(Score, col(Score.id) == col(TotalScoreBestScore.score_id))
                        .where(
                            col(TotalScoreBestScore.user_id) == uid,
                            col(TotalScoreBestScore.gamemode) == gm,
                            col(Score.ranked).is_(True),
                            col(Score.passed).is_(True),
                        )
                    )
                ).first()
                stat.ranked_score = int(ranked_total or 0)
                session.add(stat)
                if abs(float(stat.pp or 0.0) - old_pp) >= 0.01:
                    print(f"  user {uid} ({gm.name}): {old_pp:.2f} -> {float(stat.pp or 0.0):.2f} pp")
            await session.commit()

        # 6. Invalidate Redis caches
        for pattern in ("user:*", "ranking:*"):
            deleted = 0
            async for key in redis.scan_iter(match=pattern, count=500):
                await redis.unlink(key)
                deleted += 1
            print(f"Redis invalidated {deleted} keys matching {pattern}")

        print("DONE")
    finally:
        if fetcher is not None and hasattr(fetcher, "close"):
            await fetcher.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    asyncio.run(run(apply=args.apply))
