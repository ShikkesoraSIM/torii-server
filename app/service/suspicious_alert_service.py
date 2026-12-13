from __future__ import annotations

from collections.abc import Iterable
import ipaddress
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
import hashlib
from itertools import combinations
from typing import TYPE_CHECKING, Any

from app.config import settings
from app.database.beatmap import Beatmap
from app.database.beatmapset import Beatmapset
from app.database.mod_alert_suppression import ModAlertSuppression
from app.database.suspicious_alert import SuspiciousAlert
from app.database.user import User
from app.database.user_login_log import UserLoginLog
from app.database.verification import LoginSession, TrustedDevice
from app.database.statistics import UserStatistics
from app.database.torii_sub_profile import ToriiSubProfile
from app.log import log
from app.models.mods import APIMod
from app.utils import utcnow

from redis.asyncio import Redis
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

if TYPE_CHECKING:
    from app.database.score import Score


logger = log("SuspiciousAlert")

GENERIC_CLIENT_LABELS = {"", "unknown", "osu!", "osu!lazer", "lazer", "osulazer"}


def _parse_ignored_ip_networks(raw: str | None) -> list:
    """Parse a comma-separated CIDR list into ip_network objects.

    Used by suspicious-login alerting to skip self-inflicted alerts when
    the admin / owner is logging in from a known infrastructure IP
    (their VPN exit, home ISP, etc) — which would otherwise trip the
    'shared IP across N accounts' rule because the admin maintains
    multiple alt accounts from the same connection.

    Bad entries are silently skipped — bad config shouldn't crash the
    auth path.
    """
    if not raw:
        return []
    out = []
    for entry in str(raw).split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            out.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            logger.warning(f"suspicious_alerts_ignored_ips: skipping invalid CIDR/IP {entry!r}")
    return out


def _parse_ignored_user_ids(raw: str | None) -> set[int]:
    """Parse a comma-separated list of user ids."""
    if not raw:
        return set()
    out: set[int] = set()
    for entry in str(raw).split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            out.add(int(entry))
        except ValueError:
            logger.warning(f"suspicious_alerts_ignored_user_ids: skipping non-int {entry!r}")
    return out


def _is_ip_in_networks(ip_str: str, networks: list) -> bool:
    if not networks:
        return False
    try:
        ip_obj = ipaddress.ip_address(ip_str)
    except ValueError:
        return False
    for net in networks:
        try:
            if ip_obj in net:
                return True
        except (TypeError, ValueError):
            continue
    return False



@dataclass(slots=True)
class AlertResult:
    created: bool
    alert: SuspiciousAlert | None = None


class SuspiciousAlertService:
    @staticmethod
    def _fingerprint(*parts: object) -> str:
        payload = "|".join(str(part or "") for part in parts)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:64]

    @staticmethod
    def _aware_utc(value: datetime | None) -> datetime | None:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)

    @classmethod
    def _pair_rule_key(cls, u1: int, u2: int) -> str:
        a, b = (int(u1), int(u2)) if int(u1) <= int(u2) else (int(u2), int(u1))
        return f"pair:shared:{a}:{b}"

    @classmethod
    def _event_rule_keys(
        cls,
        kind: str,
        user_id: int | None,
        payload: dict[str, Any] | None,
    ) -> list[str]:
        data = payload or {}
        keys: list[str] = [f"kind:{kind}"]
        uid = user_id or data.get("user_id")
        if uid is not None:
            try:
                keys.append(f"event:{kind}:user:{int(uid)}")
            except (TypeError, ValueError):
                pass
        uname = str(data.get("username") or "").strip().lower()
        if uname:
            keys.append(f"event:{kind}:name:{uname}")
        hwid = str(data.get("hwid") or "").strip().lower()
        if hwid and kind == "suspicious_account_created":
            keys.append(f"event:{kind}:hwid:{hwid}")
        return keys

    @classmethod
    async def _get_active_suppressions(
        cls,
        session: AsyncSession,
        keys: list[str],
    ) -> list[ModAlertSuppression]:
        if not keys:
            return []
        try:
            rows = (
                await session.exec(
                    select(ModAlertSuppression).where(col(ModAlertSuppression.rule_key).in_(keys))
                )
            ).all()
        except Exception as exc:
            logger.debug(f"Suppression lookup skipped: {exc}")
            return []
        now_utc = cls._aware_utc(utcnow())
        active: list[ModAlertSuppression] = []
        for row in rows:
            exp = cls._aware_utc(row.expires_at)
            if exp is None or (now_utc is not None and exp > now_utc):
                active.append(row)
        return active

    @classmethod
    async def _filter_suppressed_shared_peers(
        cls,
        session: AsyncSession,
        user_id: int | None,
        peer_ids: Iterable[int],
    ) -> tuple[list[int], set[int]]:
        """Remove peers whose (user_id, peer_id) pair is blocked/paused, and track mute_ping peers."""
        peers = [int(p) for p in peer_ids if p is not None]
        if not peers or user_id is None:
            return peers, set()
        key_to_peer = {cls._pair_rule_key(int(user_id), p): p for p in peers}
        active = await cls._get_active_suppressions(session, list(key_to_peer.keys()))
        suppressed_peers: set[int] = set()
        muted_peers: set[int] = set()
        for rule in active:
            p = key_to_peer.get(rule.rule_key)
            if p is None:
                continue
            if rule.mode in ("block", "pause"):
                suppressed_peers.add(p)
            elif rule.mode == "mute_ping":
                muted_peers.add(p)
        remaining = [p for p in peers if p not in suppressed_peers]
        return remaining, muted_peers

    @classmethod
    async def _create_alert(
        cls,
        session: AsyncSession,
        *,
        kind: str,
        severity: str,
        fingerprint: str,
        title: str,
        body: str,
        payload: dict[str, Any],
        user_id: int | None = None,
        score_id: int | None = None,
        beatmap_id: int | None = None,
    ) -> AlertResult:
        check_keys = cls._event_rule_keys(kind, user_id, payload)
        active_rules = await cls._get_active_suppressions(session, check_keys)
        if any(r.mode in ("block", "pause") for r in active_rules):
            return AlertResult(created=False, alert=None)
        if any(r.mode == "mute_ping" for r in active_rules):
            payload = {**payload, "no_ping": True}

        existing = (
            await session.exec(
                select(SuspiciousAlert).where(SuspiciousAlert.fingerprint == fingerprint)
            )
        ).first()
        if existing is not None:
            return AlertResult(created=False, alert=existing)

        alert = SuspiciousAlert(
            kind=kind,
            severity=severity,
            fingerprint=fingerprint,
            user_id=user_id,
            score_id=score_id,
            beatmap_id=beatmap_id,
            title=title[:200],
            body=body[:4000],
            payload=payload,
        )
        session.add(alert)
        return AlertResult(created=True, alert=alert)

    @staticmethod
    async def _unrelated_peers(session: AsyncSession, user_id: int | None, peers: Iterable[int]) -> list[int]:
        ids = sorted(set(peers))
        if not ids:
            return []
        lookup = ids if user_id is None else [user_id, *ids]
        roots = dict((await session.exec(
            select(ToriiSubProfile.profile_user_id, ToriiSubProfile.master_user_id)
            .where(col(ToriiSubProfile.profile_user_id).in_(lookup))
        )).all())
        own_root = roots.get(user_id, user_id) if user_id is not None else None
        representatives: dict[int, int] = {}
        for peer in ids:
            root = roots.get(peer, peer)
            if root != own_root:
                representatives.setdefault(root, peer)
        return list(representatives.values())

    @staticmethod
    async def _distinct_other_users_by_ip(
        session: AsyncSession,
        ip_address: str,
        *,
        exclude_user_id: int | None = None,
        limit: int = 10,
    ) -> list[int]:
        seen: set[int] = set()

        def _consume(values: Iterable[int | None]) -> None:
            for value in values:
                if value is None:
                    continue
                if exclude_user_id is not None and value == exclude_user_id:
                    continue
                seen.add(int(value))

        login_rows = (
            await session.exec(
                select(UserLoginLog.user_id)
                .where(
                    UserLoginLog.ip_address == ip_address,
                    UserLoginLog.login_success.is_(True),
                    UserLoginLog.user_id > 0,
                )
                .limit(limit * 3)
            )
        ).all()
        _consume(login_rows)

        session_rows = (
            await session.exec(
                select(LoginSession.user_id).where(LoginSession.ip_address == ip_address).limit(limit * 3)
            )
        ).all()
        _consume(session_rows)

        device_rows = (
            await session.exec(
                select(TrustedDevice.user_id).where(TrustedDevice.ip_address == ip_address).limit(limit * 3)
            )
        ).all()
        _consume(device_rows)

        return (await SuspiciousAlertService._unrelated_peers(session, exclude_user_id, seen))[:limit]

    @staticmethod
    async def _distinct_other_users_by_web_uuid(
        session: AsyncSession,
        web_uuid: str,
        *,
        exclude_user_id: int | None = None,
        limit: int = 10,
    ) -> list[int]:
        seen: set[int] = set()

        def _consume(values: Iterable[int | None]) -> None:
            for value in values:
                if value is None:
                    continue
                if exclude_user_id is not None and value == exclude_user_id:
                    continue
                seen.add(int(value))

        session_rows = (
            await session.exec(
                select(LoginSession.user_id).where(LoginSession.web_uuid == web_uuid).limit(limit * 3)
            )
        ).all()
        _consume(session_rows)

        device_rows = (
            await session.exec(
                select(TrustedDevice.user_id).where(TrustedDevice.web_uuid == web_uuid).limit(limit * 3)
            )
        ).all()
        _consume(device_rows)

        return (await SuspiciousAlertService._unrelated_peers(session, exclude_user_id, seen))[:limit]

    @classmethod
    async def _distinct_other_users_by_hwid(
        cls,
        session: AsyncSession,
        redis: Redis,
        hwid: str,
        *,
        exclude_user_id: int | None = None,
        limit: int = 10,
    ) -> list[int]:
        seen: set[int] = set()
        from app.service import hwid_tracker

        if hwid and hwid_tracker.is_valid(hwid):
            try:
                redis_users = await hwid_tracker.users_for(redis, hwid)
                for u in redis_users:
                    if exclude_user_id is None or u != exclude_user_id:
                        seen.add(int(u))
            except Exception as e:
                logger.debug(f"Failed to query Redis for hwid users: {e}")

            try:
                stmt = select(User.id).where(User.registration_hwid == hwid)
                if exclude_user_id is not None:
                    stmt = stmt.where(User.id != exclude_user_id)
                mysql_users = (await session.exec(stmt.limit(limit * 2))).all()
                for u in mysql_users:
                    if u is not None:
                        seen.add(int(u))
            except Exception as e:
                logger.debug(f"Failed to query MySQL for registration_hwid: {e}")

        return (await cls._unrelated_peers(session, exclude_user_id, seen))[:limit]

    @staticmethod
    async def _usernames_for_ids(session: AsyncSession, user_ids: list[int]) -> list[str]:
        if not user_ids:
            return []
        rows = (
            await session.exec(
                select(User.id, User.username).where(col(User.id).in_(user_ids))
            )
        ).all()
        return [f"{username}#{user_id}" for user_id, username in rows]

    @staticmethod
    def _format_mods(mods: list[APIMod] | list[dict[str, Any]] | list[str]) -> str:
        if not mods:
            return "NM"
        if isinstance(mods[0], str):
            result = [str(mod) for mod in mods]
        else:
            result = []
            for mod in mods:
                if isinstance(mod, dict):
                    acronym = mod.get("acronym")
                    if acronym:
                        result.append(str(acronym))
        return "".join(result) or "NM"

    @classmethod
    async def alert_blocked_registration(
        cls,
        session: AsyncSession,
        *,
        username: str,
        ip_address: str,
        hwid: str,
        reason: str,
        related_user_ids: list[int],
    ) -> AlertResult:
        if not settings.enable_suspicious_mod_alerts:
            return AlertResult(created=False)

        related_users = await cls._usernames_for_ids(session, related_user_ids)
        fingerprint = cls._fingerprint(
            "blocked_registration_hwid",
            username,
            hwid,
            ip_address,
            utcnow().strftime("%Y%m%d%H"),
        )
        body = f"Registration attempt for '{username}' was blocked by HWID limit: {reason}."
        if related_users:
            body += f" Device already associated with: {', '.join(related_users)}"

        return await cls._create_alert(
            session,
            kind="suspicious_account_created",
            severity="critical",
            fingerprint=fingerprint,
            title=f"Registration blocked (HWID limit): {username}",
            body=body,
            payload={
                "username": username,
                "reasons": [reason],
                "ip_address": ip_address,
                "hwid": hwid,
                "related_user_ids": related_user_ids,
                "related_users": related_users,
            },
        )

    @classmethod
    async def alert_hwid_activity(
        cls,
        *,
        redis: Redis,
        user_id: int,
        hwid: str,
        peer_ids: list[int],
    ) -> AlertResult:
        if not settings.enable_suspicious_mod_alerts:
            return AlertResult(created=False)

        from app.dependencies.database import with_db

        async with with_db() as session:
            user = await session.get(User, user_id)
            if not user:
                return AlertResult(created=False)

            ignored_user_ids = _parse_ignored_user_ids(getattr(settings, "suspicious_alerts_ignored_user_ids", ""))
            if user.id in ignored_user_ids or getattr(user, "is_admin", False):
                return AlertResult(created=False)

            from app.service import hwid_tracker

            if hwid and await hwid_tracker.is_whitelisted(redis, hwid):
                return AlertResult(created=False)

            peer_ids = await cls._unrelated_peers(session, user.id, peer_ids)
            peer_ids, muted_peers = await cls._filter_suppressed_shared_peers(session, user.id, peer_ids)
            if not peer_ids:
                return AlertResult(created=False)
            no_ping = bool(peer_ids) and all(p in muted_peers for p in peer_ids)
            related_users = await cls._usernames_for_ids(session, peer_ids)
            fingerprint = cls._fingerprint(
                "hwid_activity",
                user.id,
                hwid,
                ",".join(str(i) for i in sorted(peer_ids)),
                utcnow().strftime("%Y%m%d"),
            )
            res = await cls._create_alert(
                session,
                kind="suspicious_login",
                severity="critical",
                fingerprint=fingerprint,
                title=f"Multi-accounting active (HWID match): {user.username}",
                body=f"Account {user.username} (#{user.id}) active on device shared with other account(s): {', '.join(related_users)}",
                user_id=user.id,
                payload={
                    "username": user.username,
                    "user_id": user.id,
                    "reasons": [f"Device HWID already linked to {len(peer_ids)} other account(s)"],
                    "related_user_ids": peer_ids,
                    "related_users": related_users,
                    "hwid": hwid,
                    "no_ping": no_ping,
                },
            )
            if res.created:
                await session.commit()
            return res

    @classmethod
    async def maybe_record_registration_alert(
        cls,
        session: AsyncSession,
        *,
        user: User,
        ip_address: str,
        user_agent: str | None,
        web_uuid: str | None,
        hwid: str | None = None,
        redis: Redis | None = None,
    ) -> AlertResult:
        if not settings.enable_suspicious_mod_alerts:
            return AlertResult(created=False)

        ip_address = str(ip_address)
        shared_ip_users, muted_ip = await cls._filter_suppressed_shared_peers(
            session, user.id, await cls._distinct_other_users_by_ip(session, ip_address, exclude_user_id=user.id)
        )
        shared_uuid_users: list[int] = []
        muted_uuid: set[int] = set()
        if web_uuid:
            shared_uuid_users, muted_uuid = await cls._filter_suppressed_shared_peers(
                session, user.id, await cls._distinct_other_users_by_web_uuid(session, web_uuid, exclude_user_id=user.id)
            )

        shared_hwid_users: list[int] = []
        muted_hwid: set[int] = set()
        if hwid and redis:
            from app.service import hwid_tracker

            if hwid_tracker.is_valid(hwid):
                shared_hwid_users, muted_hwid = await cls._filter_suppressed_shared_peers(
                    session,
                    user.id,
                    await cls._distinct_other_users_by_hwid(session, redis, hwid, exclude_user_id=user.id),
                )

        reasons: list[str] = []
        severity = "warning"
        if len(shared_ip_users) >= settings.suspicious_shared_ip_user_threshold:
            reasons.append(f"IP already seen on {len(shared_ip_users)} other account(s)")
            severity = "critical" if len(shared_ip_users) >= settings.suspicious_shared_ip_critical_threshold else severity
        if shared_uuid_users:
            reasons.append(f"web UUID already seen on {len(shared_uuid_users)} other account(s)")
            severity = "critical"
        if shared_hwid_users:
            from app.service import hwid_tracker

            if not await hwid_tracker.is_whitelisted(redis, hwid):  # type: ignore[arg-type]
                reasons.append(f"Device HWID already linked to {len(shared_hwid_users)} other account(s)")
                severity = "critical"
            else:
                shared_hwid_users = []

        if not reasons:
            return AlertResult(created=False)

        related_ids = sorted(set(shared_ip_users + shared_uuid_users + shared_hwid_users))
        all_muted_reg = muted_ip | muted_uuid | muted_hwid
        no_ping_reg = bool(related_ids) and all(p in all_muted_reg for p in related_ids)
        related_users = await cls._usernames_for_ids(session, related_ids)
        fingerprint = cls._fingerprint(
            "registration",
            user.id,
            ip_address,
            web_uuid or "",
            hwid or "",
            ",".join(str(i) for i in related_ids),
        )
        return await cls._create_alert(
            session,
            kind="suspicious_account_created",
            severity=severity,
            fingerprint=fingerprint,
            title=f"Suspicious account created: {user.username}",
            body=(
                f"New account {user.username} (#{user.id}) was created from suspicious signals: "
                + "; ".join(reasons)
            ),
            user_id=user.id,
            payload={
                "username": user.username,
                "user_id": user.id,
                "country_code": user.country_code,
                "ip_address": ip_address,
                "web_uuid": web_uuid,
                "hwid": hwid,
                "user_agent": (user_agent or "")[:250],
                "reasons": reasons,
                "related_user_ids": related_ids,
                "related_users": related_users,
                "no_ping": no_ping_reg,
            },
        )

    @classmethod
    async def maybe_record_login_alert(
        cls,
        session: AsyncSession,
        *,
        user_id: int,
        username: str,
        country_code: str | None,
        join_date,
        ip_address: str,
        user_agent: str | None,
        web_uuid: str | None,
        trusted_device: bool,
        version_hash: str | None,
        client_label: str | None,
        is_new_device: bool,
        hwid: str | None = None,
        redis: Redis | None = None,
    ) -> AlertResult:
        if not settings.enable_suspicious_mod_alerts:
            return AlertResult(created=False)

        ip_address = str(ip_address)

        # Owner/admin self-exemption. Three independent ways to suppress an
        # alert for a login that is known-legit:
        #   1) the user account is on the explicit exempt list (Shikkesora's
        #      alts: test2, cloudflare, testing123, etc).
        #   2) the user is an admin — admins maintain multiple test accounts
        #      and trigger the shared-IP rule constantly during ops.
        #   3) the source IP is on the trusted-infrastructure list (the
        #      admin's home ISP, VPN exit, etc).
        # All three are configured via .env so a deploy can be tightened
        # back without code change.
        ignored_user_ids = _parse_ignored_user_ids(getattr(settings, "suspicious_alerts_ignored_user_ids", ""))
        if user_id in ignored_user_ids:
            return AlertResult(created=False)

        ignored_networks = _parse_ignored_ip_networks(getattr(settings, "suspicious_alerts_ignored_ips", ""))
        if _is_ip_in_networks(ip_address, ignored_networks):
            return AlertResult(created=False)

        # Admin exemption — fetch is_admin flag for this user. Cheap query;
        # only runs when other guards didn't match.
        try:
            admin_row = await session.exec(select(User.is_admin).where(User.id == user_id))
            is_admin = bool(admin_row.first())
        except Exception:
            is_admin = False
        if is_admin:
            return AlertResult(created=False)

        reasons: list[str] = []
        severity = "warning"

        shared_ip_users, muted_ip_login = await cls._filter_suppressed_shared_peers(
            session, user_id, await cls._distinct_other_users_by_ip(session, ip_address, exclude_user_id=user_id)
        )
        if len(shared_ip_users) >= settings.suspicious_shared_ip_user_threshold:
            reasons.append(f"login IP already seen on {len(shared_ip_users)} other account(s)")
            severity = "critical" if len(shared_ip_users) >= settings.suspicious_shared_ip_critical_threshold else severity

        shared_uuid_users: list[int] = []
        muted_uuid_login: set[int] = set()
        if web_uuid:
            shared_uuid_users, muted_uuid_login = await cls._filter_suppressed_shared_peers(
                session, user_id, await cls._distinct_other_users_by_web_uuid(session, web_uuid, exclude_user_id=user_id)
            )
            if shared_uuid_users:
                reasons.append(f"web UUID already seen on {len(shared_uuid_users)} other account(s)")
                severity = "critical"

        shared_hwid_users: list[int] = []
        muted_hwid_login: set[int] = set()
        if hwid and redis:
            from app.service import hwid_tracker

            if hwid_tracker.is_valid(hwid):
                shared_hwid_users, muted_hwid_login = await cls._filter_suppressed_shared_peers(
                    session,
                    user_id,
                    await cls._distinct_other_users_by_hwid(session, redis, hwid, exclude_user_id=user_id),
                )
                if shared_hwid_users:
                    if not await hwid_tracker.is_whitelisted(redis, hwid):
                        reasons.append(f"Device HWID already linked to {len(shared_hwid_users)} other account(s)")
                        severity = "critical"
                    else:
                        shared_hwid_users = []

        normalized_label = (client_label or "").strip().lower()
        unknown_client_hash = bool(version_hash and normalized_label in GENERIC_CLIENT_LABELS)
        if unknown_client_hash:
            reasons.append("client hash is unknown or unresolved")
            severity = "critical"

        new_device_context = (not trusted_device and is_new_device)

        if not reasons:
            return AlertResult(created=False)

        if new_device_context:
            reasons.append("new device/location login")

        related_ids = sorted(set(shared_ip_users + shared_uuid_users + shared_hwid_users))
        all_muted_login = muted_ip_login | muted_uuid_login | muted_hwid_login
        no_ping_login = (not unknown_client_hash) and bool(related_ids) and all(p in all_muted_login for p in related_ids)
        related_users = await cls._usernames_for_ids(session, related_ids)
        fingerprint = cls._fingerprint(
            "login",
            user_id,
            ip_address,
            web_uuid or "",
            hwid or "",
            version_hash or "",
            utcnow().strftime("%Y%m%d%H"),
        )
        return await cls._create_alert(
            session,
            kind="suspicious_login",
            severity=severity,
            fingerprint=fingerprint,
            title=f"Suspicious login: {username}",
            body=f"{username} (#{user_id}) logged in with suspicious signals: " + "; ".join(reasons),
            user_id=user_id,
            payload={
                "username": username,
                "user_id": user_id,
                "country_code": country_code,
                "join_date": join_date.isoformat() if join_date is not None else None,
                "ip_address": ip_address,
                "web_uuid": web_uuid,
                "hwid": hwid,
                "version_hash": version_hash,
                "client_label": client_label,
                "user_agent": (user_agent or "")[:250],
                "trusted_device": trusted_device,
                "is_new_device": is_new_device,
                "reasons": reasons,
                "related_user_ids": related_ids,
                "related_users": related_users,
                "no_ping": no_ping_login,
            },
        )

    @classmethod
    async def maybe_record_suspicious_score_alert(
        cls,
        session: AsyncSession,
        redis: Redis,
        *,
        score: "Score",
        user_id: int,
        username: str,
        join_date,
    ) -> AlertResult:
        if not settings.enable_suspicious_mod_alerts:
            return AlertResult(created=False)
        if not score.passed:
            return AlertResult(created=False)

        pp_value = float(score.pp or 0.0)
        accuracy = float(score.accuracy or 0.0)
        reasons: list[str] = []
        severity = "warning"

        if pp_value >= settings.suspicious_alert_pp_threshold:
            reasons.append(f"very high pp ({pp_value:.2f}pp)")
            severity = "critical"

        if (
            pp_value >= settings.suspicious_alert_low_acc_pp_threshold
            and accuracy < settings.suspicious_alert_low_accuracy
        ):
            reasons.append(f"high pp with low accuracy ({accuracy * 100:.2f}%)")
            severity = "critical"

        join_date = cls._aware_utc(join_date)
        account_age_days = max(0, (utcnow() - join_date).days) if join_date else 0
        user_stats = (
            await session.exec(
                select(UserStatistics).where(
                    UserStatistics.user_id == user_id,
                    UserStatistics.mode == score.gamemode,
                )
            )
        ).first()
        play_count = int(user_stats.play_count) if user_stats is not None else 0

        if (
            pp_value >= settings.suspicious_alert_new_account_pp_threshold
            and account_age_days <= settings.suspicious_alert_new_account_days
        ):
            reasons.append(
                f"high pp on a fresh account ({account_age_days} day(s) old)"
            )

        if (
            pp_value >= settings.suspicious_alert_low_playcount_pp_threshold
            and play_count <= settings.suspicious_alert_low_playcount_threshold
        ):
            reasons.append(f"high pp with low playcount ({play_count} plays in {score.gamemode})")

        if not reasons:
            return AlertResult(created=False)

        beatmap = await session.get(Beatmap, score.beatmap_id)
        beatmap_name = f"{beatmap.artist} - {beatmap.title} [{beatmap.version}]" if beatmap else f"beatmap #{score.beatmap_id}"
        last_client_hash = await redis.get(f"metadata:user:last_client_hash:{user_id}")
        if isinstance(last_client_hash, bytes):
            last_client_hash = last_client_hash.decode("utf-8", errors="ignore")
        mods = cls._format_mods(score.mods)
        fingerprint = cls._fingerprint("score", score.id, user_id, score.beatmap_id, f"{pp_value:.2f}")

        return await cls._create_alert(
            session,
            kind="suspicious_score",
            severity=severity,
            fingerprint=fingerprint,
            title=f"Suspicious play: {username} {pp_value:.2f}pp",
            body=(
                f"{username} submitted {pp_value:.2f}pp on {beatmap_name} "
                f"with {accuracy * 100:.2f}% accuracy (+{mods})."
            ),
            user_id=user_id,
            score_id=score.id,
            beatmap_id=score.beatmap_id,
            payload={
                "username": username,
                "user_id": user_id,
                "score_id": score.id,
                "beatmap_id": score.beatmap_id,
                "beatmap_name": beatmap_name,
                "mode": str(score.gamemode),
                "pp": round(pp_value, 2),
                "accuracy": round(accuracy * 100, 2),
                "mods": mods,
                "rank": str(score.rank),
                "combo": score.max_combo,
                "total_score": score.total_score,
                "account_age_days": account_age_days,
                "play_count": play_count,
                "last_client_hash": last_client_hash,
                "reasons": reasons,
            },
        )

    @classmethod
    async def alert_nsfw_media_upload(
        cls,
        session: AsyncSession,
        *,
        user_id: int,
        username: str,
        media_type: str,
        url: str,
        filehash: str | None = None,
    ) -> AlertResult:
        """Surface a self-flagged NSFW avatar/cover upload to the mod feed.

        Low severity on purpose so the Discord side does not ping @here. The
        image url rides along in the payload so the bot can repost it behind a
        spoiler. Deduped per user + media type + file hash so re-saving the
        same image will not spam the channel.
        """
        label = "avatar" if media_type == "avatar" else "cover"
        fingerprint = cls._fingerprint("nsfw_media", user_id, media_type, filehash or url)
        return await cls._create_alert(
            session,
            kind="nsfw_media_upload",
            severity="warning",
            fingerprint=fingerprint,
            title=f"NSFW {label}: {username}",
            body=f"{username} (#{user_id}) uploaded an NSFW {label}.",
            user_id=user_id,
            payload={
                "username": username,
                "user_id": user_id,
                "media_type": label,
                "image_url": url,
                "filehash": filehash,
            },
        )

    @classmethod
    async def alert_custom_rulesets(
        cls,
        session: AsyncSession,
        *,
        username: str,
        rulesets: list[str],
        client_hash: str | None,
        ip_address: str | None,
        user_id: int | None = None,
    ) -> AlertResult:
        """Avisa que alguien intento entrar con rulesets ajenos cargados.

        Severidad critical a proposito: esto SI pinguea. Un ruleset es codigo con
        permisos totales dentro del juego (relax, aim assist, lo que sea), asi
        que no es algo para mirar cuando alguien pase por el canal.

        Lo reporta el propio cliente antes de rendirse, o sea que el contenido es
        de afuera y no se puede confiar: el nombre de usuario puede no existir y
        los nombres de ruleset son texto libre. Se recorta y se guarda como dato,
        nunca se usa para decidir nada.

        Deduplicado por usuario + lista de rulesets: reintentar la conexion no
        vuelve a pinguear, pero cambiar de ruleset si.
        """
        limpios = [str(r)[:64] for r in rulesets][:10]
        lista = ", ".join(limpios) or "(sin nombre)"
        fingerprint = cls._fingerprint("custom_rulesets", username.lower(), "|".join(sorted(limpios)))

        return await cls._create_alert(
            session,
            kind="custom_rulesets",
            severity="critical",
            fingerprint=fingerprint,
            title=f"Custom rulesets: {username}"[:200],
            body=(
                f"{username} tried to connect with custom rulesets loaded and was blocked. "
                f"Rulesets: {lista}"
            ),
            user_id=user_id,
            payload={
                "username": username,
                "user_id": user_id,
                "rulesets": limpios,
                "client_hash": client_hash,
                "ip_address": ip_address,
            },
        )

    @staticmethod
    async def get_pending_alerts(session: AsyncSession, limit: int = 10) -> list[SuspiciousAlert]:
        return (
            await session.exec(
                select(SuspiciousAlert)
                .where(
                    SuspiciousAlert.dispatched_at.is_(None),
                    SuspiciousAlert.resolved_at.is_(None),
                )
                .order_by(col(SuspiciousAlert.created_at).asc())
                .limit(max(1, min(limit, 50)))
            )
        ).all()

    @staticmethod
    async def mark_alert_dispatched(session: AsyncSession, alert_id: int) -> bool:
        alert = await session.get(SuspiciousAlert, alert_id)
        if alert is None:
            return False
        if alert.dispatched_at is None:
            alert.dispatched_at = utcnow()
            session.add(alert)
            await session.commit()
        return True

    @classmethod
    async def apply_alert_suppression(
        cls,
        session: AsyncSession,
        alert: SuspiciousAlert,
        *,
        action: str,
        moderator_discord_id: int | None = None,
    ) -> dict[str, Any]:
        """Create or update suppression rules from a Discord moderation alert interaction.

        Supported actions:
        - "mute_ping": keep posting future occurrences to Discord, without @here pings.
        - "pause7d": completely suppress matching occurrences for 7 days.
        - "pause30d": completely suppress matching occurrences for 30 days.
        - "block": permanently stop sending matching occurrences.
        """
        now = utcnow()
        if action == "mute_ping":
            mode = "mute_ping"
            expires_at = None
        elif action == "pause7d":
            mode = "pause"
            expires_at = now + timedelta(days=7)
        elif action == "pause30d":
            mode = "pause"
            expires_at = now + timedelta(days=30)
        elif action == "block":
            mode = "block"
            expires_at = None
        else:
            raise ValueError(f"Unsupported suppression action: {action}")

        data = alert.payload or {}
        kind = str(alert.kind)
        uid = alert.user_id if alert.user_id is not None else data.get("user_id")
        uname = str(data.get("username") or "").strip()
        related_raw = data.get("related_user_ids") or []
        related_ids = [int(x) for x in related_raw if str(x).isdigit()]

        specs: list[tuple[str, int | None, int | None, str]] = []
        if kind in ("suspicious_login", "suspicious_account_created") and uid is not None and related_ids:
            cluster = sorted({int(uid), *related_ids})
            rel_names = data.get("related_users") or [f"#{r}" for r in related_ids]
            scope_desc = f"shared login/device between {uname or f'#{uid}'} and {', '.join(str(x) for x in rel_names[:4])}"
            for a, b in combinations(cluster, 2):
                specs.append((cls._pair_rule_key(a, b), a, b, scope_desc[:250]))
        else:
            target_label = f"{kind} for {uname or (f'#{uid}' if uid else 'event')}"
            scope_desc = target_label
            if uid is not None:
                specs.append((f"event:{kind}:user:{int(uid)}", int(uid), None, target_label[:250]))
            if uname:
                specs.append((f"event:{kind}:name:{uname.lower()}", int(uid) if uid is not None else None, None, target_label[:250]))
            hwid = str(data.get("hwid") or "").strip().lower()
            if not specs and hwid:
                specs.append((f"event:{kind}:hwid:{hwid}", None, None, f"{kind} on HWID {hwid[:12]}"[:250]))

        saved_keys: list[str] = []
        for rule_key, u_a, u_b, lbl in specs:
            existing = (
                await session.exec(
                    select(ModAlertSuppression).where(ModAlertSuppression.rule_key == rule_key)
                )
            ).first()
            if existing is None:
                existing = ModAlertSuppression(
                    rule_key=rule_key,
                    kind=kind,
                    mode=mode,
                    user_id=u_a,
                    peer_user_id=u_b,
                    label=lbl,
                    added_by_discord_id=moderator_discord_id,
                    source_alert_id=alert.id,
                    expires_at=expires_at,
                    created_at=now,
                    updated_at=now,
                )
                session.add(existing)
            else:
                existing.mode = mode
                existing.label = lbl
                existing.added_by_discord_id = moderator_discord_id
                existing.source_alert_id = alert.id
                existing.expires_at = expires_at
                existing.updated_at = now
                session.add(existing)
            saved_keys.append(rule_key)

        alert.resolved_at = now
        session.add(alert)

        # Also resolve any sibling pending/unresolved alerts for the same user/cluster so queued duplicates don't fire
        if mode in ("block", "pause"):
            cluster_ids = sorted({int(uid), *related_ids}) if uid is not None else []
            if cluster_ids:
                siblings = (
                    await session.exec(
                        select(SuspiciousAlert).where(
                            SuspiciousAlert.kind == kind,
                            col(SuspiciousAlert.user_id).in_(cluster_ids),
                            SuspiciousAlert.resolved_at.is_(None),
                        )
                    )
                ).all()
                for sib in siblings:
                    sib.resolved_at = now
                    session.add(sib)

        await session.commit()
        return {
            "ok": True,
            "action": action,
            "mode": mode,
            "scope": scope_desc,
            "rules_count": len(saved_keys),
            "rule_keys": saved_keys,
            "expires_at": expires_at.isoformat() if expires_at else None,
        }

    @classmethod
    async def undo_alert_suppression(cls, session: AsyncSession, alert_id: int) -> dict[str, Any]:
        rows = (
            await session.exec(
                select(ModAlertSuppression).where(ModAlertSuppression.source_alert_id == alert_id)
            )
        ).all()
        removed = 0
        for row in rows:
            await session.delete(row)
            removed += 1
        alert = await session.get(SuspiciousAlert, alert_id)
        if alert is not None:
            alert.resolved_at = None
            session.add(alert)
        await session.commit()
        return {"ok": True, "removed": removed}

    @staticmethod
    async def maybe_record_high_pp_alert(
        session: AsyncSession,
        score: "Score",
        user: User,
        threshold: float | None = None,
        backfill: bool = False,
    ) -> AlertResult | None:
        """Se llama recien cuando el score entro a los tops, asi que ya sabemos que suma pp."""
        umbral = float(threshold if threshold is not None else (settings.high_pp_alert_threshold or 0))
        if umbral <= 0 or float(score.pp or 0) < umbral:
            return None

        from app.database.high_pp_whitelist import HighPpWhitelist

        if await session.get(HighPpWhitelist, score.user_id) is not None:
            return None

        beatmap = await session.get(Beatmap, score.beatmap_id)
        beatmapset_id = beatmap.beatmapset_id if beatmap else None
        beatmapset = await session.get(Beatmapset, beatmapset_id) if beatmapset_id else None
        nombre_mapa = (
            f"{beatmapset.artist} - {beatmapset.title} [{beatmap.version}]"
            if beatmapset and beatmap
            else str(score.beatmap_id)
        )
        mods = SuspiciousAlertService._format_mods(score.mods or [])

        return await SuspiciousAlertService._create_alert(
            session,
            kind="high_pp_play",
            severity="warning",
            fingerprint=SuspiciousAlertService._fingerprint("high_pp_play", score.id),
            title=f"{user.username} set a {float(score.pp):.0f}pp play",
            body=(
                f"{user.username} just set a {float(score.pp):.0f}pp play on {nombre_mapa} "
                f"({float(score.accuracy or 0) * 100:.2f}%, {mods or 'NM'})."
            ),
            payload={
                "username": user.username,
                "user_id": score.user_id,
                "score_id": score.id,
                "pp": round(float(score.pp), 2),
                "accuracy": round(float(score.accuracy or 0) * 100, 2),
                "mods": mods,
                "gamemode": str(score.gamemode),
                "beatmap_id": score.beatmap_id,
                "beatmapset_id": beatmapset_id,
                "beatmap_name": nombre_mapa,
                "threshold": umbral,
                "backfill": backfill,
            },
            user_id=score.user_id,
            score_id=score.id,
            beatmap_id=score.beatmap_id,
        )
