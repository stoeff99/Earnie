"""Latest result of the PV fog corrections, for the house configurator (separate process).

The daemon records each cycle's outcome of the intraday correction
(:mod:`data.pv_intraday_correction`) and the ICON fog check (:mod:`data.pv_icon_fog_check`)
in ``runtime/pv_fog_status.json``; the form shows it next to the switches, with which
correction currently changes the forecast for which day.
"""
from __future__ import annotations

import json
import logging
import os
from datetime import date, datetime
from typing import Any

logger = logging.getLogger(__name__)

STATUS_FILENAME = "pv_fog_status.json"
KEY_INTRADAY = "intraday"
KEY_ICON = "icon"
# Older than two cycles: the daemon has not run with the correction on since.
STALE_AFTER_S = 40 * 60.0


def _status_path() -> str:
    from runtime_store.persist_paths import runtime_path

    return runtime_path(STATUS_FILENAME)


def load_status() -> dict[str, Any]:
    path = _status_path()
    if not os.path.exists(path):
        return {}
    try:
        with open(path, encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError) as exc:
        logger.warning("PV-Nebelstatus: %s nicht lesbar (%s).", path, exc)
        return {}
    return doc if isinstance(doc, dict) else {}


def _record(key: str, entry: dict[str, Any]) -> None:
    doc = load_status()
    doc[key] = entry
    path = _status_path()
    tmp = f"{path}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as handle:
            json.dump(doc, handle, indent=2, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError as exc:
        logger.warning("PV-Nebelstatus: %s nicht geschrieben (%s).", path, exc)


def record_intraday(now: datetime, result: Any) -> None:
    """One cycle of the intraday correction (``CorrectionResult``)."""
    _record(
        KEY_INTRADAY,
        {
            "ts": now.isoformat(),
            "day": now.date().isoformat(),
            "applied": bool(result.applied),
            "warn": bool(result.warn),
            "reason": str(result.reason),
            "factor": round(float(result.factor), 3),
            "clearness": None if result.clearness is None else round(float(result.clearness), 3),
            "kwh_before": round(float(result.kwh_before), 2),
            "kwh_after": round(float(result.kwh_after), 2),
        },
    )


def record_icon(
    now: datetime, *, today_measured: bool, days: dict[date, Any], errors: list[str]
) -> None:
    """One cycle of the ICON fog check; ``days`` maps local dates to ``DayCheck``."""
    _record(
        KEY_ICON,
        {
            "ts": now.isoformat(),
            "today_measured": bool(today_measured),
            "days": [
                {
                    "date": day.isoformat(),
                    "fog_hours": int(days[day].fog_hours),
                    "kwh_before": round(float(days[day].kwh_before), 2),
                    "kwh_after": round(float(days[day].kwh_after), 2),
                }
                for day in sorted(days)
                if days[day].kwh_before > 0.0
            ],
            "errors": list(errors),
        },
    )


# --- display ---------------------------------------------------------------------------------


def _ts(entry: dict[str, Any]) -> datetime | None:
    try:
        return datetime.fromisoformat(str(entry.get("ts")))
    except (TypeError, ValueError):
        return None


def _age_note(entry: dict[str, Any], now: datetime) -> str | None:
    """``None`` when fresh, else a hint that the shown result is old."""
    stamp = _ts(entry)
    if stamp is None:
        return "Zeitpunkt unbekannt"
    age_min = (now - stamp).total_seconds() / 60.0
    if age_min * 60.0 <= STALE_AFTER_S:
        return None
    return f"Stand {stamp:%d.%m. %H:%M}, vor {age_min:.0f} min — läuft der Optimierer-Dienst?"


def _capped(day: dict[str, Any]) -> bool:
    return int(day.get("fog_hours") or 0) > 0 and float(day["kwh_after"]) < float(day["kwh_before"])


def _day_text(day: dict[str, Any]) -> str:
    return (
        f"{date.fromisoformat(day['date']):%d.%m.} {day['fog_hours']} Nebelstunde(n), "
        f"{day['kwh_before']:.1f} → {day['kwh_after']:.1f} kWh"
    )


def intraday_line(status: dict[str, Any], now: datetime) -> str:
    entry = status.get(KEY_INTRADAY)
    if not isinstance(entry, dict):
        return "Noch kein Lauf mit eingeschalteter PV-Nebelkorrektur."
    stamp = _ts(entry)
    when = f"Lauf {stamp:%H:%M}" if stamp else "letzter Lauf"
    old = _age_note(entry, now)
    if entry.get("applied"):
        text = (
            f"**Aktiv** ({when}): Faktor {entry['factor']:.2f}, Rest heute "
            f"{entry['kwh_before']:.1f} → {entry['kwh_after']:.1f} kWh. {entry['reason']}."
        )
    else:
        mark = "⚠️ " if entry.get("warn") else ""
        text = f"{mark}Nicht aktiv ({when}): {entry['reason']}."
    return f"{text} {old}." if old else text


def icon_line(status: dict[str, Any], now: datetime) -> str:
    entry = status.get(KEY_ICON)
    if not isinstance(entry, dict):
        return "Noch kein Lauf mit eingeschalteter ICON-Nebelprüfung."
    stamp = _ts(entry)
    when = f"Lauf {stamp:%H:%M}" if stamp else "letzter Lauf"
    days = [day for day in entry.get("days") or [] if isinstance(day, dict)]
    capped = [day for day in days if _capped(day)]
    today_note = " Heute gilt die Messung der Wetterstation." if entry.get("today_measured") else ""
    if capped:
        text = f"**Aktiv** ({when}): " + "; ".join(_day_text(day) for day in capped) + "."
    elif days:
        last = date.fromisoformat(days[-1]["date"])
        text = f"Nicht aktiv ({when}): ICON erwartet bis {last:%d.%m.} keinen Nebel."
    else:
        text = f"Nicht aktiv ({when}): keine Prognosestunden geprüft."
    errors = entry.get("errors") or []
    if errors:
        text += " ⚠️ " + "; ".join(str(err) for err in errors) + "."
    text += today_note
    old = _age_note(entry, now)
    return f"{text} {old}." if old else text


def active_summary(status: dict[str, Any], now: datetime) -> str:
    """Which correction changes the PV forecast for which day (fresh results only)."""
    parts: list[str] = []
    today = now.date()
    intraday = status.get(KEY_INTRADAY)
    if (
        isinstance(intraday, dict)
        and intraday.get("applied")
        and intraday.get("day") == today.isoformat()
        and _age_note(intraday, now) is None
    ):
        parts.append(f"heute: PV-Nebelkorrektur (Messung, Faktor {intraday['factor']:.2f})")
    icon = status.get(KEY_ICON)
    if isinstance(icon, dict) and _age_note(icon, now) is None:
        for day in icon.get("days") or []:
            if not isinstance(day, dict) or not _capped(day):
                continue
            label = "heute" if day["date"] == today.isoformat() else f"{date.fromisoformat(day['date']):%d.%m.}"
            parts.append(
                f"{label}: ICON-Nebelprüfung ({day['kwh_before']:.1f} → {day['kwh_after']:.1f} kWh)"
            )
    if not parts:
        return "Korrektur der PV-Prognose: **keine aktiv** – Earnie plant mit der unveränderten Prognose."
    return "Korrektur der PV-Prognose: " + " · ".join(parts)
