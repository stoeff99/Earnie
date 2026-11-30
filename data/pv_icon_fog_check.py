"""ICON fog check: cap the PV forecast in hours where MeteoSwiss ICON expects fog.

Solcast / forecast.solar stay the PV source. MeteoSwiss ICON (Open-Meteo
``models=meteoswiss_icon_seamless``) only decides **which hours are fog hours**; there the
forecast is capped at ICON's own fog value:

    fog hour:  cloud(h) ≥ fog_cloud_pct, cloud = max(low, mid) or total (``cloud_layers``)
    PV(h)    = min(PV_forecast(h), GTI(h)/1000 × kWp × fog_factor)

- ``GTI(h)``: ``global_tilted_irradiance`` for the plane is the mean of the preceding hour,
  so hour ``h`` takes the value stamped ``h + 1``; with a manual horizon the beam is removed
  while the sun is behind it. Cloud cover is instantaneous: hour ``h`` takes the mean of the
  stamps ``h`` and ``h + 1``.
- ``hold_rest_of_day``: ICON dissolves fog too early (29.11.2026: fog all afternoon, ICON
  clear from 12:00). A day whose fog starts before noon counts as fog until sunset.
- Today, once the weather-station correction has a measurement (``pv_intraday_correction``),
  measurement rules and this check leaves today alone.

ICON reaches about 4½ days; later hours stay unchanged. A failed request: forecast unchanged,
WARNING. Spec: ``docs/dev/pv-fog-correction.md`` (step 2).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from runtime_store.planning_clock import cache_entry_fresh

logger = logging.getLogger(__name__)

PROFILE_KEY = "pv_icon_fog_check"
MODEL = "meteoswiss_icon_seamless"
TILTED_VAR = "global_tilted_irradiance"
LOW_VAR = "cloud_cover_low"
MID_VAR = "cloud_cover_mid"
TOTAL_VAR = "cloud_cover"
LAYERS_LOW_MID = "low_mid"
LAYERS_TOTAL = "total"
CLOUD_LAYERS = (LAYERS_LOW_MID, LAYERS_TOTAL)
# Fog that starts before this local hour holds for the rest of the day (hold_rest_of_day).
MORNING_END_HOUR = 12
_CACHE_TTL_S = 30 * 60.0
_CACHE: dict[tuple, tuple[float, dict[datetime, "IconHour"]]] = {}

PROPOSAL: dict[str, Any] = {
    "fog_factor": 0.15,
    "fog_cloud_pct": 90.0,
    "cloud_layers": LAYERS_LOW_MID,
    "hold_rest_of_day": True,
}


# --- profile fields -------------------------------------------------------------------------


def normalize_fog_check_fields(raw: dict, *, label: str) -> dict[str, Any]:
    """``{PROFILE_KEY: {...}}`` of a raw house profile, or {} without the block."""
    block = raw.get(PROFILE_KEY) if isinstance(raw, dict) else None
    if block is None:
        return {}
    if not isinstance(block, dict):
        raise ValueError(f"{label}: {PROFILE_KEY} muss ein Objekt sein.")
    for key in PROPOSAL:
        if key not in block or block[key] is None:
            raise ValueError(f"{label}: {PROFILE_KEY}.{key} fehlt.")
    out: dict[str, Any] = {"enabled": bool(block.get("enabled", False))}
    for key, low, high in (("fog_factor", 0.0, 1.0), ("fog_cloud_pct", 0.0, 100.0)):
        try:
            value = float(block[key])
        except (TypeError, ValueError) as exc:
            raise ValueError(f"{label}: {PROFILE_KEY}.{key} ist keine Zahl.") from exc
        if not low <= value <= high:
            raise ValueError(f"{label}: {PROFILE_KEY}.{key}={value:g} außerhalb {low:g}…{high:g}.")
        out[key] = value
    layers = str(block["cloud_layers"]).strip()
    if layers not in CLOUD_LAYERS:
        raise ValueError(
            f"{label}: {PROFILE_KEY}.cloud_layers '{layers}' unbekannt "
            f"(erlaubt: {', '.join(CLOUD_LAYERS)})."
        )
    out["cloud_layers"] = layers
    if not isinstance(block["hold_rest_of_day"], bool):
        raise ValueError(f"{label}: {PROFILE_KEY}.hold_rest_of_day muss true oder false sein.")
    out["hold_rest_of_day"] = block["hold_rest_of_day"]
    return {PROFILE_KEY: out}


def stored_fog_check_fields(carrier: dict | None) -> dict[str, Any]:
    if not isinstance(carrier, dict) or not isinstance(carrier.get(PROFILE_KEY), dict):
        return {}
    return {PROFILE_KEY: dict(carrier[PROFILE_KEY])}


@dataclass(frozen=True)
class FogCheckSettings:
    fog_factor: float
    fog_cloud_pct: float
    cloud_layers: str
    hold_rest_of_day: bool

    @classmethod
    def from_profile(cls, profile: dict | None) -> "FogCheckSettings | None":
        block = profile.get(PROFILE_KEY) if isinstance(profile, dict) else None
        if not isinstance(block, dict) or not block.get("enabled"):
            return None
        return cls(
            fog_factor=float(block["fog_factor"]),
            fog_cloud_pct=float(block["fog_cloud_pct"]),
            cloud_layers=str(block["cloud_layers"]),
            hold_rest_of_day=bool(block["hold_rest_of_day"]),
        )


# --- ICON hours -----------------------------------------------------------------------------


@dataclass(frozen=True)
class IconHour:
    """One local wall-clock hour [h, h+1)."""

    gti_wm2: float
    low_pct: float
    mid_pct: float
    total_pct: float

    def cloud_pct(self, layers: str) -> float:
        if layers == LAYERS_TOTAL:
            return self.total_pct
        return max(self.low_pct, self.mid_pct)


def hours_from_payload(payload: dict, *, timezone: str) -> dict[datetime, IconHour]:
    """Local wall-clock hours from a ``timezone=UTC`` hourly payload (nulls end the series)."""
    from data.outdoor_forecast import _utc_stamps_to_local_naive

    hourly = payload.get("hourly") if isinstance(payload, dict) else None
    if not isinstance(hourly, dict):
        raise ValueError("Open-Meteo ICON: Antwort ohne hourly-Block.")
    times = list(hourly.get("time") or [])
    series = {var: list(hourly.get(var) or []) for var in (TILTED_VAR, LOW_VAR, MID_VAR, TOTAL_VAR)}
    if not times or any(len(values) != len(times) for values in series.values()):
        raise ValueError("Open-Meteo ICON: hourly-Reihen unvollständig.")
    stamps = _utc_stamps_to_local_naive(times, timezone)
    by_var: dict[str, dict[datetime, list[float]]] = {var: {} for var in series}
    for idx, stamp in enumerate(stamps):
        for var, values in series.items():
            if values[idx] is not None:
                by_var[var].setdefault(stamp, []).append(float(values[idx]))

    def mean(values: list[float]) -> float:
        return sum(values) / len(values)

    def cloud(var: str, hour: datetime, stamp: datetime) -> float | None:
        start, end = by_var[var].get(hour), by_var[var].get(stamp)
        if start is None or end is None:
            return None
        return (mean(start) + mean(end)) / 2.0

    out: dict[datetime, IconHour] = {}
    for stamp in sorted(by_var[TILTED_VAR]):
        hour = stamp - timedelta(hours=1)
        low, mid, total = (cloud(var, hour, stamp) for var in (LOW_VAR, MID_VAR, TOTAL_VAR))
        if low is None or mid is None or total is None:
            continue
        out[hour] = IconHour(mean(by_var[TILTED_VAR][stamp]), low, mid, total)
    return out


def _trim_to_complete(payload: dict, variables: tuple[str, ...]) -> dict:
    """Payload cut before the first stamp where any of ``variables`` is null (shading needs numbers)."""
    hourly = payload.get("hourly") if isinstance(payload, dict) else None
    if not isinstance(hourly, dict):
        return payload
    end = len(hourly.get("time") or [])
    for var in variables:
        for idx, value in enumerate(list(hourly.get(var) or [])[:end]):
            if value is None:
                end = idx
                break
    trimmed = {key: (list(val)[:end] if isinstance(val, list) else val) for key, val in hourly.items()}
    return {**payload, "hourly": trimmed}


def fetch_icon_hours(
    *, lat: float, lon: float, tilt: float, azimuth: float, start: datetime, hours: int, shading
) -> dict[datetime, IconHour]:
    """ICON hours for one plane (cached 30 min); keys are local naive wall-clock hours."""
    import config
    from data import opendata_session
    from data.outdoor_forecast import _required_forecast_days, _shadow_transport
    from opendata import open_meteo

    tilt_i, azimuth_i = int(round(float(tilt))), int(round(float(azimuth)))
    forecast_days = _required_forecast_days(start, max(1, hours))
    key = (
        round(float(lat), 4), round(float(lon), 4), tilt_i, azimuth_i, forecast_days,
        shading.token() if shading is not None else "",
    )
    cached = _CACHE.get(key)
    now_epoch = datetime.now().timestamp()
    if cached and cache_entry_fresh(cached[0], _CACHE_TTL_S, now_epoch=now_epoch):
        return cached[1]
    variables: tuple[str, ...] = (TILTED_VAR, LOW_VAR, MID_VAR, TOTAL_VAR)
    if shading is not None:
        from data.solar_horizon import DNI_VAR

        variables = (*variables, DNI_VAR)
    payload = open_meteo.forecast(
        opendata_session.session(transport=_shadow_transport),
        latitude=float(lat),
        longitude=float(lon),
        forecast_days=forecast_days,
        hourly=variables,
        extra_params={"tilt": tilt_i, "azimuth": azimuth_i, "models": MODEL},
    )
    payload = _trim_to_complete(payload, variables)
    if shading is not None:
        from data.solar_horizon import DNI_VAR, shade_hourly_payload

        payload = shade_hourly_payload(
            payload,
            tilted_var=TILTED_VAR,
            dni_var=DNI_VAR,
            lat=float(lat),
            lon=float(lon),
            tilt_deg=float(tilt_i),
            azimuth_deg=float(azimuth_i),
            horizon=shading,
        )
    hours_map = hours_from_payload(payload, timezone=config.get_planning_timezone())
    if not hours_map:
        raise ValueError("Open-Meteo ICON: keine vollständige Stunde in der Antwort.")
    _CACHE[key] = (now_epoch, hours_map)
    return hours_map


# --- fog hours and cap ----------------------------------------------------------------------


def fog_hours(hours_map: dict[datetime, IconHour], settings: FogCheckSettings) -> set[datetime]:
    """Daylight hours that count as fog (incl. the rest-of-day rule)."""
    fog = {
        hour
        for hour, icon in hours_map.items()
        if icon.gti_wm2 > 0.0 and icon.cloud_pct(settings.cloud_layers) >= settings.fog_cloud_pct
    }
    if not settings.hold_rest_of_day:
        return fog
    first_morning_fog: dict[date, datetime] = {}
    for hour in sorted(fog):
        if hour.hour < MORNING_END_HOUR:
            first_morning_fog.setdefault(hour.date(), hour)
    for hour, icon in hours_map.items():
        start = first_morning_fog.get(hour.date())
        if start is not None and hour >= start and icon.gti_wm2 > 0.0:
            fog.add(hour)
    return fog


@dataclass
class DayCheck:
    fog_hours: int = 0
    kwh_before: float = 0.0
    kwh_after: float = 0.0


def cap_series(
    values: list[float],
    slots_local: list[datetime],
    durations_h: list[float],
    *,
    hours_map: dict[datetime, IconHour],
    fog: set[datetime],
    kwp: float,
    fog_factor: float,
    skip_day: date | None,
    days: dict[date, DayCheck],
) -> list[float]:
    """``values`` with fog hours capped at ICON's fog value; fills ``days`` per local date."""
    out = list(values)
    counted: set[datetime] = set()
    for idx, local in enumerate(slots_local):
        hour = local.replace(minute=0, second=0, microsecond=0)
        if hour.date() == skip_day or hour not in hours_map:
            continue
        day = days.setdefault(hour.date(), DayCheck())
        before = float(values[idx])
        if hour in fog:
            cap = hours_map[hour].gti_wm2 / 1000.0 * kwp * fog_factor
            out[idx] = round(min(before, cap), 3)
            if hour not in counted:
                counted.add(hour)
                day.fog_hours += 1
        day.kwh_before += before * durations_h[idx]
        day.kwh_after += float(out[idx]) * durations_h[idx]
    return out


def apply_fog_check(
    by_system: dict[str, list[float]],
    target_hours: list[datetime],
    *,
    today_measured: bool,
) -> dict[str, list[float]]:
    """Live entry point: cap fog hours per PV system; logs one line per cycle."""
    import config
    from data.pv_forecast import _as_planning_naive, _live_profile_horizon
    from data.pv_intraday_correction import _slot_hours
    from runtime_store.planning_clock import planning_now
    from runtime_store.shadow.mode import is_shadow_mode
    from zoneinfo import ZoneInfo

    settings = FogCheckSettings.from_profile(
        config.get_resolved_runtime_settings().get("_house_profile")
    )
    if settings is None or not by_system or not target_hours:
        return by_system
    if is_shadow_mode():
        logger.info("ICON-Nebelprüfung: im Shadow-Modus aus.")
        return by_system
    tz_name = config.get_planning_timezone()
    now_local = planning_now(ZoneInfo(tz_name)).replace(tzinfo=None)
    slots_local = [_as_planning_naive(dt, tz_name) for dt in target_hours]
    durations = _slot_hours(target_hours)
    first = min(slots_local).replace(minute=0, second=0, microsecond=0)
    last = max(slots_local).replace(minute=0, second=0, microsecond=0)
    systems = {str(s.get("id") or "").strip() or "pv": s for s in config.get_planning_pv_systems()}
    shading = _live_profile_horizon()
    lat = float(config.get("LATITUDE", cast=float))
    lon = float(config.get("LONGITUDE", cast=float))
    skip_day = now_local.date() if today_measured else None
    days: dict[date, DayCheck] = {}
    errors: list[str] = []
    out: dict[str, list[float]] = {}
    for sid, values in by_system.items():
        system = systems.get(sid)
        if system is None:
            out[sid] = values
            continue
        try:
            hours_map = fetch_icon_hours(
                lat=lat,
                lon=lon,
                tilt=float(system.get("pv_tilt", 0.0) or 0.0),
                azimuth=float(system.get("pv_azimuth", 0.0) or 0.0),
                start=first,
                hours=int((last - first).total_seconds() // 3600) + 2,
                shading=shading,
            )
        except Exception as exc:  # noqa: BLE001 — network/payload; forecast stays as it is
            logger.warning(
                "ICON-Nebelprüfung %s: ICON nicht verfügbar (%s) — Prognose unverändert.", sid, exc
            )
            errors.append(f"{sid}: ICON nicht verfügbar ({exc})")
            out[sid] = values
            continue
        out[sid] = cap_series(
            values,
            slots_local,
            durations,
            hours_map=hours_map,
            fog=fog_hours(hours_map, settings),
            kwp=float(system.get("pv_kwp", 0.0) or 0.0),
            fog_factor=settings.fog_factor,
            skip_day=skip_day,
            days=days,
        )
    from data.pv_fog_status import record_icon

    record_icon(
        planning_now(ZoneInfo(tz_name)), today_measured=today_measured, days=days, errors=errors
    )
    shown = [day for day in sorted(days) if days[day].kwh_before > 0.0][:3]
    logger.info(
        "ICON-Nebelprüfung (%s ≥ %g %%, Faktor %.2f%s)%s: %s",
        "max(tief, mittel)" if settings.cloud_layers == LAYERS_LOW_MID else "gesamt",
        settings.fog_cloud_pct,
        settings.fog_factor,
        ", Nebel bis Tagesende" if settings.hold_rest_of_day else "",
        "; heute gilt die Messung" if today_measured else "",
        ", ".join(
            f"{day:%d.%m.} {days[day].fog_hours} Nebelstunde(n) {days[day].kwh_before:.1f} → "
            f"{days[day].kwh_after:.1f} kWh"
            for day in shown
        )
        or "keine Stunde in ICON-Reichweite",
    )
    return out
