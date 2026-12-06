"""Torii Collections (torii_collections, torii_collection_items, torii_collection_likes).

Community beatmap collections hosted natively on Torii. Players can browse, search,
publish from their local collections, import/export .osdb files, like, and download
missing beatmapsets through Torii's mirrors in one click.
"""

from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any

from app.utils import utcnow
from sqlalchemy import Boolean, Float, Index, Text, UniqueConstraint
from sqlmodel import BigInteger, Column, DateTime, Field, ForeignKey, Integer, SQLModel, String

VALID_RULESETS = frozenset({"osu", "taiko", "fruits", "mania", "mixed"})
PRESET_TAGS = (
    "streams",
    "aim",
    "jumps",
    "tech",
    "speed",
    "reading",
    "farm",
    "warmup",
    "tournament",
    "stamina",
    "fingercontrol",
    "alt",
    "precision",
    "dt",
    "hr",
    "hd",
    "nm",
    "marathon",
    "chill",
    "beginner",
)

_CONTROL_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
_TAG_CLEAN_RE = re.compile(r"[^a-z0-9\-_+ ]+")

MAX_COLLECTION_ITEMS = 1500
MAX_TAGS = 6


def sanitize_text(value: str | None, max_len: int) -> str:
    if not value:
        return ""
    cleaned = _CONTROL_CHAR_RE.sub("", value).strip()
    if len(cleaned) > max_len:
        cleaned = cleaned[:max_len].rstrip()
    return cleaned


def normalize_tags(raw_tags: list[str] | None) -> list[str]:
    if not raw_tags:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_tags:
        tag = _TAG_CLEAN_RE.sub("", str(raw).strip().lower()).strip()
        if not tag or len(tag) > 24 or tag in seen:
            continue
        seen.add(tag)
        result.append(tag)
        if len(result) >= MAX_TAGS:
            break
    return result


def ruleset_name_from_id(ruleset_id: int) -> str:
    return {0: "osu", 1: "taiko", 2: "fruits", 3: "mania"}.get(ruleset_id, "osu")


def compute_collection_stats(items: list[dict[str, Any]], explicit_ruleset: str | None = None) -> dict[str, Any]:
    """Compute SR/BPM bounds, 10-bucket SR histogram, dominant ruleset, and cover set IDs."""
    stars_list: list[float] = []
    bpm_list: list[float] = []
    set_ids_ordered: list[int] = []
    seen_sets: set[int] = set()
    ruleset_counts: dict[str, int] = {}
    histogram = [0] * 10  # [0-1, 1-2, 2-3, ..., 8-9, 9+]

    for it in items:
        sr = float(it.get("stars") or 0.0)
        if sr > 0.0 and sr < 50.0:
            stars_list.append(sr)
            bucket = min(9, max(0, int(sr)))
            histogram[bucket] += 1

        bpm = float(it.get("bpm") or 0.0)
        if 20.0 <= bpm <= 1000.0:
            bpm_list.append(bpm)

        sid = int(it.get("beatmapset_id") or 0)
        if sid > 0 and sid not in seen_sets:
            seen_sets.add(sid)
            set_ids_ordered.append(sid)

        rname = ruleset_name_from_id(int(it.get("ruleset_id") or 0))
        ruleset_counts[rname] = ruleset_counts.get(rname, 0) + 1

    if explicit_ruleset and explicit_ruleset in VALID_RULESETS:
        ruleset = explicit_ruleset
    elif not ruleset_counts:
        ruleset = "osu"
    else:
        total = sum(ruleset_counts.values())
        dominant, dominant_count = max(ruleset_counts.items(), key=lambda kv: kv[1])
        ruleset = dominant if (dominant_count / max(1, total)) >= 0.75 else "mixed"

    min_sr = round(min(stars_list), 2) if stars_list else 0.0
    max_sr = round(max(stars_list), 2) if stars_list else 0.0
    avg_sr = round(sum(stars_list) / len(stars_list), 2) if stars_list else 0.0

    min_bpm = round(min(bpm_list), 1) if bpm_list else 0.0
    max_bpm = round(max(bpm_list), 1) if bpm_list else 0.0
    avg_bpm = round(sum(bpm_list) / len(bpm_list), 1) if bpm_list else 0.0

    return {
        "ruleset": ruleset,
        "beatmap_count": len(items),
        "beatmapset_count": len(seen_sets),
        "min_stars": min_sr,
        "max_stars": max_sr,
        "avg_stars": avg_sr,
        "min_bpm": min_bpm,
        "max_bpm": max_bpm,
        "avg_bpm": avg_bpm,
        "star_histogram_json": json.dumps(histogram),
        "cover_set_ids_json": json.dumps(set_ids_ordered[:4]),
    }


class ToriiCollection(SQLModel, table=True):
    __tablename__: str = "torii_collections"

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True, autoincrement=True))
    name: str = Field(sa_column=Column(String(120), nullable=False, index=True))
    description: str = Field(default="", sa_column=Column(String(500), nullable=False, default=""))

    author_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("lazer_users.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    author_username: str = Field(sa_column=Column(String(64), nullable=False, index=True))

    ruleset: str = Field(default="osu", sa_column=Column(String(16), nullable=False, index=True))
    tags_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))

    beatmap_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    beatmapset_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))

    min_stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    max_stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    avg_stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))

    min_bpm: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    max_bpm: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    avg_bpm: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))

    star_histogram_json: str = Field(default="[0,0,0,0,0,0,0,0,0,0]", sa_column=Column(Text, nullable=False))
    cover_set_ids_json: str = Field(default="[]", sa_column=Column(Text, nullable=False))
    banner_url: str = Field(default="", sa_column=Column(String(512), nullable=False, default=""))

    downloads: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0, index=True))
    likes_count: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0, index=True))
    is_featured: bool = Field(default=False, sa_column=Column(Boolean, nullable=False, default=False, index=True))

    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime(timezone=False), nullable=False, index=True))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime(timezone=False), nullable=False))


class ToriiCollectionItem(SQLModel, table=True):
    __tablename__: str = "torii_collection_items"
    __table_args__ = (
        Index("ix_torii_coll_items_coll_pos", "collection_id", "position"),
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True, autoincrement=True))
    collection_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("torii_collections.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    position: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))

    beatmap_id: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0, index=True))
    beatmapset_id: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0, index=True))
    md5_hash: str = Field(default="", sa_column=Column(String(64), nullable=False, default="", index=True))

    artist: str = Field(default="", sa_column=Column(String(160), nullable=False, default=""))
    title: str = Field(default="", sa_column=Column(String(160), nullable=False, default=""))
    version: str = Field(default="", sa_column=Column(String(128), nullable=False, default=""))
    creator: str = Field(default="", sa_column=Column(String(64), nullable=False, default=""))

    stars: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    bpm: float = Field(default=0.0, sa_column=Column(Float, nullable=False, default=0.0))
    length_seconds: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))
    ruleset_id: int = Field(default=0, sa_column=Column(Integer, nullable=False, default=0))


class ToriiCollectionLike(SQLModel, table=True):
    __tablename__: str = "torii_collection_likes"
    __table_args__ = (
        UniqueConstraint("collection_id", "user_id", name="uq_torii_collection_like"),
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True, autoincrement=True))
    collection_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("torii_collections.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    user_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("lazer_users.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime(timezone=False), nullable=False))


class ToriiCollectionDownload(SQLModel, table=True):
    __tablename__: str = "torii_collection_downloads"
    __table_args__ = (
        UniqueConstraint("collection_id", "user_id", name="uq_torii_collection_download"),
    )

    id: int | None = Field(default=None, sa_column=Column(BigInteger, primary_key=True, autoincrement=True))
    collection_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("torii_collections.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    user_id: int = Field(
        sa_column=Column(BigInteger, ForeignKey("lazer_users.id", ondelete="CASCADE"), nullable=False, index=True)
    )
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime(timezone=False), nullable=False))
