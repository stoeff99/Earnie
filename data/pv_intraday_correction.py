"""PV fog correction (intraday nowcast) — live planning only.

High fog (Hochnebel) is missed by every PV forecast (Solcast, forecast.solar, MeteoSwiss
ICON); ICON even dissolves it hours too early. The weather station's global radiation
(``sens_solar_radiation``, W/m², e.g. LoxBerry Weather4Lox ``Weather/cur/sr`` mapped in
EHAL-Com → MQTT) shows it directly:

1. **Regime** — clearness index ``k = GHI_measured / GHI_clearsky`` (Haurwitz clear sky at
   the house location), mean over the last 30 min. ``k < fog_clearness_max`` ⇒ fog.
2. **Magnitude** — in fog: ``f = PV_measured / PV_forecast(now)``, clamped to
   ``[min_factor, 1]``. In fog the plant is far below any curtailment, so measured PV is
   the plant's own answer in its own units (no clear-sky PV model needed).
3. **Apply** — today's remaining slots:
   ``PV(slot) · (f + (1 − f) · min(1, hours_ahead / fade_hours))``; tomorrow untouched.
   Each cycle recomputes, so a clearing sky lifts the correction within one cycle.

Only corrects downward. Missing or stale radiation / PV: the forecast stays unchanged and a
warning is logged. Spec: ``docs/dev/pv-fog-correction.md``.
"""
from __future__ import annotations

import json
import logging
import math
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

logger = logging.getLogger(__name__)

PROFILE_KEY = "pv_intraday_correction"
RADIATION_EHAL_ID = "sens_solar_radiation"
# Below this sun elevation the clear-sky model and the sensor's cosine error dominate.
MIN_SUN_ELEVATION_DEG = 8.0
# Clearness is averaged over this window (single clouds in broken sky).
AVERAGE_WINDOW = timedelta(minutes=30)
# Forecast below this (kW) at the current slot: no ratio (dawn, dusk).
MIN_FORECAST_KW = 0.1
_STATE_FILENAME = "pv_intraday_correction.json"

# Proposed by the configurator; the profile must state every value (no hidden defaults).
PROPOSAL: dict[str, float] = {
    "fog_clearness_max": 0.35,
    "fade_hours": 4.0,
    "min_factor": 0.05,
    "max_sensor_age_min": 15.0,
}
_LIMITS: dict[str, tuple[float, float]] = {
    "fog_clearness_max": (0.05, 0.9),
    "fade_hours": (0.5, 24.0),
    "min_factor": (0.0, 1.0),
    "max_sensor_age_min": (1.0, 120.0),
}


# --- profile fields -------------------------------------------------------------------------


def normalize_correction_fields(raw: dict, *, label: str) -> dict[str, Any]:
    """``{PROFILE_KEY: {...}}`` of a raw house profile, or {} when the block is absent."""
    block = raw.get(PROFILE_KEY) if isinstance(raw, dict) else None
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise ValueError(f"{label}: {PROFILE_KEY} muss ein Objekt sein.")
    out: dict[str, Any] = {"enabled": bool(block.get("enabled", False))}
    for key, (low, high) in _LIMITS.items():
        if key not in block or block[key] is None:
            raise ValueError(f"{label}: {PROFILE_KEY}.{key} fehlt.")
        try:
            value = float(block[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}: {PROFILE_KEY}.{key} ist keine Zahl.") from exc
        if not low <= value <= high:
            raise ValueError(
                f"{label}: {PROFILE_KEY}.{key}={value:g} außerhalb {low:g}…{high:g}."
            )
        out[key] = value
    return {PROFILE_KEY: out}


def stored_correction_fields(carrier: dict | None) -> dict[str, Any]:
    """The profile block as stored; {} without one."""
    if not isinstance(carrier, dict) or not isinstance(carrier.get(PROFILE_KEY), dict):
        return {}
    return {PROFILE_KEY: dict(carrier[PROFILE_KEY])}


@dataclass(frozen=True)
class CorrectionSettings:
    fog_clearness_max: float
    fade_hours: float
    min_factor: float
    max_sensor_age_min: float

    @classmethod
    def from_profile(cls, profile: dict | None) -> "CorrectionSettings | None":
        block = profile.get(PROFILE_KEY) if isinstance(profile, dict) else None
        if not isinstance(block, dict) or not block.get("enabled"):
            return None
        return cls(**{key: float(block[key]) for key in _LIMITS})


# --- physics --------------------------------------------------------------------------------


def clearsky_ghi_wm2(sun_elevation_deg: float) -> float:
    """Haurwitz clear-sky global horizontal irradiance (W/m²); 0 with the sun down."""
    if sun_elevation_deg <= 0.0:
        return 0.0
    sin_h = math.sin(math.radians(sun_elevation_deg))
    return 1098.0 * sin_h * math.exp(-0.057 / sin_h)


def fade_factor(f: float, hours_ahead: float, fade_hours: float) -> float:
    """Correction at ``hours_ahead``: ``f`` now, back to 1 after ``fade_hours``."""
    weight = min(1.0, max(0.0, hours_ahead) / fade_hours)
    return f + (1.0 - f) * weight


# --- clearness history (smoothing across cycles) --------------------------------------------


def _state_path() -> str:
    from runtime_store.persist_paths import runtime_path

    return runtime_path(_STATE_FILENAME)


def _load_samples() -> list[tuple[datetime, float]]:
    path = _state_path()
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
        return [
            (datetime.fromisoformat(item["ts"]), float(item["k"]))
            for item in doc.get("samples", [])
        ]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        logger.warning("PV-Nebelkorrektur: %s nicht lesbar (%s) — Mittel neu.", path, exc)
        return []


def _save_samples(samples: list[tuple[datetime, float]]) -> None:
    path = _state_path()
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(
                {"samples": [{"ts": ts.isoformat(), "k": round(k, 4)} for ts, k in samples]},
                handle,
            )
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("PV-Nebelkorrektur: %s nicht geschrieben (%s).", path, exc)


def averaged_clearness(now_utc: datetime, k_now: float) -> float:
    """Mean clearness over the last 30 min including ``k_now`` (stored across cycles)."""
    cutoff = now_utc - AVERAGE_WINDOW
    samples = [(ts, k) for ts, k in _load_samples() if cutoff <= ts <= now_utc]
    samples.append((now_utc, k_now))
    _save_samples(samples)
    return sum(k for _, k in samples) / len(samples)


# --- reading the inputs ---------------------------------------------------------------------


@dataclass(frozen=True)
class Radiation:
    wm2: float
    age_s: float


def read_radiation(now_utc: datetime) -> Radiation | None:
    """Latest ``sens_solar_radiation`` push (MQTT topic map or Loxone push); None if absent."""
    from runtime_store import ehal_push_inbox as inbox

    row = inbox.memory_snapshot().get(RADIATION_EHAL_ID)
    if not isinstance(row, dict) or row.get("value") is None or not row.get("last_ts"):
        return None
    last = datetime.fromisoformat(str(row["last_ts"]))
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    return Radiation(wm2=float(row["value"]), age_s=(now_utc - last).total_seconds())


def read_measured_pv_kw() -> float | None:
    from integrations import ehal_live

    live = ehal_live.read_live_power_kw()
    if live is None or live.get("pv") is None:
        return None
    return max(0.0, float(live["pv"]))


# --- correction -----------------------------------------------------------------------------


@dataclass
class CorrectionResult:
    applied: bool
    reason: str
    warn: bool = False  # an input is missing: logged as WARNING
    # The measurement decided today (fog or clear): the ICON fog check leaves today alone.
    measured: bool = False
    factor: float = 1.0
    clearness: float | None = None
    kwh_before: float = 0.0
    kwh_after: float = 0.0


def correct_forecast(
    by_system: dict[str, list[float]],
    target_hours: list[datetime],
    *,
    settings: CorrectionSettings,
    now: datetime,
    latitude: float,
    longitude: float,
    radiation: Radiation | None,
    measured_pv_kw: float | None,
    clearness_average=averaged_clearness,
) -> tuple[dict[str, list[float]], CorrectionResult]:
    """Corrected per-system forecast and what was done. ``now`` and slots are tz-aware."""
    from data.solar_horizon import sun_position

    unchanged = by_system
    now_utc = now.astimezone(timezone.utc)
    elevation, _ = sun_position(latitude, longitude, now_utc)
    if elevation < MIN_SUN_ELEVATION_DEG:
        return unchanged, CorrectionResult(False, f"Sonne {elevation:.0f}° (< {MIN_SUN_ELEVATION_DEG:g}°)")
    if radiation is None:
        return unchanged, CorrectionResult(False, f"kein Wert für {RADIATION_EHAL_ID}", warn=True)
    if radiation.age_s > settings.max_sensor_age_min * 60.0:
        return unchanged, CorrectionResult(
            False, f"{RADIATION_EHAL_ID} {radiation.age_s / 60:.0f} min alt", warn=True
        )
    clear = clearsky_ghi_wm2(elevation)
    k_now = radiation.wm2 / clear
    k_avg = clearness_average(now_utc, k_now)
    detail = f"{radiation.wm2:.0f}/{clear:.0f} W/m², k={k_now:.2f}, Mittel {k_avg:.2f}"
    if k_avg >= settings.fog_clearness_max:
        return unchanged, CorrectionResult(
            False, f"kein Nebel ({detail})", clearness=k_avg, measured=True
        )

    forecast_now = sum(float(series[0]) for series in by_system.values() if series)
    if forecast_now < MIN_FORECAST_KW:
        return unchanged, CorrectionResult(
            False, f"Nebel ({detail}), Prognose jetzt {forecast_now:.2f} kW", clearness=k_avg
        )
    if measured_pv_kw is None:
        return unchanged, CorrectionResult(
            False, f"Nebel ({detail}), aber keine gemessene PV-Leistung", warn=True, clearness=k_avg
        )
    factor = min(1.0, max(settings.min_factor, measured_pv_kw / forecast_now))

    tz = now.tzinfo
    today = now.date()
    durations = _slot_hours(target_hours)
    corrected: dict[str, list[float]] = {}
    before = after = 0.0
    for sid, series in by_system.items():
        values = list(series)
        for idx, slot in enumerate(target_hours):
            local = slot.astimezone(tz) if slot.tzinfo is not None else slot.replace(tzinfo=tz)
            if local.date() != today:
                continue
            hours_ahead = (local - now).total_seconds() / 3600.0
            scaled = round(float(values[idx]) * fade_factor(factor, hours_ahead, settings.fade_hours), 3)
            before += float(values[idx]) * durations[idx]
            after += scaled * durations[idx]
            values[idx] = scaled
        corrected[sid] = values
    return corrected, CorrectionResult(
        True,
        measured=True,
        reason=f"Nebel ({detail}), PV {measured_pv_kw:.2f} / Prognose {forecast_now:.2f} kW",
        factor=factor,
        clearness=k_avg,
        kwh_before=before,
        kwh_after=after,
    )


def _slot_hours(target_hours: list[datetime]) -> list[float]:
    out: list[float] = []
    for idx, start in enumerate(target_hours):
        if idx + 1 < len(target_hours):
            step = target_hours[idx + 1] - start
        elif idx > 0:
            step = start - target_hours[idx - 1]
        else:
            step = timedelta(minutes=15)
        out.append(step.total_seconds() / 3600.0)
    return out


def apply_live_correction(
    by_system: dict[str, list[float]], target_hours: list[datetime]
) -> tuple[dict[str, list[float]], bool]:
    """Live entry point: reads profile, radiation and PV; logs one line per cycle.

    Returns the forecast and whether a measurement decided today (fog or clear).
    """
    import config
    from runtime_store.planning_clock import planning_now
    from runtime_store.shadow.mode import is_shadow_mode
    from zoneinfo import ZoneInfo

    profile = config.get_resolved_runtime_settings().get("_house_profile")
    settings = CorrectionSettings.from_profile(profile)
    if settings is None or not by_system or not target_hours:
        return by_system, False
    if is_shadow_mode():
        logger.info("PV-Nebelkorrektur: im Shadow-Modus aus (liest Live-Werte).")
        return by_system, False
    now = planning_now(ZoneInfo(config.get_planning_timezone()))
    radiation = read_radiation(now.astimezone(timezone.utc))
    measured = read_measured_pv_kw()
    corrected, result = correct_forecast(
        by_system,
        target_hours,
        settings=settings,
        now=now,
        latitude=float(config.get("LATITUDE", cast=float)),
        longitude=float(config.get("LONGITUDE", cast=float)),
        radiation=radiation,
        measured_pv_kw=measured,
    )
    from data.pv_fog_status import record_intraday

    record_intraday(now, result)
    if result.applied:
        logger.info(
            "PV-Nebelkorrektur: %s → Faktor %.2f (zurück zur Prognose über %g h), "
            "Rest heute %.1f → %.1f kWh.",
            result.reason,
            result.factor,
            settings.fade_hours,
            result.kwh_before,
            result.kwh_after,
        )
    elif result.warn:
        logger.warning("PV-Nebelkorrektur: %s — Prognose unverändert.", result.reason)
    else:
        logger.info("PV-Nebelkorrektur: %s — Prognose unverändert.", result.reason)
    return corrected, result.measured
