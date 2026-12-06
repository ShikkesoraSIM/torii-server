from app.database.torii_sub_profile import ToriiSubProfile
from app.database.user import User

from fastapi import HTTPException
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession


async def resolve_master_user_id(db: AsyncSession, user_id: int) -> int:
    master = (await db.exec(select(ToriiSubProfile.master_user_id).where(
        ToriiSubProfile.profile_user_id == user_id
    ))).first()
    return int(master) if master is not None else user_id


async def social_sender(db: AsyncSession, actor: User) -> User:
    """Resolve attribution, never the authority for commands or gameplay."""
    master_id = await resolve_master_user_id(db, actor.id)
    if master_id == actor.id:
        return actor
    master = await db.get(User, master_id)
    if master is None or await master.is_restricted(db):
        raise HTTPException(403, "Account unavailable")
    return master
