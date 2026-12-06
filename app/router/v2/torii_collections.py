"""/api/v2/torii/collections - Native Torii Community Beatmap Collections API."""

from __future__ import annotations

import hashlib
import json
from typing import Annotated, Any

from app.achievements.torii_collections import award_collection_medals, get_family_user_ids
from app.config import settings
from app.database import Beatmap, Beatmapset, User
from app.database.torii_collections import (
    MAX_COLLECTION_ITEMS,
    PRESET_TAGS,
    ToriiCollection,
    ToriiCollectionDownload,
    ToriiCollectionItem,
    ToriiCollectionLike,
    VALID_RULESETS,
    compute_collection_stats,
    normalize_tags,
    sanitize_text,
)
from app.dependencies.database import Database, Redis
from app.dependencies.storage import StorageService as StorageServiceDep
from app.dependencies.user import get_current_user, get_optional_user
from app.log import logger
from app.service.profile_family import resolve_master_user_id, social_sender
from app.utils import utcnow
from fastapi import File, HTTPException, Query, Security, UploadFile
from pydantic import BaseModel, Field
from sqlalchemy import desc, or_
from sqlmodel import col, delete, func, select

from .router import router


class CollectionItemPayload(BaseModel):
    beatmap_id: int = 0
    beatmapset_id: int = 0
    md5_hash: str = ""
    artist: str = ""
    title: str = ""
    version: str = ""
    creator: str = ""
    stars: float = 0.0
    bpm: float = 0.0
    length_seconds: int = 0
    ruleset_id: int = 0


class CreateCollectionRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=120)
    description: str = Field(default="", max_length=500)
    ruleset: str | None = None
    tags: list[str] = Field(default_factory=list)
    banner_url: str | None = Field(default=None, max_length=512)
    items: list[CollectionItemPayload] = Field(default_factory=list)


class UpdateCollectionRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    description: str | None = Field(default=None, max_length=500)
    ruleset: str | None = None
    tags: list[str] | None = None
    banner_url: str | None = Field(default=None, max_length=512)
    items: list[CollectionItemPayload] | None = None


MAX_BANNER_BYTES = 4 * 1024 * 1024


def _detect_image_type(data: bytes) -> tuple[str, str] | None:
    if len(data) < 12:
        return None
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ("png", "image/png")
    if data[:3] == b"\xff\xd8\xff":
        return ("jpg", "image/jpeg")
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("webp", "image/webp")
    return None


def _sanitize_banner_url(raw: str | None, storage: StorageServiceDep | None = None) -> str:
    url = sanitize_text(raw, 512)
    if not url:
        return ""
    allowed_prefixes = (
        f"{str(settings.server_url).rstrip('/')}/file/collection_banners/",
        f"{str(settings.server_url).rstrip('/')}/api/v2/beatmapsets/",
        "https://api.toriinova.com/file/collection_banners/",
        "https://api.toriinova.com/api/v2/beatmapsets/",
        "/file/collection_banners/",
    )
    if any(url.startswith(p) for p in allowed_prefixes):
        return url
    if storage is not None:
        try:
            key = storage.get_file_name_by_url(url)
            if key and key.lstrip("/").startswith("collection_banners/"):
                return url
        except Exception:
            pass
    return ""


class ResolveHashesRequest(BaseModel):
    hashes: list[str] = Field(default_factory=list, max_length=500)


def _parse_json_list(raw: str | None, fallback: list[Any]) -> list[Any]:
    if not raw:
        return list(fallback)
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else list(fallback)
    except Exception:
        return list(fallback)


def _serialize_item(it: ToriiCollectionItem | dict[str, Any]) -> dict[str, Any]:
    if isinstance(it, dict):
        return {
            "beatmap_id": int(it.get("beatmap_id") or 0),
            "beatmapset_id": int(it.get("beatmapset_id") or 0),
            "md5_hash": str(it.get("md5_hash") or ""),
            "artist": str(it.get("artist") or ""),
            "title": str(it.get("title") or ""),
            "version": str(it.get("version") or ""),
            "creator": str(it.get("creator") or ""),
            "stars": float(it.get("stars") or 0.0),
            "bpm": float(it.get("bpm") or 0.0),
            "length_seconds": int(it.get("length_seconds") or 0),
            "ruleset_id": int(it.get("ruleset_id") or 0),
        }
    return {
        "beatmap_id": it.beatmap_id,
        "beatmapset_id": it.beatmapset_id,
        "md5_hash": it.md5_hash,
        "artist": it.artist,
        "title": it.title,
        "version": it.version,
        "creator": it.creator,
        "stars": it.stars,
        "bpm": it.bpm,
        "length_seconds": it.length_seconds,
        "ruleset_id": it.ruleset_id,
    }


def _serialize_collection(
    c: ToriiCollection,
    *,
    liked_by_me: bool = False,
    items: list[ToriiCollectionItem] | list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": c.id,
        "name": c.name,
        "description": c.description,
        "author_id": c.author_id,
        "author_username": c.author_username,
        "ruleset": c.ruleset,
        "tags": _parse_json_list(c.tags_json, []),
        "beatmap_count": c.beatmap_count,
        "beatmapset_count": c.beatmapset_count,
        "min_stars": c.min_stars,
        "max_stars": c.max_stars,
        "avg_stars": c.avg_stars,
        "min_bpm": c.min_bpm,
        "max_bpm": c.max_bpm,
        "avg_bpm": c.avg_bpm,
        "star_histogram": _parse_json_list(c.star_histogram_json, [0] * 10),
        "cover_set_ids": _parse_json_list(c.cover_set_ids_json, []),
        "banner_url": c.banner_url or "",
        "downloads": c.downloads,
        "likes_count": c.likes_count,
        "liked_by_me": liked_by_me,
        "is_featured": c.is_featured,
        "created_at": c.created_at.isoformat() if c.created_at else None,
        "updated_at": c.updated_at.isoformat() if c.updated_at else None,
    }
    if items is not None:
        out["items"] = [_serialize_item(it) for it in items]
    return out


async def _prepare_and_enrich_items(db: Database, raw_items: list[CollectionItemPayload]) -> list[dict[str, Any]]:
    """Deduplicate incoming items and enrich missing beatmap/set metadata from local MySQL tables."""
    if len(raw_items) > MAX_COLLECTION_ITEMS:
        raise HTTPException(status_code=400, detail=f"Collection exceeds maximum of {MAX_COLLECTION_ITEMS} beatmaps.")

    cleaned: list[dict[str, Any]] = []
    seen_keys: set[str] = set()
    missing_md5s: set[str] = set()
    missing_bids: set[int] = set()

    for item in raw_items:
        md5 = sanitize_text(item.md5_hash, 64).lower()
        bid = max(0, int(item.beatmap_id or 0))
        sid = max(0, int(item.beatmapset_id or 0))
        if not md5 and bid <= 0 and sid <= 0:
            continue

        dedup_key = f"m:{md5}" if md5 else (f"b:{bid}" if bid > 0 else f"s:{sid}:{item.version}")
        if dedup_key in seen_keys:
            continue
        seen_keys.add(dedup_key)

        entry = {
            "beatmap_id": bid,
            "beatmapset_id": sid,
            "md5_hash": md5,
            "artist": sanitize_text(item.artist, 160),
            "title": sanitize_text(item.title, 160),
            "version": sanitize_text(item.version, 128),
            "creator": sanitize_text(item.creator, 64),
            "stars": max(0.0, min(50.0, float(item.stars or 0.0))),
            "bpm": max(0.0, min(1000.0, float(item.bpm or 0.0))),
            "length_seconds": max(0, min(86400, int(item.length_seconds or 0))),
            "ruleset_id": max(0, min(3, int(item.ruleset_id or 0))),
        }

        if entry["beatmapset_id"] <= 0 or not entry["title"] or entry["stars"] <= 0.0:
            if md5:
                missing_md5s.add(md5)
            elif bid > 0:
                missing_bids.add(bid)

        cleaned.append(entry)

    # Batch enrich from local beatmap / beatmapset tables so collection.db uploads get full metadata!
    by_md5: dict[str, tuple[Beatmap, Beatmapset | None]] = {}
    by_bid: dict[int, tuple[Beatmap, Beatmapset | None]] = {}

    if missing_md5s:
        md5_list = list(missing_md5s)
        for chunk_start in range(0, len(md5_list), 250):
            chunk = md5_list[chunk_start : chunk_start + 250]
            rows = (
                await db.exec(
                    select(Beatmap, Beatmapset)
                    .outerjoin(Beatmapset, Beatmap.beatmapset_id == Beatmapset.id)
                    .where(col(Beatmap.checksum).in_(chunk))
                )
            ).all()
            for bm, bms in rows:
                if bm.checksum:
                    by_md5[bm.checksum.lower()] = (bm, bms)

    if missing_bids:
        bid_list = list(missing_bids)
        for chunk_start in range(0, len(bid_list), 250):
            chunk = bid_list[chunk_start : chunk_start + 250]
            rows = (
                await db.exec(
                    select(Beatmap, Beatmapset)
                    .outerjoin(Beatmapset, Beatmap.beatmapset_id == Beatmapset.id)
                    .where(col(Beatmap.id).in_(chunk))
                )
            ).all()
            for bm, bms in rows:
                by_bid[bm.id] = (bm, bms)

    for entry in cleaned:
        hit = by_md5.get(entry["md5_hash"]) if entry["md5_hash"] else None
        if hit is None and entry["beatmap_id"] > 0:
            hit = by_bid.get(entry["beatmap_id"])
        if hit is None:
            continue
        bm, bms = hit
        if entry["beatmap_id"] <= 0:
            entry["beatmap_id"] = bm.id
        if entry["beatmapset_id"] <= 0:
            entry["beatmapset_id"] = bm.beatmapset_id
        if not entry["md5_hash"] and bm.checksum:
            entry["md5_hash"] = bm.checksum.lower()
        if not entry["version"] and bm.version:
            entry["version"] = sanitize_text(bm.version, 128)
        if entry["stars"] <= 0.0 and bm.difficulty_rating:
            entry["stars"] = round(float(bm.difficulty_rating), 2)
        if entry["bpm"] <= 0.0 and bm.bpm:
            entry["bpm"] = round(float(bm.bpm), 1)
        if entry["length_seconds"] <= 0 and bm.total_length:
            entry["length_seconds"] = int(bm.total_length)
        if entry["ruleset_id"] == 0 and getattr(bm, "mode_int", None) is not None:
            entry["ruleset_id"] = int(bm.mode_int)
        if bms is not None:
            if not entry["artist"] and bms.artist:
                entry["artist"] = sanitize_text(bms.artist, 160)
            if not entry["title"] and bms.title:
                entry["title"] = sanitize_text(bms.title, 160)
            if not entry["creator"] and bms.creator:
                entry["creator"] = sanitize_text(bms.creator, 64)

    return cleaned


def _is_admin(user: User) -> bool:
    return bool(getattr(user, "is_admin", False) or getattr(user, "priv", 0) & 1)


@router.get(
    "/torii/collections",
    tags=["Torii"],
    name="List Torii Collections",
)
async def list_torii_collections(
    db: Database,
    current_user: Annotated[User | None, Security(get_optional_user, scopes=["public"])],
    q: str | None = Query(default=None, max_length=80),
    ruleset: str | None = Query(default=None),
    tag: str | None = Query(default=None, max_length=24),
    min_sr: float | None = Query(default=None, ge=0.0, le=30.0),
    max_sr: float | None = Query(default=None, ge=0.0, le=30.0),
    sort: str = Query(default="popular"),
    author_id: int | None = Query(default=None),
    mine: bool = Query(default=False),
    page: int = Query(default=1, ge=1, le=200),
    limit: int = Query(default=24, ge=1, le=50),
) -> dict[str, Any]:
    stmt = select(ToriiCollection)
    count_stmt = select(func.count()).select_from(ToriiCollection)
    filters: list[Any] = []

    if mine:
        if current_user is None:
            return {"collections": [], "total": 0, "page": page, "limit": limit, "preset_tags": list(PRESET_TAGS)}
        _, family_ids = await get_family_user_ids(db, current_user.id)
        filters.append(col(ToriiCollection.author_id).in_(family_ids))
    elif author_id is not None:
        _, author_family_ids = await get_family_user_ids(db, author_id)
        filters.append(col(ToriiCollection.author_id).in_(author_family_ids))

    if q and q.strip():
        needle = f"%{q.strip()}%"
        filters.append(
            or_(
                col(ToriiCollection.name).ilike(needle),
                col(ToriiCollection.description).ilike(needle),
                col(ToriiCollection.author_username).ilike(needle),
                col(ToriiCollection.tags_json).ilike(needle),
            )
        )

    if ruleset and ruleset != "all" and ruleset in VALID_RULESETS:
        filters.append(ToriiCollection.ruleset == ruleset)

    if tag and tag.strip():
        clean_tag = tag.strip().lower()
        filters.append(col(ToriiCollection.tags_json).ilike(f'%"{clean_tag}"%'))

    if min_sr is not None:
        filters.append(ToriiCollection.max_stars >= min_sr)
    if max_sr is not None:
        filters.append(ToriiCollection.min_stars <= max_sr)

    for f in filters:
        stmt = stmt.where(f)
        count_stmt = count_stmt.where(f)

    if sort == "newest":
        stmt = stmt.order_by(desc(ToriiCollection.created_at), desc(ToriiCollection.id))
    elif sort == "downloads":
        stmt = stmt.order_by(desc(ToriiCollection.downloads), desc(ToriiCollection.likes_count), desc(ToriiCollection.id))
    elif sort == "likes":
        stmt = stmt.order_by(desc(ToriiCollection.likes_count), desc(ToriiCollection.downloads), desc(ToriiCollection.id))
    else:
        # Popular: featured first, then weighted likes + downloads + recency
        stmt = stmt.order_by(
            desc(ToriiCollection.is_featured),
            desc(ToriiCollection.likes_count * 3 + ToriiCollection.downloads),
            desc(ToriiCollection.created_at),
        )

    total = int((await db.exec(count_stmt)).one() or 0)
    offset = (page - 1) * limit
    rows = (await db.exec(stmt.offset(offset).limit(limit))).all()

    liked_ids: set[int] = set()
    if current_user is not None and rows:
        cids = [c.id for c in rows if c.id is not None]
        if cids:
            _, viewer_family_ids = await get_family_user_ids(db, current_user.id)
            like_rows = (
                await db.exec(
                    select(ToriiCollectionLike.collection_id).where(
                        col(ToriiCollectionLike.user_id).in_(viewer_family_ids),
                        col(ToriiCollectionLike.collection_id).in_(cids),
                    )
                )
            ).all()
            liked_ids = {int(cid) for cid in like_rows}

    return {
        "collections": [_serialize_collection(c, liked_by_me=(c.id in liked_ids)) for c in rows],
        "total": total,
        "page": page,
        "limit": limit,
        "preset_tags": list(PRESET_TAGS),
    }


@router.post(
    "/torii/collections/banner",
    tags=["Torii"],
    name="Upload Torii Collection Banner",
)
async def upload_torii_collection_banner(
    storage: StorageServiceDep,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
    file: UploadFile = File(...),
) -> dict[str, Any]:
    data = await file.read(MAX_BANNER_BYTES + 1)
    if not data:
        raise HTTPException(status_code=400, detail="Empty image upload.")
    if len(data) > MAX_BANNER_BYTES:
        raise HTTPException(status_code=413, detail="Banner image must be 4 MB or smaller.")

    detected = _detect_image_type(data)
    if detected is None:
        raise HTTPException(status_code=400, detail="Only PNG, JPEG, or WebP images are supported.")

    ext, content_type = detected
    digest = hashlib.sha256(data).hexdigest()[:16]
    rel_path = f"collection_banners/{current_user.id}_{digest}.{ext}"
    await storage.write_file(rel_path, data, content_type=content_type)
    banner_url = await storage.get_file_url(rel_path)
    return {"banner_url": banner_url}


@router.post(
    "/torii/collections/resolve-hashes",
    tags=["Torii"],
    name="Resolve Beatmap Metadata By MD5 Hashes",
)
async def resolve_torii_collection_hashes(
    payload: ResolveHashesRequest,
    db: Database,
    current_user: Annotated[User | None, Security(get_optional_user, scopes=["public"])],  # noqa: ARG001
) -> dict[str, Any]:
    clean_hashes: list[str] = []
    seen: set[str] = set()
    for raw in payload.hashes[:500]:
        h = sanitize_text(raw, 64).lower()
        if len(h) >= 16 and h not in seen:
            seen.add(h)
            clean_hashes.append(h)

    if not clean_hashes:
        return {"items": [], "resolved": 0, "requested": 0}

    resolved_items: list[dict[str, Any]] = []
    seen_out: set[str] = set()

    for chunk_start in range(0, len(clean_hashes), 250):
        chunk = clean_hashes[chunk_start : chunk_start + 250]
        rows = (
            await db.exec(
                select(Beatmap, Beatmapset)
                .outerjoin(Beatmapset, Beatmap.beatmapset_id == Beatmapset.id)
                .where(col(Beatmap.checksum).in_(chunk))
            )
        ).all()
        for bm, bms in rows:
            md5 = (bm.checksum or "").lower()
            if not md5 or md5 in seen_out:
                continue
            seen_out.add(md5)
            resolved_items.append(
                {
                    "beatmap_id": int(bm.id),
                    "beatmapset_id": int(bm.beatmapset_id or 0),
                    "md5_hash": md5,
                    "artist": sanitize_text(bms.artist, 160) if bms and bms.artist else "",
                    "title": sanitize_text(bms.title, 160) if bms and bms.title else "",
                    "version": sanitize_text(bm.version, 128) if bm.version else "",
                    "creator": sanitize_text(bms.creator, 64) if bms and bms.creator else "",
                    "stars": round(float(bm.difficulty_rating), 2) if bm.difficulty_rating else 0.0,
                    "bpm": round(float(bm.bpm), 1) if bm.bpm else 0.0,
                    "length_seconds": int(bm.total_length) if bm.total_length else 0,
                    "ruleset_id": int(getattr(bm, "mode_int", 0) or 0),
                }
            )

    return {
        "items": resolved_items,
        "resolved": len(resolved_items),
        "requested": len(clean_hashes),
    }


@router.get(
    "/torii/collections/{collection_id}",
    tags=["Torii"],
    name="Get Torii Collection Detail",
)
async def get_torii_collection_detail(
    collection_id: int,
    db: Database,
    current_user: Annotated[User | None, Security(get_optional_user, scopes=["public"])],
) -> dict[str, Any]:
    coll = (await db.exec(select(ToriiCollection).where(ToriiCollection.id == collection_id))).first()
    if coll is None:
        raise HTTPException(status_code=404, detail="Collection not found.")

    items = (
        await db.exec(
            select(ToriiCollectionItem)
            .where(ToriiCollectionItem.collection_id == collection_id)
            .order_by(ToriiCollectionItem.position, ToriiCollectionItem.id)
        )
    ).all()

    liked_by_me = False
    if current_user is not None:
        _, viewer_family_ids = await get_family_user_ids(db, current_user.id)
        like = (
            await db.exec(
                select(ToriiCollectionLike).where(
                    ToriiCollectionLike.collection_id == collection_id,
                    col(ToriiCollectionLike.user_id).in_(viewer_family_ids),
                )
            )
        ).first()
        liked_by_me = like is not None

    return _serialize_collection(coll, liked_by_me=liked_by_me, items=list(items))


@router.post(
    "/torii/collections",
    tags=["Torii"],
    name="Publish Torii Collection",
)
async def create_torii_collection(
    payload: CreateCollectionRequest,
    db: Database,
    redis: Redis,
    storage: StorageServiceDep,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
) -> dict[str, Any]:
    name = sanitize_text(payload.name, 120)
    if not name:
        raise HTTPException(status_code=400, detail="Collection name is required.")

    description = sanitize_text(payload.description, 500)
    tags = normalize_tags(payload.tags)
    enriched_items = await _prepare_and_enrich_items(db, payload.items)
    if not enriched_items:
        raise HTTPException(status_code=400, detail="Collection must contain at least one beatmap.")

    # Attribute every upload to the unified Main account (Main + sub-profiles count as one).
    actor_id = int(current_user.id)
    owner = await social_sender(db, current_user)
    owner_id = int(owner.id)
    owner_username = str(owner.username)

    stats = compute_collection_stats(enriched_items, explicit_ruleset=payload.ruleset)
    now = utcnow()

    coll = ToriiCollection(
        name=name,
        description=description,
        author_id=owner_id,
        author_username=owner_username,
        tags_json=json.dumps(tags),
        banner_url=_sanitize_banner_url(payload.banner_url, storage),
        created_at=now,
        updated_at=now,
        **stats,
    )
    db.add(coll)
    await db.flush()
    assert coll.id is not None

    for idx, entry in enumerate(enriched_items):
        row = ToriiCollectionItem(collection_id=coll.id, position=idx, **entry)
        db.add(row)

    await db.commit()
    await db.refresh(coll)
    # Materialize response BEFORE medal awarding (which commits separately) so no ORM attributes expire.
    response_payload = _serialize_collection(coll, liked_by_me=False, items=enriched_items)

    try:
        await award_collection_medals(db, redis, actor_id)
    except Exception as exc:
        logger.warning(f"Torii Collections medal check failed on upload for user {actor_id}: {exc}")

    return response_payload


@router.put(
    "/torii/collections/{collection_id}",
    tags=["Torii"],
    name="Update Torii Collection",
)
async def update_torii_collection(
    collection_id: int,
    payload: UpdateCollectionRequest,
    db: Database,
    storage: StorageServiceDep,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
) -> dict[str, Any]:
    coll = (await db.exec(select(ToriiCollection).where(ToriiCollection.id == collection_id))).first()
    if coll is None:
        raise HTTPException(status_code=404, detail="Collection not found.")
    _, actor_family_ids = await get_family_user_ids(db, current_user.id)
    if coll.author_id not in actor_family_ids and not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="Only the collection author can edit this collection.")

    if payload.name is not None:
        name = sanitize_text(payload.name, 120)
        if not name:
            raise HTTPException(status_code=400, detail="Collection name cannot be empty.")
        coll.name = name

    if payload.description is not None:
        coll.description = sanitize_text(payload.description, 500)

    if payload.tags is not None:
        coll.tags_json = json.dumps(normalize_tags(payload.tags))

    if payload.banner_url is not None:
        coll.banner_url = _sanitize_banner_url(payload.banner_url, storage)

    serialized_items: list[dict[str, Any]]
    if payload.items is not None:
        enriched_items = await _prepare_and_enrich_items(db, payload.items)
        if not enriched_items:
            raise HTTPException(status_code=400, detail="Collection must contain at least one beatmap.")

        await db.exec(delete(ToriiCollectionItem).where(ToriiCollectionItem.collection_id == collection_id))
        for idx, entry in enumerate(enriched_items):
            row = ToriiCollectionItem(collection_id=collection_id, position=idx, **entry)
            db.add(row)

        stats = compute_collection_stats(enriched_items, explicit_ruleset=payload.ruleset)
        for k, v in stats.items():
            setattr(coll, k, v)
        serialized_items = [_serialize_item(e) for e in enriched_items]
    else:
        existing_items = (
            await db.exec(
                select(ToriiCollectionItem)
                .where(ToriiCollectionItem.collection_id == collection_id)
                .order_by(ToriiCollectionItem.position, ToriiCollectionItem.id)
            )
        ).all()
        # Materialize plain dicts BEFORE commit() so async SQLAlchemy never hits MissingGreenlet on expired ORM rows.
        serialized_items = [_serialize_item(it) for it in existing_items]

    like_row = (
        await db.exec(
            select(ToriiCollectionLike.id).where(
                ToriiCollectionLike.collection_id == collection_id,
                col(ToriiCollectionLike.user_id).in_(actor_family_ids),
            )
        )
    ).first()
    liked_by_me = like_row is not None

    coll.updated_at = utcnow()
    db.add(coll)
    await db.commit()
    await db.refresh(coll)
    return _serialize_collection(coll, liked_by_me=liked_by_me, items=serialized_items)


@router.delete(
    "/torii/collections/{collection_id}",
    tags=["Torii"],
    name="Delete Torii Collection",
)
async def delete_torii_collection(
    collection_id: int,
    db: Database,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
) -> dict[str, Any]:
    coll = (await db.exec(select(ToriiCollection).where(ToriiCollection.id == collection_id))).first()
    if coll is None:
        raise HTTPException(status_code=404, detail="Collection not found.")
    _, actor_family_ids = await get_family_user_ids(db, current_user.id)
    if coll.author_id not in actor_family_ids and not _is_admin(current_user):
        raise HTTPException(status_code=403, detail="Only the collection author can delete this collection.")

    await db.exec(delete(ToriiCollectionDownload).where(ToriiCollectionDownload.collection_id == collection_id))
    await db.exec(delete(ToriiCollectionLike).where(ToriiCollectionLike.collection_id == collection_id))
    await db.exec(delete(ToriiCollectionItem).where(ToriiCollectionItem.collection_id == collection_id))
    await db.delete(coll)
    await db.commit()
    return {"deleted": True, "id": collection_id}


@router.post(
    "/torii/collections/{collection_id}/like",
    tags=["Torii"],
    name="Toggle Like on Torii Collection",
)
async def toggle_torii_collection_like(
    collection_id: int,
    db: Database,
    current_user: Annotated[User, Security(get_current_user, scopes=["public"])],
) -> dict[str, Any]:
    coll = (await db.exec(select(ToriiCollection).where(ToriiCollection.id == collection_id))).first()
    if coll is None:
        raise HTTPException(status_code=404, detail="Collection not found.")

    master_id, family_ids = await get_family_user_ids(db, current_user.id)
    existing = (
        await db.exec(
            select(ToriiCollectionLike).where(
                ToriiCollectionLike.collection_id == collection_id,
                col(ToriiCollectionLike.user_id).in_(family_ids),
            )
        )
    ).first()

    if existing is not None:
        await db.delete(existing)
        coll.likes_count = max(0, coll.likes_count - 1)
        liked = False
    else:
        db.add(ToriiCollectionLike(collection_id=collection_id, user_id=master_id))
        coll.likes_count += 1
        liked = True

    new_likes_count = int(coll.likes_count)
    db.add(coll)
    await db.commit()
    return {"id": collection_id, "liked": liked, "likes_count": new_likes_count}


@router.post(
    "/torii/collections/{collection_id}/download",
    tags=["Torii"],
    name="Record Torii Collection Download",
)
async def record_torii_collection_download(
    collection_id: int,
    db: Database,
    redis: Redis,
    current_user: Annotated[User | None, Security(get_optional_user, scopes=["public"])],
) -> dict[str, Any]:
    coll = (await db.exec(select(ToriiCollection).where(ToriiCollection.id == collection_id))).first()
    if coll is None:
        raise HTTPException(status_code=404, detail="Collection not found.")

    actor_id: int | None = int(current_user.id) if current_user is not None else None
    if actor_id is not None:
        master_id = await resolve_master_user_id(db, actor_id)
        existing_dl = (
            await db.exec(
                select(ToriiCollectionDownload.id).where(
                    ToriiCollectionDownload.collection_id == collection_id,
                    ToriiCollectionDownload.user_id == master_id,
                )
            )
        ).first()
        if existing_dl is None:
            db.add(ToriiCollectionDownload(collection_id=collection_id, user_id=master_id))

    coll.downloads += 1
    new_downloads = int(coll.downloads)
    db.add(coll)
    await db.commit()

    if actor_id is not None:
        try:
            await award_collection_medals(db, redis, actor_id)
        except Exception as exc:
            logger.warning(f"Torii Collections medal check failed on download for user {actor_id}: {exc}")

    return {"id": collection_id, "downloads": new_downloads}
