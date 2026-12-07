"""Database models for Torii 1v1 Tournament Duels (mappools, slots, and completed match history)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.utils import utcnow

from sqlalchemy import JSON, BigInteger, Column, DateTime, Float, ForeignKey, Index, Integer, String, Text
from sqlmodel import Field, SQLModel


class ToriiDuelPool(SQLModel, table=True):
    __tablename__: str = "torii_duel_pools"
    __table_args__ = (
        Index("ix_torii_duel_pools_active_order", "is_active", "sort_order"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True, autoincrement=True))
    pool_key: str = Field(sa_column=Column(String(64), nullable=False, unique=True, index=True))
    name: str = Field(sa_column=Column(String(160), nullable=False))
    event: str = Field(default="", sa_column=Column(String(140), nullable=False, server_default=""))
    stage: str = Field(default="", sa_column=Column(String(80), nullable=False, server_default=""))
    rating: int = Field(default=1500, sa_column=Column(Integer, nullable=False, server_default="1500"))
    min_stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    max_stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    avg_stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    cover_url: str = Field(default="", sa_column=Column(String(512), nullable=False, server_default=""))
    sort_order: int = Field(default=100, sa_column=Column(Integer, nullable=False, server_default="100"))
    is_active: bool = Field(default=True, nullable=False)
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=False), nullable=False, default=utcnow),
    )


class ToriiDuelPoolSlot(SQLModel, table=True):
    __tablename__: str = "torii_duel_pool_slots"
    __table_args__ = (
        Index("ix_torii_duel_pool_slots_pool_order", "pool_id", "slot_order"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True, autoincrement=True))
    pool_id: int = Field(
        sa_column=Column(Integer, ForeignKey("torii_duel_pools.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    slot_code: str = Field(sa_column=Column(String(16), nullable=False))
    mod_bucket: str = Field(sa_column=Column(String(8), nullable=False))
    slot_order: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    beatmap_id: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    beatmapset_id: int = Field(default=0, sa_column=Column(BigInteger, nullable=False, server_default="0"))
    md5_hash: str = Field(default="", sa_column=Column(String(64), nullable=False, server_default=""))
    artist: str = Field(default="", sa_column=Column(String(180), nullable=False, server_default=""))
    title: str = Field(default="", sa_column=Column(String(180), nullable=False, server_default=""))
    version: str = Field(default="", sa_column=Column(String(160), nullable=False, server_default=""))
    mapper: str = Field(default="", sa_column=Column(String(120), nullable=False, server_default=""))
    stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    bpm: float = Field(default=0.0, sa_column=Column(Float, nullable=False, server_default="0"))
    length_seconds: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    cs: float = Field(default=4.0, sa_column=Column(Float, nullable=False, server_default="4"))
    ar: float = Field(default=9.0, sa_column=Column(Float, nullable=False, server_default="9"))
    od: float = Field(default=8.5, sa_column=Column(Float, nullable=False, server_default="8.5"))
    hp: float = Field(default=5.0, sa_column=Column(Float, nullable=False, server_default="5"))
    strain_json: list[float] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    mod_stats_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))


class ToriiDuelMatch(SQLModel, table=True):
    __tablename__: str = "torii_duel_matches"
    __table_args__ = (
        Index("ix_torii_duel_matches_red_created", "red_user_id", "created_at"),
        Index("ix_torii_duel_matches_blue_created", "blue_user_id", "created_at"),
    )

    id: int | None = Field(default=None, sa_column=Column(Integer, primary_key=True, autoincrement=True))
    room_code: str = Field(sa_column=Column(String(16), nullable=False, index=True))
    pool_key: str = Field(default="", sa_column=Column(String(64), nullable=False, server_default=""))
    pool_name: str = Field(default="", sa_column=Column(String(160), nullable=False, server_default=""))
    format_ft: int = Field(default=4, sa_column=Column(Integer, nullable=False, server_default="4"))
    red_user_id: int = Field(sa_column=Column(BigInteger, nullable=False, index=True))
    blue_user_id: int = Field(sa_column=Column(BigInteger, nullable=False, index=True))
    red_username: str = Field(default="", sa_column=Column(String(64), nullable=False, server_default=""))
    blue_username: str = Field(default="", sa_column=Column(String(64), nullable=False, server_default=""))
    red_score: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    blue_score: int = Field(default=0, sa_column=Column(Integer, nullable=False, server_default="0"))
    winner_user_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    status: str = Field(default="completed", sa_column=Column(String(24), nullable=False, server_default="completed"))
    summary_json: dict[str, Any] | None = Field(default=None, sa_column=Column(JSON, nullable=True))
    created_at: datetime = Field(
        default_factory=utcnow,
        sa_column=Column(DateTime(timezone=False), nullable=False, default=utcnow),
    )
    completed_at: datetime | None = Field(default=None, sa_column=Column(DateTime(timezone=False), nullable=True))
