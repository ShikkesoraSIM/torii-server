"""Structured per-user anti-cheat telemetry profile, OTD plugin catalog, and Raw HID score telemetry.

Stores the latest parsed environment/OTD/driver/HID/integrity/AuthGuard/hardware
snapshot per user plus per-score dual-cursor Raw USB HID differential metrics.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from app.log import log
from app.utils import utcnow

from sqlalchemy import Column, DateTime, Float, Index, Text, text
from sqlalchemy.dialects.mysql import MEDIUMTEXT
from sqlmodel import JSON, BigInteger, Boolean, Field, Integer, SQLModel, VARCHAR

logger = log("AnticheatSchema")


class UserAnticheatProfile(SQLModel, table=True):
    __tablename__: str = "user_anticheat_profile"
    __table_args__ = (
        Index("idx_uap_risk_seen", "risk_level", "last_seen_at"),
        Index("idx_uap_review_risk", "review_status", "risk_level"),
        Index("idx_uap_last_seen", "last_seen_at"),
    )

    user_id: int = Field(
        sa_column=Column(BigInteger, primary_key=True),
    )
    platform: str | None = Field(default=None, sa_column=Column(VARCHAR(32), nullable=True))

    tablet_model: str | None = Field(default=None, sa_column=Column(VARCHAR(160), nullable=True))
    tablet_area: str | None = Field(default=None, sa_column=Column(VARCHAR(64), nullable=True))
    display_hz: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))
    audio_offset_ms: int | None = Field(default=None, sa_column=Column(Integer, nullable=True))

    # Active primary tablet/pointer driver (OpenTabletDriver, Hawku / Devocub, Wacom Tablet Driver, etc.)
    active_driver: str | None = Field(default=None, sa_column=Column(VARCHAR(64), nullable=True))
    otd_output_mode: str | None = Field(default=None, sa_column=Column(VARCHAR(64), nullable=True))
    otd_daemon_hash: str | None = Field(default=None, sa_column=Column(VARCHAR(64), nullable=True))
    otd_version: str | None = Field(default=None, sa_column=Column(VARCHAR(48), nullable=True))
    # "daemon_rpc" (live in-RAM OpenTabletDriver.Daemon RPC) | "settings_json" (disk fallback)
    otd_settings_source: str | None = Field(default=None, sa_column=Column(VARCHAR(24), nullable=True))

    # Active enabled filters read from OpenTabletDriver settings.json
    otd_filters: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Deep active filter settings & binary origin: [{"name", "full_path", "enable", "source", "plugin_dll", "plugin_hash", "settings": {...}}]
    otd_filter_details: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Installed OTD plugins: [{"name": str, "hash": str|None, "key": str}]
    otd_plugins: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Detected non-OTD drivers / input utilities: [{"id", "name", "process_name", "version", "binary_hash", "config_summary", "suspicious"}]
    detected_drivers: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Connected USB/RawInput HID pointer/tablet devices: [{"vid_pid", "vendor_name", "product_name", "device_kind", "usage_page", "usage", "is_virtual"}]
    hid_devices: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    # Admin toggle requesting full dual-cursor compressed THID traces on score submissions
    watch_raw_hid: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))

    # Managed runtime integrity signals from X-Torii-Env (integ=...)
    integrity_signals: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    # Native AuthGuard (g0v0.Network) attestation summary
    authguard_verified: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    authguard_signals: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    authguard_trap_flags: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    authguard_hook_classes: list[int] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    authguard_hw_slots: dict[str, str] = Field(default_factory=dict, sa_column=Column(JSON, nullable=False))

    # Multi-account / hardware correlation summary
    hw_evasion_score: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    hw_evasion_verdict: str = Field(default="clean", sa_column=Column(VARCHAR(32), nullable=False))
    correlated_user_ids: list[int] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    banned_peer_ids: list[int] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    # Missing-replay & local-replay anomaly telemetry
    no_replay_count: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    recovered_replay_count: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    local_missing_replay_count: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    no_replay_details: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    # Derived triage classification: clean | review | suspicious | critical
    risk_level: str = Field(default="clean", sa_column=Column(VARCHAR(24), nullable=False, index=True))
    risk_tags: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))

    # Admin review state: open | reviewed | watching
    review_status: str = Field(default="open", sa_column=Column(VARCHAR(24), nullable=False, index=True))
    review_note: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    reviewed_by: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    reviewed_at: datetime | None = Field(default=None, sa_column=Column(DateTime, nullable=True))

    raw_env: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    last_seen_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))


class OtdPluginCatalog(SQLModel, table=True):
    __tablename__: str = "otd_plugin_catalog"
    __table_args__ = (
        Index("idx_otd_cat_status", "status"),
    )

    id: int | None = Field(default=None, primary_key=True)
    # Stable key: "sha:<hex>" when DLL hash is present, otherwise "name:<lower>"
    plugin_key: str = Field(sa_column=Column(VARCHAR(128), nullable=False, unique=True, index=True))
    display_name: str = Field(sa_column=Column(VARCHAR(160), nullable=False))
    sha256_prefix: str | None = Field(default=None, sa_column=Column(VARCHAR(64), nullable=True))
    # approved | unknown | suspicious | banned
    status: str = Field(default="unknown", sa_column=Column(VARCHAR(24), nullable=False))
    notes: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    updated_by: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))


class OtdPluginSample(SQLModel, table=True):
    __tablename__: str = "otd_plugin_samples"

    sha256_prefix: str = Field(sa_column=Column(VARCHAR(16), primary_key=True))
    sha256_full: str = Field(sa_column=Column(VARCHAR(64), nullable=False, index=True))
    file_name: str = Field(sa_column=Column(VARCHAR(160), nullable=False))
    file_size: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    machine: str | None = Field(default=None, sa_column=Column(VARCHAR(32), nullable=True))
    uploaded_by_user_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    is_managed_dotnet: bool = Field(default=True, sa_column=Column(Boolean, nullable=False))
    assembly_name: str | None = Field(default=None, sa_column=Column(VARCHAR(160), nullable=True))
    assembly_version: str | None = Field(default=None, sa_column=Column(VARCHAR(64), nullable=True))
    threat_level: str = Field(default="clean", sa_column=Column(VARCHAR(24), nullable=False, index=True))
    pipeline_positions: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    plugin_classes: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    capability_flags: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    suspicious_imports: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    referenced_types: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    user_strings: list[str] = Field(default_factory=list, sa_column=Column(JSON, nullable=False))
    summary: str | None = Field(default=None, sa_column=Column(Text, nullable=True))
    decompiled_csharp: str | None = Field(default=None, sa_column=Column(MEDIUMTEXT, nullable=True))
    binary_zlib_b64: str | None = Field(default=None, sa_column=Column(MEDIUMTEXT, nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))


class ScoreRawHidTelemetry(SQLModel, table=True):
    __tablename__: str = "score_raw_hid_telemetry"
    __table_args__ = (
        Index("idx_srhid_user_created", "user_id", "created_at"),
    )

    score_id: int = Field(sa_column=Column(BigInteger, primary_key=True))
    user_id: int = Field(sa_column=Column(BigInteger, nullable=False, index=True))
    beatmap_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))

    has_tablet_correlation: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    primary_vid_pid: str | None = Field(default=None, sa_column=Column(VARCHAR(32), nullable=True))
    # "win32_hid" (kernel WM_INPUT) | "otd_rpc" (OpenTabletDriver.Daemon DeviceReport stream)
    raw_source: str | None = Field(default=None, sa_column=Column(VARCHAR(24), nullable=True))
    live_otd_filters: list[dict[str, Any]] = Field(default_factory=list, sa_column=Column(JSON, nullable=True))
    raw_sample_count: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    paired_sample_count: int = Field(default=0, sa_column=Column(Integer, nullable=False))

    estimated_latency_ms: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    affine_r2: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    affine_rms_px: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    max_deviation_px: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    target_pull_score: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    lateral_pull_score: float = Field(default=0.0, sa_column=Column(Float, nullable=False))

    synthetic_mouse_ratio: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    hit_window_synthetic_ratio: float = Field(default=0.0, sa_column=Column(Float, nullable=False))
    distinct_pointer_handles: int = Field(default=0, sa_column=Column(Integer, nullable=False))
    intermittent_synthetic: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))

    has_trace: bool = Field(default=False, sa_column=Column(Boolean, nullable=False))
    trace_b64: str | None = Field(default=None, sa_column=Column(MEDIUMTEXT, nullable=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))


async def ensure_phase2_anticheat_schema(engine) -> None:
    """Idempotently ensure Phase 2 columns and score_raw_hid_telemetry table exist in MySQL."""
    alter_specs = [
        ("active_driver", "VARCHAR(64) NULL"),
        ("otd_output_mode", "VARCHAR(64) NULL"),
        ("otd_daemon_hash", "VARCHAR(64) NULL"),
        ("otd_version", "VARCHAR(48) NULL"),
        ("otd_settings_source", "VARCHAR(24) NULL"),
        ("otd_filter_details", "JSON NULL"),
        ("detected_drivers", "JSON NULL"),
        ("hid_devices", "JSON NULL"),
        ("watch_raw_hid", "TINYINT(1) NOT NULL DEFAULT 0"),
        ("no_replay_count", "INT NOT NULL DEFAULT 0"),
        ("recovered_replay_count", "INT NOT NULL DEFAULT 0"),
        ("local_missing_replay_count", "INT NOT NULL DEFAULT 0"),
        ("no_replay_details", "JSON NULL"),
    ]
    try:
        async with engine.begin() as conn:
            res = await conn.execute(
                text(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'user_anticheat_profile'"
                )
            )
            existing_cols = {str(r[0]).lower() for r in res.fetchall()}

            for col_name, col_ddl in alter_specs:
                if col_name.lower() not in existing_cols:
                    try:
                        await conn.execute(
                            text(f"ALTER TABLE user_anticheat_profile ADD COLUMN {col_name} {col_ddl}")
                        )
                    except Exception as col_err:
                        logger.debug(f"Column {col_name} add skipped: {col_err}")

            # Backfill NULL JSON defaults if newly added
            for json_col in ("otd_filter_details", "detected_drivers", "hid_devices", "no_replay_details"):
                if json_col not in existing_cols:
                    try:
                        await conn.execute(
                            text(f"UPDATE user_anticheat_profile SET {json_col} = JSON_ARRAY() WHERE {json_col} IS NULL")
                        )
                    except Exception:
                        pass

            await conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS score_raw_hid_telemetry (
                        score_id BIGINT NOT NULL PRIMARY KEY,
                        user_id BIGINT NOT NULL,
                        beatmap_id BIGINT NULL,
                        has_tablet_correlation TINYINT(1) NOT NULL DEFAULT 0,
                        primary_vid_pid VARCHAR(32) NULL,
                        raw_sample_count INT NOT NULL DEFAULT 0,
                        paired_sample_count INT NOT NULL DEFAULT 0,
                        estimated_latency_ms DOUBLE NOT NULL DEFAULT 0,
                        affine_r2 DOUBLE NOT NULL DEFAULT 0,
                        affine_rms_px DOUBLE NOT NULL DEFAULT 0,
                        max_deviation_px DOUBLE NOT NULL DEFAULT 0,
                        target_pull_score DOUBLE NOT NULL DEFAULT 0,
                        lateral_pull_score DOUBLE NOT NULL DEFAULT 0,
                        synthetic_mouse_ratio DOUBLE NOT NULL DEFAULT 0,
                        hit_window_synthetic_ratio DOUBLE NOT NULL DEFAULT 0,
                        distinct_pointer_handles INT NOT NULL DEFAULT 0,
                        intermittent_synthetic TINYINT(1) NOT NULL DEFAULT 0,
                         has_trace TINYINT(1) NOT NULL DEFAULT 0,
                        trace_b64 MEDIUMTEXT NULL,
                        raw_source VARCHAR(24) NULL,
                        live_otd_filters JSON NULL,
                        created_at DATETIME NOT NULL,
                        INDEX idx_srhid_user_created (user_id, created_at)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
            )

            res_srhid = await conn.execute(
                text(
                    "SELECT COLUMN_NAME FROM INFORMATION_SCHEMA.COLUMNS "
                    "WHERE TABLE_SCHEMA = DATABASE() AND TABLE_NAME = 'score_raw_hid_telemetry'"
                )
            )
            srhid_cols = {str(r[0]).lower() for r in res_srhid.fetchall()}
            for s_col, s_ddl in (("raw_source", "VARCHAR(24) NULL"), ("live_otd_filters", "JSON NULL")):
                if s_col not in srhid_cols:
                    try:
                        await conn.execute(text(f"ALTER TABLE score_raw_hid_telemetry ADD COLUMN {s_col} {s_ddl}"))
                    except Exception:
                        pass

            await conn.execute(
                text(
                    """
                    CREATE TABLE IF NOT EXISTS otd_plugin_samples (
                        sha256_prefix VARCHAR(16) NOT NULL PRIMARY KEY,
                        sha256_full VARCHAR(64) NOT NULL,
                        file_name VARCHAR(160) NOT NULL,
                        file_size INT NOT NULL DEFAULT 0,
                        machine VARCHAR(32) NULL,
                        uploaded_by_user_id BIGINT NULL,
                        is_managed_dotnet TINYINT(1) NOT NULL DEFAULT 1,
                        assembly_name VARCHAR(160) NULL,
                        assembly_version VARCHAR(64) NULL,
                        threat_level VARCHAR(24) NOT NULL DEFAULT 'clean',
                        pipeline_positions JSON NOT NULL,
                        plugin_classes JSON NOT NULL,
                        capability_flags JSON NOT NULL,
                        suspicious_imports JSON NOT NULL,
                        referenced_types JSON NOT NULL,
                        user_strings JSON NOT NULL,
                        summary TEXT NULL,
                        decompiled_csharp MEDIUMTEXT NULL,
                        binary_zlib_b64 MEDIUMTEXT NULL,
                        created_at DATETIME NOT NULL,
                        updated_at DATETIME NOT NULL,
                        INDEX idx_ops_sha_full (sha256_full),
                        INDEX idx_ops_threat (threat_level)
                    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci
                    """
                )
            )
    except Exception as exc:
        logger.warning(f"ensure_phase2_anticheat_schema warning: {exc}")
