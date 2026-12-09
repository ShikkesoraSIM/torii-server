import hashlib
import json
import math
from typing import Any, Literal, NotRequired, TypedDict

from app.config import settings as app_settings
from app.log import log
from app.path import CONFIG_DIR, STATIC_DIR

from pydantic import ConfigDict, Field, create_model
from pydantic.main import BaseModel


class APIMod(TypedDict):
    acronym: str
    settings: NotRequired[dict[str, bool | float | str | int]]


# https://github.com/ppy/osu-api/wiki#mods
API_MOD_TO_LEGACY: dict[str, int] = {
    "NF": 1 << 0,  # No Fail
    "EZ": 1 << 1,  # Easy
    "TD": 1 << 2,  # Touch Device
    "HD": 1 << 3,  # Hidden
    "HR": 1 << 4,  # Hard Rock
    "SD": 1 << 5,  # Sudden Death
    "DT": 1 << 6,  # Double Time
    "RX": 1 << 7,  # Relax
    "HT": 1 << 8,  # Half Time
    "NC": 1 << 9,  # Nightcore
    "FL": 1 << 10,  # Flashlight
    "AT": 1 << 11,  # Autoplay
    "SO": 1 << 12,  # Spun Out
    "AP": 1 << 13,  # Auto Pilot
    "PF": 1 << 14,  # Perfect
    "4K": 1 << 15,  # 4K
    "5K": 1 << 16,  # 5K
    "6K": 1 << 17,  # 6K
    "7K": 1 << 18,  # 7K
    "8K": 1 << 19,  # 8K
    "FI": 1 << 20,  # Fade In
    "RD": 1 << 21,  # Random
    "CN": 1 << 22,  # Cinema
    "TP": 1 << 23,  # Target Practice
    "9K": 1 << 24,  # 9K
    "CO": 1 << 25,  # Key Co-op
    "1K": 1 << 26,  # 1K
    "3K": 1 << 27,  # 3K
    "2K": 1 << 28,  # 2K
    "SV2": 1 << 29,  # ScoreV2
    "MR": 1 << 30,  # Mirror
}
LEGACY_MOD_TO_API_MOD = {}
for k, v in API_MOD_TO_LEGACY.items():
    LEGACY_MOD_TO_API_MOD[v] = APIMod(acronym=k, settings={})
API_MOD_TO_LEGACY["NC"] |= API_MOD_TO_LEGACY["DT"]
API_MOD_TO_LEGACY["PF"] |= API_MOD_TO_LEGACY["SD"]


# see static/mods.json
class Settings(TypedDict):
    Name: str
    Type: str
    Label: str
    Description: str


class Mod(TypedDict):
    Acronym: str
    Name: str
    Description: str
    Type: str
    Settings: list[Settings]
    IncompatibleMods: list[str]
    RequiresConfiguration: bool
    UserPlayable: bool
    ValidForMultiplayer: bool
    ValidForFreestyleAsRequiredMod: bool
    ValidForMultiplayerAsFreeMod: bool
    AlwaysValidForSubmission: bool


API_MODS: dict[Literal[0, 1, 2, 3], dict[str, Mod]] = {}


def init_mods():
    mods_file = STATIC_DIR / "mods.json"
    raw_mods = json.loads(mods_file.read_text(encoding="utf-8"))
    for ruleset in raw_mods:
        ruleset_mods = {}
        for mod in ruleset["Mods"]:
            ruleset_mods[mod["Acronym"]] = mod
        API_MODS[ruleset["RulesetID"]] = ruleset_mods


def int_to_mods(mods: int) -> list[APIMod]:
    mod_list = []
    for mod in range(31):
        if mods & (1 << mod):
            mod_list.append(LEGACY_MOD_TO_API_MOD[(1 << mod)])
    if mods & (1 << 14):
        mod_list.remove(LEGACY_MOD_TO_API_MOD[(1 << 5)])
    if mods & (1 << 9):
        mod_list.remove(LEGACY_MOD_TO_API_MOD[(1 << 6)])
    return mod_list


def mods_to_int(mods: list[APIMod]) -> int:
    sum_ = 0
    for mod in mods:
        sum_ |= API_MOD_TO_LEGACY.get(mod["acronym"], 0)
    return sum_


DEFAULT_RANKED_MODS = {
    0: {
        # ── Difficulty Reduction ──────────────────────────────────────────────
        "EZ": {"retries": {"type": "number", "eq": 2}},
        "NF": {},
        "HT": {"speed_change": {"type": "number", "eq": 0.75}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "DC": {"speed_change": {"type": "number", "eq": 0.75}},
        # ── Difficulty Increase ───────────────────────────────────────────────
        "HR": {},
        "SD": {
            "fail_on_slider_tail": {"check": False, "type": "boolean"},
            "restart": {"check": False, "type": "boolean"},
        },
        "PF": {"restart": {"check": False, "type": "boolean"}},
        "HD": {"only_fade_approach_circles": {"type": "boolean", "eq": False}},
        "DT": {"speed_change": {"type": "number", "eq": 1.5}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "NC": {"speed_change": {"type": "number", "eq": 1.5}},
        "FL": {
            "follow_delay": {"type": "number", "eq": 1.0},
            "size_multiplier": {"type": "number", "eq": 1.0},
            "combo_based_size": {"type": "boolean", "eq": True},
        },
        "ST": {},  # Strict Tracking — harder slider rules
        # ── Automation (gated by server flags, pass-through here) ─────────────
        # RX / AP are allowed by _mods_can_get_pp when enable_rx / enable_ap is set
        # ── Conversion / Fun mods ─────────────────────────────────────────────
        "CL": {  # Classic — allow any combo of sub-settings
            "no_slider_head_accuracy": {"check": False, "type": "boolean"},
            "classic_note_lock": {"check": False, "type": "boolean"},
            "always_play_tail_sample": {"check": False, "type": "boolean"},
            "fade_hit_circle_early": {"check": False, "type": "boolean"},
            "classic_health": {"check": False, "type": "boolean"},
        },
        "DA": {  # Difficulty Adjust — allow any settings (no hard OD floor for std)
            "circle_size": {"check": False, "type": "number"},
            "approach_rate": {"check": False, "type": "number"},
            "drain_rate": {"check": False, "type": "number"},
            "overall_difficulty": {"check": False, "type": "number"},
            "extended_limits": {"check": False, "type": "boolean"},
        },
        # ── Other existing ────────────────────────────────────────────────────
        "AC": {
            "minimum_accuracy": {"check": False, "type": "number"},
            "accuracy_judge_mode": {"check": False, "type": "string"},
            "restart": {"check": False, "type": "boolean"},
        },
        "MU": {
            "inverse_muting": {"check": False, "type": "boolean"},
            "enable_metronome": {"check": False, "type": "boolean"},
            "mute_combo_count": {"check": False, "type": "number"},
            "affects_hit_sounds": {"check": False, "type": "boolean"},
        },
        # Pitch Adjust — Torii fun mod that shifts the song's pitch up/down
        # while preserving playback speed (Frequency=N + Tempo=1/N). Pitch
        # shift in isolation doesn't change hit-object timing or judgement
        # windows, so any value within the client-side clamp is equally
        # fair — we don't lock `pitch_shift` to a specific value.
        # `extended_limits` widens the clamp from [0.5, 2.0] to [0.1, 3.0]
        # for novelty / hush-hush territory; outside the safe band BASS_FX
        # produces heavy artifacts but it's still ranked because the
        # mechanics of the play don't change. Both values are accepted
        # without further constraint (check=False) so the ranked-mods
        # validator's extra="forbid" stays satisfied.
        "PA": {"pitch_shift": {"check": False, "type": "number"}, "extended_limits": {"check": False, "type": "boolean"}},
        # Hit Sounder: Torii fun mod (osu!std only) that fires hitsounds off the
        # player's keypresses instead of off the notes, so you can mash through a
        # break like taiko. It moves audio around and nothing else: hit windows,
        # object timing and everything the difficulty calculator reads are
        # untouched, so a play with HS is exactly as hard as one without it and
        # it stays ranked. `bank` picks which sample set to mash with (an enum,
        # serialised as a string) and `use_note_samples` toggles borrowing the
        # mapper's hitsounds. Neither changes the play, so both are accepted
        # without constraint.
        "HS": {"bank": {"check": False, "type": "string"}, "use_note_samples": {"check": False, "type": "boolean"}},
        # Amplify: Torii conversion mod (osu!std only) that scales spacing
        # between objects via convex optimization while keeping rhythm,
        # slider velocities, and playfield bounds intact. Ranked because
        # performance-server runs the exact same OsuModAmplify transform.
        "AM": {
            "spacing_multiplier": {"check": False, "type": "number"},
            "space_streams": {"check": False, "type": "boolean"},
            "rotate_sliders": {"check": False, "type": "boolean"},
            "accent_angles": {"check": False, "type": "boolean"},
            "kiai_only": {"check": False, "type": "boolean"},
        },
        "TD": {},
        # VR: Torii system mod (osu!std only) which the client adds by itself once a
        # play uses a VR controller, the way TD marks plays made by touch. It says
        # how the play was made and nothing else: nothing the difficulty calculator
        # reads changes, so it stays ranked. No settings.
        "VR": {},
        "BL": {},   # Blinds
        "NS": {"hidden_combo_count": {"check": False, "type": "number"}},
        "SO": {},
        "TC": {},
        "AL": {},
        "SG": {},
    },
    1: {
        # ── Difficulty Reduction ──────────────────────────────────────────────
        "EZ": {},
        "NF": {},
        "HT": {"speed_change": {"type": "number", "eq": 0.75}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "DC": {"speed_change": {"type": "number", "eq": 0.75}},
        # ── Difficulty Increase ───────────────────────────────────────────────
        "HR": {},
        "SD": {"restart": {"check": False, "type": "boolean"}},
        "PF": {"restart": {"check": False, "type": "boolean"}},
        "HD": {},
        "DT": {"speed_change": {"type": "number", "eq": 1.5}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "NC": {"speed_change": {"type": "number", "eq": 1.5}},
        "FL": {"size_multiplier": {"type": "number", "eq": 1.0}, "combo_based_size": {"type": "boolean", "eq": True}},
        # ── Conversion / Fun mods ─────────────────────────────────────────────
        "CL": {},   # Classic
        "CS": {},   # Constant Speed
        "DA": {  # Difficulty Adjust
            "drain_rate": {"check": False, "type": "number"},
            "overall_difficulty": {"check": False, "type": "number"},
            "extended_limits": {"check": False, "type": "boolean"},
        },
        "RD": {"seed": {"check": False, "type": "number"}},  # Random
        "SR": {},   # Simplified Rhythm
        "AS": {  # Adaptive Speed
            "initial_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        "WD": {  # Wind Down
            "initial_rate": {"check": False, "type": "number"},
            "final_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        "WU": {  # Wind Up
            "initial_rate": {"check": False, "type": "number"},
            "final_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        # ── Other existing ────────────────────────────────────────────────────
        "AC": {
            "minimum_accuracy": {"check": False, "type": "number"},
            "accuracy_judge_mode": {"check": False, "type": "string"},
            "restart": {"check": False, "type": "boolean"},
        },
        "MU": {
            "inverse_muting": {"check": False, "type": "boolean"},
            "enable_metronome": {"check": False, "type": "boolean"},
            "mute_combo_count": {"check": False, "type": "number"},
            "affects_hit_sounds": {"check": False, "type": "boolean"},
        },
        # Pitch Adjust — see ruleset 0 above for rationale.
        "PA": {"pitch_shift": {"check": False, "type": "number"}, "extended_limits": {"check": False, "type": "boolean"}},
        "SG": {},
        "SW": {},
    },
    2: {
        # ── Difficulty Reduction ──────────────────────────────────────────────
        "EZ": {"retries": {"type": "number", "eq": 2}},
        "NF": {},
        "HT": {"speed_change": {"type": "number", "eq": 0.75}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "DC": {"speed_change": {"type": "number", "eq": 0.75}},
        # ── Difficulty Increase ───────────────────────────────────────────────
        "HR": {},
        "SD": {"restart": {"check": False, "type": "boolean"}},
        "PF": {"restart": {"check": False, "type": "boolean"}},
        "HD": {},
        "DT": {"speed_change": {"type": "number", "eq": 1.5}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "NC": {"speed_change": {"type": "number", "eq": 1.5}},
        "FL": {"size_multiplier": {"type": "number", "eq": 1.0}, "combo_based_size": {"type": "boolean", "eq": True}},
        # ── Conversion / Fun mods ─────────────────────────────────────────────
        "CL": {},   # Classic
        "DA": {  # Difficulty Adjust
            "circle_size": {"check": False, "type": "number"},
            "approach_rate": {"check": False, "type": "number"},
            "drain_rate": {"check": False, "type": "number"},
            "overall_difficulty": {"check": False, "type": "number"},
            "extended_limits": {"check": False, "type": "boolean"},
        },
        "MR": {},   # Mirror
        "FF": {},   # Floating Fruits
        "MF": {},   # Moving Fast
        "WD": {  # Wind Down
            "initial_rate": {"check": False, "type": "number"},
            "final_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        "WU": {  # Wind Up
            "initial_rate": {"check": False, "type": "number"},
            "final_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        # ── Other existing ────────────────────────────────────────────────────
        "AC": {
            "minimum_accuracy": {"check": False, "type": "number"},
            "accuracy_judge_mode": {"check": False, "type": "string"},
            "restart": {"check": False, "type": "boolean"},
        },
        "MU": {
            "inverse_muting": {"check": False, "type": "boolean"},
            "enable_metronome": {"check": False, "type": "boolean"},
            "mute_combo_count": {"check": False, "type": "number"},
            "affects_hit_sounds": {"check": False, "type": "boolean"},
        },
        # Pitch Adjust — see ruleset 0 above for rationale.
        "PA": {"pitch_shift": {"check": False, "type": "number"}, "extended_limits": {"check": False, "type": "boolean"}},
        "NS": {"hidden_combo_count": {"check": False, "type": "number"}},
    },
    3: {
        # ── Difficulty Reduction ──────────────────────────────────────────────
        "EZ": {"retries": {"type": "number", "eq": 2}},
        "NF": {},
        "DA": {
            "overall_difficulty": {"type": "number", "gt": 6},
            "drain_rate": {"check": False, "type": "number"},
            "extended_limits": {"check": False, "type": "boolean"},
        },
        "HT": {"speed_change": {"type": "number", "eq": 0.75}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "DC": {"speed_change": {"type": "number", "eq": 0.75}},
        "NR": {},   # No Release — reduction (easier holds)
        # ── Difficulty Increase ───────────────────────────────────────────────
        "HR": {},
        "SD": {"restart": {"check": False, "type": "boolean"}},
        "PF": {
            "require_perfect_hits": {"check": False, "type": "boolean"},
            "restart": {"check": False, "type": "boolean"},
        },
        "HD": {},
        "FI": {},   # Fade In
        "CO": {},   # Cover
        "DT": {"speed_change": {"type": "number", "eq": 1.5}, "adjust_pitch": {"check": False, "type": "boolean"}},
        "NC": {"speed_change": {"type": "number", "eq": 1.5}},
        "FL": {"size_multiplier": {"type": "number", "eq": 1.0}, "combo_based_size": {"type": "boolean", "eq": False}},
        # ── Conversion / Fun mods ─────────────────────────────────────────────
        "CL": {},   # Classic
        "CS": {},   # Constant Speed
        "DS": {},   # Dual Stages
        "HO": {},   # Hold Off
        "RD": {"seed": {"check": False, "type": "number"}},  # Random
        "AS": {  # Adaptive Speed
            "initial_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        "WD": {  # Wind Down
            "initial_rate": {"check": False, "type": "number"},
            "final_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        "WU": {  # Wind Up
            "initial_rate": {"check": False, "type": "number"},
            "final_rate": {"check": False, "type": "number"},
            "adjust_pitch": {"check": False, "type": "boolean"},
        },
        # ── Other existing ────────────────────────────────────────────────────
        "AC": {
            "minimum_accuracy": {"check": False, "type": "number"},
            "accuracy_judge_mode": {"check": False, "type": "string"},
            "restart": {"check": False, "type": "boolean"},
        },
        "MU": {
            "inverse_muting": {"check": False, "type": "boolean"},
            "enable_metronome": {"check": False, "type": "boolean"},
            "mute_combo_count": {"check": False, "type": "number"},
            "affects_hit_sounds": {"check": False, "type": "boolean"},
        },
        # Pitch Adjust — see ruleset 0 above for rationale.
        "PA": {"pitch_shift": {"check": False, "type": "number"}, "extended_limits": {"check": False, "type": "boolean"}},
        "MR": {},
        "4K": {},
        "5K": {},
        "6K": {},
        "7K": {},
        "8K": {},
        "9K": {},
        "1K": {},
        "2K": {},
        "3K": {},
        "10K": {},
    },
}
TYPE_TO_PY = {
    "number": int | float,
    "boolean": bool,
    "string": str,
}

RulesetRankedMods = dict[str, dict[str, Any]]
RankedMods = dict[int, RulesetRankedMods]
RANKED_MODS: RankedMods = {}

# Keep only the known-broken standard-family mods out of PP. Other Torii/lazer
# mods remain ranked according to ranked_mods.json so we don't silently change
# the server's mod economy.
_STD_ALWAYS_UNRANKED_MODS = frozenset(
    {
        "MG",
    }
)

_ALWAYS_ALLOW_CUSTOM_SETTINGS_MODS = frozenset(
    {
        "DC",
        "DT",
        "EZ",
        "HT",
        "NC",
    }
)


class _LegacyModSettings(BaseModel):
    enable_all_mods_pp: bool = False


def _get_mods_file_checksum() -> str:
    current_mods_file = STATIC_DIR / "mods.json"
    if not current_mods_file.exists():
        return ""
    return hashlib.md5(current_mods_file.read_bytes(), usedforsecurity=False).hexdigest()


def generate_ranked_mod_settings(enable_all: bool = False):
    ranked_mods_file = CONFIG_DIR / "ranked_mods.json"
    checksum = _get_mods_file_checksum()
    legacy_setting = _LegacyModSettings.model_validate(app_settings.model_dump())
    if not legacy_setting.enable_all_mods_pp and not enable_all:
        result = DEFAULT_RANKED_MODS
    else:
        result = {}
        for ruleset_id, ruleset_mods in API_MODS.items():
            result[ruleset_id] = {}
            for mod_acronym in ruleset_mods:
                result[ruleset_id][mod_acronym] = {}
        if not enable_all:
            log("Mod").info("ENABLE_ALL_MODS_PP is deprecated, transformed to config/ranked_mods.json")
    result["$mods_checksum"] = checksum  # pyright: ignore[reportArgumentType]
    ranked_mods_file.write_text(json.dumps(result, indent=4))


def init_ranked_mods():
    ranked_mods_file = CONFIG_DIR / "ranked_mods.json"
    if ranked_mods_file.exists():
        raw_ranked_mods = json.loads(ranked_mods_file.read_text(encoding="utf-8"))
        mods_file_checksum = raw_ranked_mods.pop("$mods_checksum", None)
        if mods_file_checksum is not None and mods_file_checksum != (current_checksum := _get_mods_file_checksum()):
            raise RuntimeError(
                f"Mods file has changed, please modify ranked_mods.json or delete it to regenerate\n"
                f"Current mods checksum: {current_checksum}"
            )
        for ruleset_id_str, mods in raw_ranked_mods.items():
            ruleset_id = int(ruleset_id_str)
            RANKED_MODS[ruleset_id] = mods
    else:
        generate_ranked_mod_settings()
        init_ranked_mods()


def _generate_model(settings: dict[str, dict[str, Any]]) -> type[BaseModel]:
    fields = {}
    for setting, validation in settings.items():
        type_ = validation.get("type")
        if type_ is None:
            raise ValueError("Type is required")
        py_type = TYPE_TO_PY.get(type_)
        if py_type is None:
            raise ValueError(f"Unknown type: {type_}")

        if validation.get("check", True) is False:
            fields[setting] = (Any, None)
        elif (const_value := validation.get("eq")) is not None:
            fields[setting] = (Literal[const_value], const_value)
        elif (some_values := validation.get("in")) is not None:
            if not isinstance(some_values, list) or len(some_values) == 0:
                raise ValueError("In must be a non-empty list")
            fields[setting] = (Literal[*some_values], some_values[0])
        else:
            copy = validation.copy()
            copy.pop("type", None)
            fields[setting] = (py_type | None, Field(default=None, **copy))
    if not fields:
        raise ValueError("No fields")
    return create_model("ModSettingsValidator", __config__=ConfigDict(extra="forbid"), **fields)


def check_settings(mod: APIMod, ranked_mods: RulesetRankedMods) -> bool:
    if (settings := ranked_mods.get(mod["acronym"])) is None:
        return False
    if settings == {}:
        return True
    model = _generate_model(settings)
    try:
        model.model_validate(mod.get("settings", {}))
        return True
    except ValueError:
        return False


def _mods_can_get_pp(ruleset_id: int, mods: list[APIMod], ranked_mods: RankedMods) -> bool:
    for mod in mods:
        # Standard, relax, and autopilot all use ruleset 0 here. Keep the pp
        # gate strict even if ranked_mods.json was generated from an overly
        # permissive default set at some point.
        if ruleset_id == 0 and mod["acronym"] in _STD_ALWAYS_UNRANKED_MODS:
            return False
        # Hard safety rule for mania: DA with OD <= 6 is always non-pp, even if
        # ranked_mods.json is permissive (e.g. generated with enable-all).
        # Torii security rule: allow DA Extended Limits within real official client
        # slider bounds, while hard-blocking impossible API payloads (e.g. CS=44,
        # AR=20, HP=20, NaN/inf) and negative AR (< 0, e.g. AR=-10 reading/DF PP exploit).
        if mod["acronym"] == "DA":
            da_cfg = mod.get("settings") or {}
            if not isinstance(da_cfg, dict):
                return False
            for _k in ("circle_size", "approach_rate", "drain_rate", "overall_difficulty", "scroll_speed"):
                _v = da_cfg.get(_k)
                if _v is None:
                    continue
                if isinstance(_v, bool) or not isinstance(_v, (int, float)) or not math.isfinite(_v):
                    return False
                if _k == "scroll_speed":
                    if _v < 0.25 or _v > 4.0:
                        return False
                elif _k == "overall_difficulty" and ruleset_id == 3:
                    # Mania Extended Limits reaches OD 15; OD <= 6 remains unranked.
                    if _v <= 6 or _v > 15:
                        return False
                else:
                    # Standard/Taiko/Catch: CS, HP, OD, and AR must stay within [0, 11] (AR < 0 blocked).
                    if _v < 0 or _v > 11:
                        return False
        if ruleset_id == 3 and mod["acronym"] == "DA":
            od_value = mod.get("settings", {}).get("overall_difficulty")
            if isinstance(od_value, (int, float)) and od_value <= 6:
                return False
        # Hard safety rule for mania: Invert is always non-pp.
        if ruleset_id == 3 and mod["acronym"] == "IN":
            return False
        # Bloom (BM) is disabled server-wide — the PP calculation is broken.
        if mod["acronym"] == "BM":
            return False
        # Wind Down (WD) is disabled server-wide for the same reason Adaptive Speed
        # ("AS") is — the mod ramps the track rate from `InitialRate` to
        # `FinalRate` over the course of the map (e.g. 2.0x → 0.5x), but the
        # difficulty / PP calculator runs against the base beatmap rate only.
        # A player can wind from 2.0 down to 0.5 (effective average rate well
        # below 1.0) and have the result scored as if they played at base
        # rate — gaining PP from an effectively easier play. Until lazer
        # grows realtime / rate-window-aware diffcalc, WindDown stays
        # unranked across every ruleset. WindUp ("WU") is fine because it
        # only makes the play HARDER than baseline, never easier.
        if mod["acronym"] == "WD":
            return False
        # adaptive speed (AS): la velocidad de la pista sigue al jugador en tiempo
        # real y el diffcalc la mide una sola vez, al rate base. estaba bloqueado
        # solo en std (ruleset 0, _STD_ALWAYS_UNRANKED_MODS), asi que en taiko y
        # mania pagaba pp entero: un 1.8k y un 2.5k en mania con initial_rate 2.0
        # (sep 2026). server-wide, igual que WD.
        if mod["acronym"] == "AS":
            return False
        # constant speed (CS) en taiko y mania: le saca al mapa los cambios de
        # scroll con los que fue rateado y el diffcalc no lo descuenta. medido
        # contra el perf-server de prod sobre FUWANITY: CS aporta 0.000 al SR,
        # con y sin el resto de los mods. osu! oficial lo tiene unranked por esto
        # y el cliente ya lo muestra unranked (Mod.Ranked default false); el
        # server era el unico que le pagaba pp. caso real: 118 scores y 18.7k pp
        # de taiko en tres dias.
        if ruleset_id in {1, 3} and mod["acronym"] == "CS":
            return False
        if app_settings.enable_rx and mod["acronym"] == "RX" and ruleset_id in {0, 1, 2}:
            continue
        if app_settings.enable_ap and mod["acronym"] == "AP" and ruleset_id == 0:
            continue
        # Torii intentionally ranks custom rate/EZ variants. The PP calculator
        # receives the actual settings, so validation should not force vanilla
        # lazer values here.
        if mod["acronym"] in _ALWAYS_ALLOW_CUSTOM_SETTINGS_MODS:
            continue
        check_settings_result = check_settings(mod, ranked_mods.get(ruleset_id, {}))
        if not check_settings_result:
            return False
    return True


def mods_can_get_pp_vanilla(ruleset_id: int, mods: list[APIMod]) -> bool:
    return _mods_can_get_pp(ruleset_id, mods, DEFAULT_RANKED_MODS)


def mods_can_get_pp(ruleset_id: int, mods: list[APIMod]) -> bool:
    return _mods_can_get_pp(ruleset_id, mods, RANKED_MODS)


def mod_to_save(mods: list[APIMod]) -> list[str]:
    s = list({mod["acronym"] for mod in mods})
    s.sort()
    return s


def get_speed_rate(mods: list[APIMod]):
    rate = 1.0
    for mod in mods:
        if mod["acronym"] in {"DT", "NC", "HT", "DC"}:
            rate *= mod.get("settings", {}).get("speed_change", 1.0)  # pyright: ignore[reportOperatorIssue]
    return rate


def get_available_mods(ruleset_id: int, required_mods: list[APIMod]) -> list[APIMod]:
    if ruleset_id not in API_MODS:
        return []

    ruleset_mods = API_MODS[ruleset_id]
    required_mod_acronyms = {mod["acronym"] for mod in required_mods}

    incompatible_mods = set()
    for mod_acronym in required_mod_acronyms:
        if mod_acronym in ruleset_mods:
            incompatible_mods.update(ruleset_mods[mod_acronym]["IncompatibleMods"])

    available_mods = []
    for mod_acronym, mod_data in ruleset_mods.items():
        if mod_acronym in required_mod_acronyms:
            continue

        if mod_acronym in incompatible_mods:
            continue

        if any(required_acronym in mod_data["IncompatibleMods"] for required_acronym in required_mod_acronyms):
            continue

        if mod_data.get("UserPlayable", False):
            available_mods.append(mod_acronym)

    return [APIMod(acronym=acronym) for acronym in available_mods]
