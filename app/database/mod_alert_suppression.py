from __future__ import annotations

from datetime import datetime

from app.utils import utcnow

from sqlalchemy import Column, DateTime, text
from sqlmodel import BigInteger, Field, SQLModel, VARCHAR


class ModAlertSuppression(SQLModel, table=True):
    __tablename__: str = "mod_alert_suppressions"

    id: int | None = Field(default=None, primary_key=True)
    rule_key: str = Field(sa_column=Column(VARCHAR(191), nullable=False, unique=True, index=True))
    kind: str = Field(sa_column=Column(VARCHAR(64), nullable=False, index=True))
    # "mute_ping" | "pause" | "block"
    mode: str = Field(sa_column=Column(VARCHAR(32), nullable=False, index=True))

    user_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True, index=True))
    peer_user_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True, index=True))
    label: str = Field(default="", sa_column=Column(VARCHAR(255), nullable=False))

    added_by_discord_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True))
    source_alert_id: int | None = Field(default=None, sa_column=Column(BigInteger, nullable=True, index=True))

    expires_at: datetime | None = Field(default=None, sa_column=Column(DateTime, nullable=True, index=True))
    created_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))
    updated_at: datetime = Field(default_factory=utcnow, sa_column=Column(DateTime, nullable=False))


async def ensure_mod_alert_suppression_schema(engine) -> None:
    ddl = """
    CREATE TABLE IF NOT EXISTS mod_alert_suppressions (
        id INT AUTO_INCREMENT PRIMARY KEY,
        rule_key VARCHAR(191) NOT NULL,
        kind VARCHAR(64) NOT NULL,
        mode VARCHAR(32) NOT NULL,
        user_id BIGINT NULL,
        peer_user_id BIGINT NULL,
        label VARCHAR(255) NOT NULL DEFAULT '',
        added_by_discord_id BIGINT NULL,
        source_alert_id BIGINT NULL,
        expires_at DATETIME NULL,
        created_at DATETIME NOT NULL,
        updated_at DATETIME NOT NULL,
        UNIQUE KEY uq_mod_alert_suppressions_rule_key (rule_key),
        KEY ix_mod_alert_suppressions_kind (kind),
        KEY ix_mod_alert_suppressions_mode (mode),
        KEY ix_mod_alert_suppressions_user_id (user_id),
        KEY ix_mod_alert_suppressions_peer_user_id (peer_user_id),
        KEY ix_mod_alert_suppressions_source_alert_id (source_alert_id),
        KEY ix_mod_alert_suppressions_expires_at (expires_at)
    ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_unicode_ci;
    """
    async with engine.begin() as conn:
        await conn.execute(text(ddl))
