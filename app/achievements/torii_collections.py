"""Torii-original community collection medals (unified across Main + sub-profiles).

- ID 137 "Curator's Debut": Publish your first Torii Collection (counted on unified Main account).
- ID 138 "Grand Archivist": Publish at least 15 collections and download at least 30 distinct collections
  across your unified Main account (Main + any sub-profiles count together as one account, and medals
  are always granted to the Main account).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from app.config import settings
from app.database.achievement import UserAchievement
from app.database.events import Event, EventType
from app.database.torii_collections import ToriiCollection, ToriiCollectionDownload
from app.database.torii_sub_profile import ToriiSubProfile
from app.models.achievement import Achievement, Medals
from app.models.notification import UserAchievementUnlock
from app.models.score import GameMode
from app.models.torii_points import POINTS_MEDAL, PointReason
from app.service.points_service import award as award_points
from app.service.profile_family import resolve_master_user_id
from app.utils import utcnow

from redis.asyncio import Redis
from sqlalchemy import func
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

if TYPE_CHECKING:
    from app.database import Beatmap, Score

FIRST_UPLOAD_THRESHOLD = 1
ARCHIVIST_UPLOAD_THRESHOLD = 15
ARCHIVIST_DOWNLOAD_THRESHOLD = 30
COLLECTION_MEDALS_ENABLED = True

_WEB_BASE = str(settings.web_url).rstrip("/")

MEDAL_FIRST_COLLECTION = Achievement(
    id=137,
    name="Curator's Debut",
    desc="Your first shelf is open to the world.",
    assets_id="torii-collection-first",
    medal_url=f"{_WEB_BASE}/image/achievement_images/torii-collection-first.png",
    medal_url2x=f"{_WEB_BASE}/image/achievement_images/torii-collection-first@2x.png",
)

MEDAL_GRAND_ARCHIVIST = Achievement(
    id=138,
    name="Grand Archivist",
    desc="Collecting, collectionism... collectionate? You might have a problem.",
    assets_id="torii-secret-collection-archivist",
    medal_url=f"{_WEB_BASE}/image/achievement_images/torii-secret-collection-archivist.png",
    medal_url2x=f"{_WEB_BASE}/image/achievement_images/torii-secret-collection-archivist@2x.png",
)


async def _never_from_score(session: AsyncSession, score: Score, beatmap: Beatmap) -> bool:  # noqa: ARG001
    # Event-driven medals awarded by Torii Collections endpoints, never by gameplay scores.
    return False


MEDALS: Medals = (
    {
        MEDAL_FIRST_COLLECTION: _never_from_score,
        MEDAL_GRAND_ARCHIVIST: _never_from_score,
    }
    if COLLECTION_MEDALS_ENABLED
    else {}
)


async def get_family_user_ids(session: AsyncSession, user_id: int) -> tuple[int, list[int]]:
    """Return (master_user_id, [master_user_id, *sub_profile_user_ids]) for unified account counting."""
    master_id = await resolve_master_user_id(session, user_id)
    sub_ids = (
        await session.exec(
            select(ToriiSubProfile.profile_user_id).where(ToriiSubProfile.master_user_id == master_id)
        )
    ).all()
    family = [master_id]
    for sid in sub_ids:
        sid_int = int(sid)
        if sid_int != master_id:
            family.append(sid_int)
    return master_id, family


async def award_collection_medals(
    session: AsyncSession,
    redis: Redis,
    actor_id: int,
) -> list[Achievement]:
    """Check and award Torii Collection medals on the unified Main account.

    Always persists UserAchievement, Event, and Torii Points on the Main account (master_user_id).
    Takes plain actor_id: int and never reads ORM attributes after commit() to stay 100% async-safe.
    """
    if not COLLECTION_MEDALS_ENABLED:
        return []

    from app.database.user import User

    master_id, family_ids = await get_family_user_ids(session, actor_id)
    master = await session.get(User, master_id)
    if master is None:
        return []
    master_username = str(master.username)
    target_ids = (MEDAL_FIRST_COLLECTION.id, MEDAL_GRAND_ARCHIVIST.id)

    owned = set(
        (
            await session.exec(
                select(UserAchievement.achievement_id).where(
                    UserAchievement.user_id == master_id,
                    col(UserAchievement.achievement_id).in_(target_ids),
                )
            )
        ).all()
    )

    if MEDAL_FIRST_COLLECTION.id in owned and MEDAL_GRAND_ARCHIVIST.id in owned:
        return []

    uploaded_count = int(
        (
            await session.exec(
                select(func.count(col(ToriiCollection.id))).where(col(ToriiCollection.author_id).in_(family_ids))
            )
        ).one()
        or 0
    )

    newly_unlocked: list[Achievement] = []

    if MEDAL_FIRST_COLLECTION.id not in owned and uploaded_count >= FIRST_UPLOAD_THRESHOLD:
        newly_unlocked.append(MEDAL_FIRST_COLLECTION)

    if MEDAL_GRAND_ARCHIVIST.id not in owned and uploaded_count >= ARCHIVIST_UPLOAD_THRESHOLD:
        downloaded_count = int(
            (
                await session.exec(
                    select(func.count(func.distinct(ToriiCollectionDownload.collection_id))).where(
                        col(ToriiCollectionDownload.user_id).in_(family_ids)
                    )
                )
            ).one()
            or 0
        )
        if downloaded_count >= ARCHIVIST_DOWNLOAD_THRESHOLD:
            newly_unlocked.append(MEDAL_GRAND_ARCHIVIST)

    if not newly_unlocked:
        return []

    now = utcnow()
    profile_url = settings.web_url + "users/" + str(master_id)

    for medal in newly_unlocked:
        session.add(
            UserAchievement(
                achievement_id=medal.id,
                user_id=master_id,
                achieved_at=now,
            )
        )
        session.add(
            Event(
                created_at=now,
                type=EventType.ACHIEVEMENT,
                user_id=master_id,
                event_payload={
                    "achievement": {"slug": medal.assets_id, "name": medal.name},
                    "user": {
                        "username": master_username,
                        "url": profile_url,
                    },
                },
            )
        )
        await award_points(
            session,
            master_id,
            POINTS_MEDAL,
            PointReason.MEDAL,
            ref=str(medal.id),
            idempotency_key=f"medal:{master_id}:{medal.id}",
        )

    await session.commit()

    # Notify live client(s) so the in-game medal unlock splash plays immediately.
    notify_user_ids = {master_id, actor_id}
    for medal in newly_unlocked:
        for uid in notify_user_ids:
            await redis.publish(
                "chat:notification",
                UserAchievementUnlock.init(medal, uid, GameMode.OSU).model_dump_json(),
            )

    return newly_unlocked
