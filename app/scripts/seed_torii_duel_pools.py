"""Idempotent seeder for Torii 1v1 Tournament Duels mappools (MySQL + Redis cache bust).

Usage (inside g0v0-server container):
    uv run python -m app.scripts.seed_torii_duel_pools
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path

from app.database.torii_duels import ToriiDuelMatch, ToriiDuelPool, ToriiDuelPoolSlot
from app.dependencies.database import engine, redis_client
from app.router.v2.torii_duels import POOLS_CACHE_KEY
from sqlmodel import SQLModel, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

SEED_PATH = Path(__file__).resolve().parent / "torii_duel_pools_seed.json"


async def ensure_tables() -> None:
    tables = [
        ToriiDuelPool.__table__,  # type: ignore[attr-defined]
        ToriiDuelPoolSlot.__table__,  # type: ignore[attr-defined]
        ToriiDuelMatch.__table__,  # type: ignore[attr-defined]
    ]
    async with engine.begin() as conn:
        await conn.run_sync(lambda sync_conn: SQLModel.metadata.create_all(sync_conn, tables=tables))


async def seed_pools() -> None:
    await ensure_tables()

    if not SEED_PATH.exists():
        raise FileNotFoundError(f"Seed file missing: {SEED_PATH}")

    data = json.loads(SEED_PATH.read_text(encoding="utf-8"))
    pools_data = data.get("pools") or []
    total_pools = 0
    total_slots = 0

    async with AsyncSession(engine) as session:
        for p in pools_data:
            pkey = str(p["pool_key"]).strip()
            existing = (
                await session.exec(select(ToriiDuelPool).where(ToriiDuelPool.pool_key == pkey))
            ).first()

            if existing is None:
                pool_row = ToriiDuelPool(
                    pool_key=pkey,
                    name=str(p["name"])[:160],
                    event=str(p.get("event", ""))[:140],
                    stage=str(p.get("stage", ""))[:80],
                    rating=int(p.get("rating", 1500)),
                    min_stars=float(p.get("min_stars", 0.0)),
                    max_stars=float(p.get("max_stars", 0.0)),
                    avg_stars=float(p.get("avg_stars", 0.0)),
                    cover_url=str(p.get("cover_url", ""))[:512],
                    sort_order=int(p.get("sort_order", 100)),
                    is_active=True,
                )
                session.add(pool_row)
                await session.flush()
                pool_id = int(pool_row.id or 0)
            else:
                existing.name = str(p["name"])[:160]
                existing.event = str(p.get("event", ""))[:140]
                existing.stage = str(p.get("stage", ""))[:80]
                existing.rating = int(p.get("rating", 1500))
                existing.min_stars = float(p.get("min_stars", 0.0))
                existing.max_stars = float(p.get("max_stars", 0.0))
                existing.avg_stars = float(p.get("avg_stars", 0.0))
                existing.cover_url = str(p.get("cover_url", ""))[:512]
                existing.sort_order = int(p.get("sort_order", 100))
                existing.is_active = True
                session.add(existing)
                await session.flush()
                pool_id = int(existing.id or 0)
                await session.exec(delete(ToriiDuelPoolSlot).where(ToriiDuelPoolSlot.pool_id == pool_id))  # type: ignore[arg-type]

            slots = p.get("slots") or []
            for idx, s in enumerate(slots):
                slot_row = ToriiDuelPoolSlot(
                    pool_id=pool_id,
                    slot_code=str(s["slot_code"])[:16],
                    mod_bucket=str(s["mod_bucket"])[:8],
                    slot_order=int(s.get("slot_order", idx)),
                    beatmap_id=int(s.get("beatmap_id", 0)),
                    beatmapset_id=int(s.get("beatmapset_id", 0)),
                    md5_hash=str(s.get("md5_hash", ""))[:64],
                    artist=str(s.get("artist", ""))[:180],
                    title=str(s.get("title", ""))[:180],
                    version=str(s.get("version", ""))[:160],
                    mapper=str(s.get("mapper", ""))[:120],
                    stars=float(s.get("stars", 0.0)),
                    bpm=float(s.get("bpm", 0.0)),
                    length_seconds=int(s.get("length_seconds", 0)),
                    cs=float(s.get("cs", 4.0)),
                    ar=float(s.get("ar", 9.0)),
                    od=float(s.get("od", 8.5)),
                    hp=float(s.get("hp", 5.0)),
                    strain_json=s.get("strain_json") or None,
                    mod_stats_json=s.get("mod_stats_json") or None,
                )
                session.add(slot_row)
                total_slots += 1
            total_pools += 1

        await session.commit()

    try:
        await redis_client.delete(POOLS_CACHE_KEY)
    except Exception:
        pass

    print(f"[seed_torii_duel_pools] Seeded {total_pools} pools and {total_slots} slots successfully.")


if __name__ == "__main__":
    asyncio.run(seed_pools())
