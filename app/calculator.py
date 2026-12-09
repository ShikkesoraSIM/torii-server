import asyncio
from io import BytesIO
from enum import Enum
import importlib
import math
import re
import zipfile
from typing import TYPE_CHECKING

from app.calculators.performance import PerformanceCalculator
from app.calculators.performance.sunny_mania import calculate_sunny_mania_pp
from app.config import settings
from app.const import MAX_SCORE
from app.dependencies.storage import get_storage_service
from app.log import log
from app.models.score import GameMode, HitResult, ScoreStatistics
from app.models.scoring_mode import ScoringMode

from osupyparser import HitObject, OsuFile
from osupyparser.osu.objects import Slider
from redis.asyncio import Redis
from sqlmodel import col, exists, select
from sqlmodel.ext.asyncio.session import AsyncSession

if TYPE_CHECKING:
    from app.database.score import Score
    from app.fetcher import Fetcher


logger = log("Calculator")

CALCULATOR: PerformanceCalculator | None = None
# calculador aparte solo para la dificultad de mania: apunta a un perf-server
# con el osu del Sunny rework (el mismo que corre el cliente). el perf-server
# principal (ppdev, con reading) queda para std/rx.
MANIA_CALCULATOR: PerformanceCalculator | None = None


async def init_calculator():
    global CALCULATOR, MANIA_CALCULATOR
    try:
        module = importlib.import_module(f"app.calculators.performance.{settings.calculator}")
        CALCULATOR = module.PerformanceCalculator(**settings.calculator_config)
        if CALCULATOR is not None:
            await CALCULATOR.init()
        if settings.mania_calculator_config:
            MANIA_CALCULATOR = module.PerformanceCalculator(**settings.mania_calculator_config)
            await MANIA_CALCULATOR.init()
    except (ImportError, AttributeError) as e:
        raise ImportError(f"Failed to import performance calculator for {settings.calculator}") from e
    return CALCULATOR


def get_calculator() -> PerformanceCalculator:
    if CALCULATOR is None:
        raise RuntimeError("Performance calculator is not initialized")
    return CALCULATOR


def get_mania_calculator() -> PerformanceCalculator | None:
    return MANIA_CALCULATOR


def clamp[T: int | float](n: T, min_value: T, max_value: T) -> T:
    if n < min_value:
        return min_value
    elif n > max_value:
        return max_value
    else:
        return n


def get_display_score(ruleset_id: int, total_score: int, mode: ScoringMode, maximum_statistics: ScoreStatistics) -> int:
    """
    Calculate the display score based on the scoring mode.

    Based on: https://github.com/ppy/osu/blob/master/osu.Game/Scoring/Legacy/ScoreInfoExtensions.cs

    Args:
        ruleset_id: The ruleset ID (0=osu!, 1=taiko, 2=catch, 3=mania)
        total_score: The standardised total score
        mode: The scoring mode (standardised or classic)
        maximum_statistics: Dictionary of maximum statistics for the score

    Returns:
        The display score in the requested scoring mode
    """
    if mode == ScoringMode.STANDARDISED:
        return total_score

    # Calculate max basic judgements
    max_basic_judgements = sum(
        count for hit_result, count in maximum_statistics.items() if HitResult(hit_result).is_basic()
    )

    return _convert_standardised_to_classic(ruleset_id, total_score, max_basic_judgements)


def _convert_standardised_to_classic(ruleset_id: int, standardised_total_score: int, object_count: int) -> int:
    """
    Convert a standardised score to classic score.

    The coefficients were determined by a least-squares fit to minimise relative error
    of maximum possible base score across all beatmaps.

    Args:
        ruleset_id: The ruleset ID (0=osu!, 1=taiko, 2=catch, 3=mania)
        standardised_total_score: The standardised total score
        object_count: The number of basic hit objects

    Returns:
        The classic score
    """
    if ruleset_id == 0:  # osu!
        return round((object_count**2 * 32.57 + 100000) * standardised_total_score / MAX_SCORE)
    elif ruleset_id == 1:  # taiko
        return round((object_count * 1109 + 100000) * standardised_total_score / MAX_SCORE)
    elif ruleset_id == 2:  # catch
        return round((standardised_total_score / MAX_SCORE * object_count) ** 2 * 21.62 + standardised_total_score / 10)
    else:  # mania (ruleset_id == 3) or default
        return standardised_total_score


def calculate_pp_for_no_calculator(score: "Score", star_rating: float) -> float:
    # TODO: Improve this algorithm
    # https://www.desmos.com/calculator/i2aa7qm3o6
    k = 4.0

    pmax = 1.4 * (star_rating**2.8)
    b = 0.95 - 0.33 * ((clamp(star_rating, 1, 8) - 1) / 7)

    x = score.total_score / 1000000

    if x < b:
        # Linear section
        return pmax * x
    else:
        # Exponential reward section
        x = (x - b) / (1 - b)
        exp_part = (math.exp(k * x) - 1) / (math.exp(k) - 1)
        return pmax * (b + (1 - b) * exp_part)


def _beatmap_cs_od_from_raw(raw: str) -> tuple[float, float]:
    """Read base CircleSize / OverallDifficulty straight from the .osu text.

    Parsing the raw map avoids the DB beatmap's lazy OnDemand fields and is always
    available wherever pp is computed. Defaults to 5/5 if a value is missing.
    """
    cs = od = 5.0
    in_diff = False
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("["):
            in_diff = line == "[Difficulty]"
            continue
        if not in_diff:
            continue
        if line.startswith("CircleSize:"):
            try:
                cs = float(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("OverallDifficulty:"):
            try:
                od = float(line.split(":", 1)[1])
            except ValueError:
                pass
    return cs, od


DEFLATE_LOW_AR_THRESHOLD = 6.0
DEFLATE_LOW_AR_PP_MULTIPLIER = 0.40


def _beatmap_ar_from_raw(raw: str) -> float:
    """Read base ApproachRate from raw .osu text (falling back to OverallDifficulty per .osu spec)."""
    ar: float | None = None
    od: float = 5.0
    in_diff = False
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("["):
            in_diff = line == "[Difficulty]"
            continue
        if not in_diff:
            continue
        if line.startswith("ApproachRate:"):
            try:
                ar = float(line.split(":", 1)[1])
            except ValueError:
                pass
        elif line.startswith("OverallDifficulty:"):
            try:
                od = float(line.split(":", 1)[1])
            except ValueError:
                pass
    return ar if ar is not None else od


def effective_ar_with_mods(base_ar: float, mods: list[dict] | None) -> float:
    """Compute final effective Approach Rate after EZ/HR/DA and DT/NC/HT/DC clock rate."""
    ar = float(base_ar)
    rate = 1.0
    for mod in mods or ():
        acr = (mod.get("acronym") or "").upper()
        cfg = mod.get("settings") or {}
        if acr == "EZ":
            ar *= 0.5
        elif acr == "HR":
            ar = min(10.0, ar * 1.4)
        elif acr == "DA":
            da_ar = cfg.get("approach_rate")
            if da_ar is not None and not isinstance(da_ar, bool):
                try:
                    ar = float(da_ar)
                except (TypeError, ValueError):
                    pass
        elif acr in {"DT", "NC"}:
            sc = cfg.get("speed_change")
            rate *= float(sc) if sc is not None else 1.5
        elif acr in {"HT", "DC"}:
            sc = cfg.get("speed_change")
            rate *= float(sc) if sc is not None else 0.75

    preempt = (1800.0 - 120.0 * ar) if ar <= 5.0 else (1200.0 - 150.0 * (ar - 5.0))
    if rate > 0:
        preempt /= rate
    if preempt >= 1200.0:
        return (1800.0 - preempt) / 120.0
    return 5.0 + (1200.0 - preempt) / 150.0


def deflate_low_ar_pp_multiplier(base_mode: GameMode, mods: list[dict] | None, base_ar: float) -> float:
    """Return 0.40 when Deflate (DF) is played on standard-family modes with final AR < 6."""
    if base_mode != GameMode.OSU:
        return 1.0
    if not any((m.get("acronym") or "").upper() == "DF" for m in (mods or ())):
        return 1.0
    if effective_ar_with_mods(base_ar, mods) < DEFLATE_LOW_AR_THRESHOLD:
        return DEFLATE_LOW_AR_PP_MULTIPLIER
    return 1.0


async def calculate_pp(
    score: "Score",
    beatmap: str,
    session: AsyncSession,
    calculator_override: PerformanceCalculator | None = None,
) -> float:
    from app.database.beatmap import BannedBeatmaps, Beatmap

    db_beatmap = await session.get(Beatmap, score.beatmap_id)
    is_local_beatmap = bool(db_beatmap and db_beatmap.is_local)

    # Torii: osu!autopilot solo puntua en mapsets rankeados de osu! de verdad.
    #
    # Torii corre con enable_all_beatmap_pp prendido, o sea que por defecto CUALQUIER mapa da
    # pp: graveyard, loved, pending, WIP y los que se suben aca. Para el resto de los modos eso
    # esta bien, pero con autopilot dejo de cerrar: sacado el aim, el pp queda colgado casi solo
    # del tapping, asi que con un mapa hecho a medida (o directamente uno propio) mas hardware
    # de muchas teclas o macros se llega a cualquier numero.
    #
    # Ojo con el alcance: esto mira gamemode == OSUAP y NADA mas. Vanilla, relax, taiko, mania y
    # catch siguen exactamente igual, con el override global intacto.
    #
    # Sin mapa en la base devolvemos 0 a proposito: si no sabemos el estado, no es rankeado.
    if score.gamemode == GameMode.OSUAP:
        ap_status = db_beatmap.beatmap_status if db_beatmap is not None else None
        if ap_status is None or not ap_status.has_pp():
            return 0

    if settings.suspicious_score_check and not is_local_beatmap:
        beatmap_banned = (
            await session.exec(select(exists()).where(col(BannedBeatmaps.beatmap_id) == score.beatmap_id))
        ).first()
        if beatmap_banned:
            return 0
        try:
            is_suspicious = await asyncio.to_thread(is_suspicious_beatmap, beatmap)
            if is_suspicious:
                session.add(BannedBeatmaps(
                    beatmap_id=score.beatmap_id,
                    source="auto_policy",
                    reason="suspicious beatmap structure during pp calculation",
                ))
                logger.warning(f"Beatmap {score.beatmap_id} is suspicious, banned")
                return 0
        except Exception:
            logger.exception(f"Error checking if beatmap {score.beatmap_id} is suspicious")

    calculator = calculator_override or get_calculator()
    base_mode = score.gamemode.to_base_ruleset()
    if settings.mania_pp_rework == "sunny_wip" and base_mode == GameMode.MANIA:
        # la dificultad de mania la saca del perf-server con Sunny (el mismo osu
        # que corre el cliente); el principal (ppdev/reading) queda para std/rx.
        mania_calc = calculator_override or get_mania_calculator() or calculator
        star_rating = -1.0
        diff_attrs = None
        if await mania_calc.can_calculate_difficulty(score.gamemode):
            try:
                diff_attrs = await mania_calc.calculate_difficulty(beatmap, score.mods, score.gamemode)
                star_rating = diff_attrs.star_rating
            except Exception:
                logger.exception(f"Failed to calculate difficulty for sunny mania pp ({score.id=}, {score.beatmap_id=})")

        if star_rating < 0:
            if db_beatmap is not None:
                star_rating = db_beatmap.difficulty_rating
            else:
                star_rating = (await score.awaitable_attrs.beatmap).difficulty_rating

        pp = calculate_sunny_mania_pp(star_rating, score, diff_attrs=diff_attrs)
    elif not (await calculator.can_calculate_performance(score.gamemode)):
        if not settings.fallback_no_calculator_pp:
            return 0
        star_rating = -1
        if await calculator.can_calculate_difficulty(score.gamemode):
            star_rating = (await calculator.calculate_difficulty(beatmap, score.mods, score.gamemode)).star_rating
        if star_rating < 0:
            star_rating = (await score.awaitable_attrs.beatmap).difficulty_rating
        pp = calculate_pp_for_no_calculator(score, star_rating)
    else:
        attrs = await calculator.calculate_performance(beatmap, score)
        pp = attrs.pp

    # Torii: No Release (NR, mania) queda ranked con un haircut suave del 15%.
    # NR saca el timing de release de los LN (holds mas faciles), pero con el
    # Sunny rework la dificultad ya se mide bien, asi que un 15% alcanza (antes
    # era 30% cuando la SR estaba rota e inflaba todo).
    if base_mode == GameMode.MANIA and pp > 0 and any(
        (m.get("acronym") or "").upper() == "NR" for m in (score.mods or [])
    ):
        pp *= 0.85

    # Torii: Deflate (DF) alters low-AR reading (giant notes shrink into place as a
    # timing cue), so standard-family plays with effective final AR < 6 award 40% PP.
    if base_mode == GameMode.OSU and pp > 0:
        base_ar = _beatmap_ar_from_raw(beatmap)
        df_mult = deflate_low_ar_pp_multiplier(base_mode, score.mods, base_ar)
        if df_mult != 1.0:
            pp *= df_mult

    # Torii: nerf por pausar en medio de la play. pausar deja descansar en las
    # partes dificiles, asi que cada pausa se come un 7% del pp (compuesto, sin
    # gracia ni piso). aplica a todos los modos.
    pause_count = getattr(score, "pause_count", 0) or 0
    if pp > 0 and pause_count > 0:
        pp *= 0.93 ** pause_count

    if settings.suspicious_score_check and not is_local_beatmap and (pp > 3000):
        logger.warning(
            f"User {score.user_id} played {score.beatmap_id} "
            f"with {pp=} "
            f"acc={score.accuracy}. The score is suspicious and return 0pp"
            f"({score.id=})"
        )
        return 0
    return pp


async def pre_fetch_and_calculate_pp(
    score: "Score",
    session: AsyncSession,
    redis: Redis,
    fetcher: "Fetcher",
    calculator_override: PerformanceCalculator | None = None,
    raise_when_not_found: bool = False,
) -> tuple[float, bool]:
    """
    ä¼˜åŒ–ç‰ˆPPè®¡ç®—ï¼šé¢„å…ˆèŽ·å–beatmapæ–‡ä»¶å¹¶ä½¿ç”¨ç¼“å­˜
    """
    from app.database.beatmap import BannedBeatmaps

    beatmap_id = score.beatmap_id

    # å¿«é€Ÿæ£€æŸ¥æ˜¯å¦è¢«å°ç¦
    if settings.suspicious_score_check:
        beatmap_banned = (
            await session.exec(select(exists()).where(col(BannedBeatmaps.beatmap_id) == beatmap_id))
        ).first()
        if beatmap_banned:
            return 0, False

    # Prefer server-local .osu for locally submitted beatmaps to avoid ID collisions
    # with upstream osu! beatmaps that can produce incorrect PP values.
    beatmap_raw: str | None = None
    try:
        from app.database.beatmap import Beatmap
        beatmap = await session.get(Beatmap, beatmap_id)
        if beatmap and beatmap.is_local:
            cache_key = f"beatmap:{beatmap_id}:raw"
            if await redis.exists(cache_key):
                cached = await redis.get(cache_key)
                if cached:
                    beatmap_raw = cached
            if beatmap_raw is None:
                storage = get_storage_service()
                osz_path = f"beatmapsets/{beatmap.beatmapset_id}.osz"
                if await storage.is_exists(osz_path):
                    osz_bytes = await storage.read_file(osz_path)
                    with zipfile.ZipFile(BytesIO(osz_bytes)) as zf:
                        osu_files = [name for name in zf.namelist() if name.endswith(".osu")]
                        preferred_by_id: str | None = None
                        preferred_by_version: str | None = None
                        for name in osu_files:
                            text = zf.read(name).decode("utf-8", errors="ignore")
                            if re.search(rf"(?m)^BeatmapID\s*:\s*{beatmap_id}\s*$", text):
                                preferred_by_id = text
                                break
                            if beatmap.version and re.search(
                                rf"(?m)^Version\s*:\s*{re.escape(beatmap.version)}\s*$", text
                            ):
                                preferred_by_version = text
                        beatmap_raw = preferred_by_id or preferred_by_version
                        if beatmap_raw is None and osu_files:
                            beatmap_raw = zf.read(osu_files[0]).decode("utf-8", errors="ignore")
                    if beatmap_raw:
                        cache_expire = settings.beatmap_cache_expire_hours * 60 * 60
                        await redis.set(cache_key, beatmap_raw, ex=cache_expire)
        if beatmap_raw is None:
            beatmap_raw = await fetcher.get_or_fetch_beatmap_raw(redis, beatmap_id)
    except Exception as e:
        from app.fetcher.beatmap_raw import NoBeatmapError
        if raise_when_not_found and isinstance(e, NoBeatmapError):
            raise
        logger.error(f"Failed to fetch beatmap {beatmap_id}: {e}")
        return 0, False

    # åœ¨èŽ·å–æ–‡ä»¶çš„åŒæ—¶ï¼Œå¯ä»¥æ£€æŸ¥å¯ç–‘beatmap
    if settings.suspicious_score_check:
        try:
            # å°†å¯ç–‘æ£€æŸ¥ä¹Ÿç§»åˆ°çº¿ç¨‹æ± ä¸­æ‰§è¡Œ
            def _check_suspicious():
                return is_suspicious_beatmap(beatmap_raw)

            loop = asyncio.get_event_loop()
            is_sus = await loop.run_in_executor(None, _check_suspicious)
            if is_sus:
                session.add(BannedBeatmaps(
                    beatmap_id=beatmap_id,
                    source="auto_policy",
                    reason="suspicious beatmap structure during prefetch pp calculation",
                ))
                logger.warning(f"Beatmap {beatmap_id} is suspicious, banned")
                return 0, True
        except Exception:
            logger.exception(f"Error checking if beatmap {beatmap_id} is suspicious")

    # è°ƒç”¨å·²ä¼˜åŒ–çš„PPè®¡ç®—å‡½æ•°
    return await calculate_pp(score, beatmap_raw, session, calculator_override=calculator_override), True


# https://osu.ppy.sh/wiki/Gameplay/Score/Total_score
def calculate_level_to_score(n: int) -> float:
    if n <= 100:
        return 5000 / 3 * (4 * n**3 - 3 * n**2 - n) + 1.25 * 1.8 ** (n - 60)
    else:
        return 26931190827 + 99999999999 * (n - 100)


# https://github.com/ppy/osu-queue-score-statistics/blob/4bdd479530408de73f3cdd95e097fe126772a65b/osu.Server.Queues.ScoreStatisticsProcessor/Processors/TotalScoreProcessor.cs#L70-L116
def calculate_score_to_level(total_score: int) -> float:
    to_next_level = [
        30000,
        100000,
        210000,
        360000,
        550000,
        780000,
        1050000,
        1360000,
        1710000,
        2100000,
        2530000,
        3000000,
        3510000,
        4060000,
        4650000,
        5280000,
        5950000,
        6660000,
        7410000,
        8200000,
        9030000,
        9900000,
        10810000,
        11760000,
        12750000,
        13780000,
        14850000,
        15960000,
        17110000,
        18300000,
        19530000,
        20800000,
        22110000,
        23460000,
        24850000,
        26280000,
        27750000,
        29260000,
        30810000,
        32400000,
        34030000,
        35700000,
        37410000,
        39160000,
        40950000,
        42780000,
        44650000,
        46560000,
        48510000,
        50500000,
        52530000,
        54600000,
        56710000,
        58860000,
        61050000,
        63280000,
        65550000,
        67860000,
        70210001,
        72600001,
        75030002,
        77500003,
        80010006,
        82560010,
        85150019,
        87780034,
        90450061,
        93160110,
        95910198,
        98700357,
        101530643,
        104401157,
        107312082,
        110263748,
        113256747,
        116292144,
        119371859,
        122499346,
        125680824,
        128927482,
        132259468,
        135713043,
        139353477,
        143298259,
        147758866,
        153115959,
        160054726,
        169808506,
        184597311,
        208417160,
        248460887,
        317675597,
        439366075,
        655480935,
        1041527682,
        1733419828,
        2975801691,
        5209033044,
        9225761479,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
        99999999999,
    ]

    remaining_score = total_score
    level = 0.0

    while remaining_score > 0:
        next_level_requirement = to_next_level[min(len(to_next_level) - 1, round(level))]
        level += min(1, remaining_score / next_level_requirement)
        remaining_score -= next_level_requirement

    return level + 1


# https://osu.ppy.sh/wiki/Performance_points/Weighting_system
def calculate_pp_weight(index: int) -> float:
    return math.pow(0.95, index)


def calculate_weighted_pp(pp: float, index: int) -> float:
    return calculate_pp_weight(index) * pp if pp > 0 else 0.0


def calculate_weighted_acc(acc: float, index: int) -> float:
    return calculate_pp_weight(index) * acc if acc > 0 else 0.0


# å¤§è‡´ç®—æ³•æ¥è‡ª https://github.com/MaxOhn/rosu-pp/blob/main/src/model/beatmap/suspicious.rs


class Threshold(int, Enum):
    # è°±é¢å¼‚å¸¸å¸¸é‡
    NOTES_THRESHOLD = 500000  # é™¤ taiko ä»¥å¤–ä»»ä½•æ¨¡å¼çš„ç‰©ä»¶æ•°é‡
    TAIKO_THRESHOLD = 30000  # taiko æ¨¡å¼ä¸‹çš„ç‰©é‡é™åˆ¶

    NOTES_PER_1S_THRESHOLD = 200  # 3000 BPM
    NOTES_PER_10S_THRESHOLD = 500  # 600 BPM

    # è¿™ä¸ªå°ºå¯¸å·²ç»æ˜¯å¸¸è§„æ¸¸çŽ©åŒºåŸŸå¤§å°çš„ 4 å€äº† â€¦â€¦ å¦‚æžœä¸åˆé€‚é‚£å¦è¯´å§
    NOTE_POSX_THRESHOLD = 512  # x: [-512,512]
    NOTE_POSY_THRESHOLD = 384  # y: [-384,384]

    POS_ERROR_THRESHOLD = 1280 * 50  # è¶…è¿‡è¿™ä¹ˆå¤šä¸ªç‰©ä»¶ï¼ˆåŒ…æ‹¬æ»‘æ¡æŽ§åˆ¶ç‚¹ï¼‰çš„ä½ç½®æœ‰é—®é¢˜å°±æ¯™æŽ‰

    SLIDER_REPEAT_THRESHOLD = 5000


def too_dense(hit_objects: list[HitObject], per_1s: int, per_10s: int) -> bool:
    per_1s = max(1, per_1s)
    per_10s = max(1, per_10s)
    for i in range(0, len(hit_objects)):
        if len(hit_objects) > i + per_1s:
            if hit_objects[i + per_1s].start_time - hit_objects[i].start_time < 1000:
                return True
        elif len(hit_objects) > i + per_10s and hit_objects[i + per_10s].start_time - hit_objects[i].start_time < 10000:
            return True
    return False


def slider_is_sus(hit_objects: list[HitObject]) -> bool:
    for obj in hit_objects:
        if isinstance(obj, Slider):
            flag_repeat = obj.repeat_count > Threshold.SLIDER_REPEAT_THRESHOLD
            flag_pos = int(
                obj.pos.x > Threshold.NOTE_POSX_THRESHOLD
                or obj.pos.x < 0
                or obj.pos.y > Threshold.NOTE_POSY_THRESHOLD
                or obj.pos.y < 0
            )
            for point in obj.points:
                flag_pos += int(
                    point.x > Threshold.NOTE_POSX_THRESHOLD
                    or point.x < 0
                    or point.y > Threshold.NOTE_POSY_THRESHOLD
                    or point.y < 0
                )
            if flag_pos or flag_repeat:
                return True
    return False


def is_2b(hit_objects: list[HitObject]) -> bool:
    return any(hit_objects[i] == hit_objects[i + 1].start_time for i in range(0, len(hit_objects) - 1))


def _normalize_colours_section(content: str) -> str:
    """Normalize malformed [Colours] entries like `Combo1:255,0,0` to `Combo1 : 255,0,0`."""
    lines = content.splitlines()
    in_colours = False
    out: list[str] = []

    for line in lines:
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_colours = stripped.lower() == "[colours]"
            out.append(line)
            continue

        if in_colours and stripped and not stripped.startswith("//") and ":" in line and " : " not in line:
            key, value = line.split(":", 1)
            line = f"{key.strip()} : {value.strip()}"

        out.append(line)

    return "\n".join(out)


def is_suspicious_beatmap(content: str) -> bool:
    try:
        osufile = OsuFile(content=content.encode("utf-8")).parse_file()
    except Exception:
        # Some beatmaps contain non-standard [Colours] formatting that osupyparser
        # can't parse directly. Try once with normalized colours.
        try:
            normalized = _normalize_colours_section(content)
            osufile = OsuFile(content=normalized.encode("utf-8")).parse_file()
        except Exception:
            # Don't fail PP calculation because suspicious-check parser is strict.
            return False

    if osufile.hit_objects[-1].start_time - osufile.hit_objects[0].start_time > 24 * 60 * 60 * 1000:
        return True
    if osufile.mode == int(GameMode.TAIKO):
        if len(osufile.hit_objects) > Threshold.TAIKO_THRESHOLD:
            return True
    elif len(osufile.hit_objects) > Threshold.NOTES_THRESHOLD:
        return True
    match osufile.mode:
        case int(GameMode.OSU):
            return (
                too_dense(
                    osufile.hit_objects,
                    Threshold.NOTES_PER_1S_THRESHOLD,
                    Threshold.NOTES_PER_10S_THRESHOLD,
                )
                or slider_is_sus(osufile.hit_objects)
                or is_2b(osufile.hit_objects)
            )
        case int(GameMode.TAIKO):
            return too_dense(
                osufile.hit_objects,
                Threshold.NOTES_PER_1S_THRESHOLD * 2,
                Threshold.NOTES_PER_10S_THRESHOLD * 2,
            ) or is_2b(osufile.hit_objects)
        case int(GameMode.FRUITS):
            return slider_is_sus(osufile.hit_objects) or is_2b(osufile.hit_objects)
        case int(GameMode.MANIA):
            keys_per_hand = max(1, int(osufile.cs / 2))
            per_1s = Threshold.NOTES_PER_1S_THRESHOLD * keys_per_hand
            per_10s = Threshold.NOTES_PER_10S_THRESHOLD * keys_per_hand
            return too_dense(osufile.hit_objects, per_1s, per_10s)
    return False
