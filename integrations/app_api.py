"""Read-only JSON API for companion apps (``GET /api/v1/…`` on the daemon HTTP port).

Served by ``integrations.ehal_request_http``. Everything comes from files the daemon
already persists; no request reads a hub, starts an optimization or writes a file.

Contract: ``docs/dev/app-api.md``. Within v1 fields are only added, never renamed or
removed. All timestamps carry a UTC offset, powers are kW. Amounts are in
``currency`` (EUR or CHF), ``…_ct_kwh`` prices in its hundredths (cent or Rappen).
``battery_kw`` > 0 is charging, ``grid_kw`` > 0 is import.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import threading
from datetime import date, datetime, time, timedelta, timezone
from typing import Any, Mapping
from urllib.parse import parse_qs, urlparse
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

API_PREFIX = "/api/"
API_V1_PREFIX = "/api/v1/"
API_VERSION = 1
API_TOKEN_ENV = "EARNIE_API_TOKEN"

SLOT_MINUTES = 15

# One answer at a time: keeps load off the daemon and late imports in one thread.
_build_lock = threading.Lock()

_COL_IMPORT_PRICE = "Strompreis (Cent/kWh)"
_COL_FEED_IN_PRICE = "Einspeisevergütung (Cent/kWh)"
_COL_PRICE_EXTRAPOLATED = "Preis extrapoliert"
_COL_PV_FORECAST = "PV-Prognose (kW)"
_COL_PV_ACTUAL = "PV-Ist (kW)"
_COL_BASELOAD = "Verbrauch-Prognose (kW)"
_COL_BATTERY_PLAN = "Geplante Batterie-Aktion (kW)"
_COL_BATTERY_ACTUAL = "Ist Batterie-Leistung (kW)"
_COL_GRID = "Netzbezug (kW)"
_COL_SOC = "Simulierter SoC (%)"
_KW_SUFFIX = " (kW)"
_NON_CONSUMER_KW_COLUMNS = frozenset(
    {
        _COL_PV_FORECAST,
        _COL_PV_ACTUAL,
        _COL_BASELOAD,
        _COL_BATTERY_PLAN,
        _COL_BATTERY_ACTUAL,
        _COL_GRID,
    }
)

# Keyed by the optimizer's battery mode (optimizer/battery.py MODE_*).
_MODE_KEYS = {0: "auto", 1: "force_charge", 2: "hold", 3: "force_discharge"}


class ApiError(Exception):
    """Answered as ``{"error": code, "message": …}`` with ``status``."""

    def __init__(self, status: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message


def preload() -> None:
    """Import what the endpoints need, before the server accepts requests.

    The modules are imported lazily because some import the HTTP server themselves.
    Without this, two first requests at once import the same circular packages from two
    threads and one fails with a module lock deadlock.
    """
    import config  # noqa: F401
    import data.external_prices  # noqa: F401
    import data.planning_window  # noqa: F401
    import house_config.currency_display  # noqa: F401
    import house_config.ehal_bindings  # noqa: F401
    import house_config.known_chart_display  # noqa: F401
    import integrations.loxone_ehal_mapping  # noqa: F401
    import optimizer.absent_mode  # noqa: F401
    import optimizer.deviation_timeline  # noqa: F401
    import optimizer.powerstation_soc_chart  # noqa: F401
    import runtime_store.capacity_peak_store  # noqa: F401
    import runtime_store.daemon_heartbeat  # noqa: F401
    import runtime_store.ev_assignments  # noqa: F401
    import runtime_store.history_timeline  # noqa: F401
    import runtime_store.live_display_loader  # noqa: F401
    import runtime_store.run_state  # noqa: F401
    import runtime_store.savings_ledger_store  # noqa: F401
    import version  # noqa: F401


def api_token() -> str:
    return str(os.getenv(API_TOKEN_ENV) or "").strip()


def check_authorization(header: str | None) -> None:
    """Require ``Authorization: Bearer <EARNIE_API_TOKEN>``; off while no token is set."""
    expected = api_token()
    if not expected:
        raise ApiError(403, "api_disabled", f"The API is off: {API_TOKEN_ENV} is not set.")
    scheme, _, supplied = str(header or "").strip().partition(" ")
    if scheme.lower() != "bearer" or not hmac.compare_digest(
        supplied.strip().encode(), expected.encode()
    ):
        raise ApiError(401, "unauthorized", "Missing or wrong bearer token.")


def _planning_tz() -> ZoneInfo:
    import config

    return ZoneInfo(config.get_planning_timezone())


def _currency() -> str:
    from house_config.currency_display import active_units

    return active_units().code


def _iso(moment: datetime) -> str:
    return moment.isoformat(timespec="seconds")


def _daemon_time(raw: Any, tz: ZoneInfo) -> datetime | None:
    """A timestamp the daemon wrote as naive ``datetime.now()`` (process local time)."""
    if not raw:
        return None
    return datetime.fromisoformat(str(raw)).astimezone(tz)


def _age_seconds(moment: datetime, now: datetime) -> int:
    return max(0, int((now - moment).total_seconds()))


def _consumer_names() -> dict[str, str]:
    import config

    return {
        str(consumer["id"]): str(consumer.get("name") or consumer["id"])
        for consumer in config.get_flexible_consumers()
    }


def _charging_kw(live_battery_kw: float | None) -> float | None:
    """Live sign (+ = discharge) → API and chart sign (+ = charge)."""
    return None if live_battery_kw is None else round(0.0 - float(live_battery_kw), 3)


def _daemon_section(tz: ZoneInfo, now: datetime) -> dict[str, Any]:
    from runtime_store.daemon_heartbeat import STALE_AFTER_SEC, read_heartbeat_ts

    ts = read_heartbeat_ts()
    if ts is None:
        return {"heartbeat_at": None, "heartbeat_fresh": False}
    beat = datetime.fromtimestamp(ts, tz)
    return {
        "heartbeat_at": _iso(beat),
        "heartbeat_fresh": _age_seconds(beat, now) <= STALE_AFTER_SEC,
    }


def _last_run_section(state: Mapping[str, Any], tz: ZoneInfo, now: datetime) -> dict[str, Any]:
    completed = _daemon_time(state.get("completed_at"), tz)
    if completed is None:
        raise ValueError("optimizer_run_state.json has no completed_at")
    mode = int(state["mode"])
    snapshot = state.get("consumption_snapshot")
    power = None
    if isinstance(snapshot, Mapping):
        names = _consumer_names()
        power = {
            "pv_kw": snapshot.get("pv_kw"),
            "house_kw": snapshot.get("house_kw"),
            "baseload_kw": snapshot.get("baseload_kw"),
            "grid_kw": snapshot.get("grid_kw"),
            "battery_kw": _charging_kw(snapshot.get("battery_kw")),
            "consumers": [
                {"id": str(cid), "name": names.get(str(cid), str(cid)), "kw": kw}
                for cid, kw in (snapshot.get("flex_kw") or {}).items()
            ],
        }
    return {
        "completed_at": _iso(completed),
        "age_seconds": _age_seconds(completed, now),
        "trigger": state.get("run_trigger"),
        "silent_mode": state.get("silent_mode"),
        "battery": {
            "soc_percent": state.get("soc_percent"),
            "soc_percent_by_id": state.get("soc_percent_by_ess") or {},
            "mode": mode,
            "mode_key": _MODE_KEYS[mode],
            "target_power_kw": state.get("target_power_kw"),
            "target_soc_percent": state.get("target_soc_percent"),
            "plan_kw": state.get("battery_plan_kw"),
        },
        "price": {
            "import_ct_kwh": state.get("market_price_cent"),
            "feed_in_ct_kwh": state.get("k_push_act"),
        },
        "power": power,
    }


def _savings_section() -> dict[str, Any]:
    """Lifetime savings as on the Monitor tile; ``status`` says why there is no total."""
    from runtime_store import savings_ledger as ledger
    from runtime_store import savings_ledger_store as store

    empty = {"since": None, "days": 0, "incomplete_days": 0, "total": None}
    loaded = store.peek_state()
    if loaded.restart_reason == ledger.CHAIN_STATE_UNREADABLE:
        return {"status": "unreadable", **empty}
    if loaded.state is None:
        return {"status": "not_started", **empty}
    try:
        summary = ledger.lifetime_summary(store.read_rows(), loaded.state.chain_start)
    except (ValueError, KeyError, TypeError) as exc:
        logger.warning("app_api: savings ledger unreadable (%s).", exc)
        return {"status": "unreadable", **empty}
    has_total = bool(summary["slots_present"])
    return {
        "status": "ok" if has_total else "no_data",
        "since": _iso(loaded.state.chain_start),
        "days": summary["days"],
        "incomplete_days": summary["incomplete_days"],
        "total": summary["saving_adjusted_eur"] if has_total else None,
    }


def build_summary(now: datetime | None = None) -> dict[str, Any]:
    from runtime_store.run_state import load_run_state
    from version import __version__

    tz = _planning_tz()
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    state = load_run_state()
    return {
        "api_version": API_VERSION,
        "earnie_version": __version__,
        "server_time": _iso(current),
        "timezone": tz.key,
        "currency": _currency(),
        "daemon": _daemon_section(tz, current),
        "last_run": _last_run_section(state, tz, current) if state is not None else None,
        "savings": _savings_section(),
    }


def _consumers_kw(row: Mapping[str, Any]) -> dict[str, float | None]:
    """Consumer name → kW, with the names the Monitor chart shows."""
    return {
        key[: -len(_KW_SUFFIX)]: value
        for key, value in row.items()
        if key.endswith(_KW_SUFFIX) and key not in _NON_CONSUMER_KW_COLUMNS
    }


def _slot_base(row: Mapping[str, Any], start: datetime) -> dict[str, Any]:
    return {
        "start": _iso(start),
        "import_ct_kwh": row.get(_COL_IMPORT_PRICE),
        "feed_in_ct_kwh": row.get(_COL_FEED_IN_PRICE),
        "pv_forecast_kw": row.get(_COL_PV_FORECAST),
        "baseload_kw": row.get(_COL_BASELOAD),
        "grid_kw": row.get(_COL_GRID),
        "soc_percent": row.get(_COL_SOC),
        "consumers_kw": _consumers_kw(row),
    }


def build_plan(now: datetime | None = None) -> dict[str, Any]:
    from data.planning_window import parse_chart_row_slot_datetime
    from runtime_store.live_display_loader import load_live_display_snapshot

    tz = _planning_tz()
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    snapshot = load_live_display_snapshot()
    if snapshot is None:
        raise ApiError(404, "no_plan", "The optimizer has not saved a plan yet.")
    completed = _daemon_time(snapshot.get("completed_at"), tz)
    if completed is None:
        raise ValueError("live_optimization_debug.json has no completed_at")
    slots = []
    for row in snapshot["simulation_rows"]:
        start = parse_chart_row_slot_datetime(row)
        if start is None:
            raise ValueError("plan row without slot_datetime")
        slots.append(
            {
                **_slot_base(row, start),
                "price_extrapolated": bool(row.get(_COL_PRICE_EXTRAPOLATED)),
                "battery_kw": row.get(_COL_BATTERY_PLAN),
            }
        )
    savings = snapshot.get("savings") or {}
    return {
        "api_version": API_VERSION,
        "completed_at": _iso(completed),
        "age_seconds": _age_seconds(completed, current),
        "timezone": tz.key,
        "currency": _currency(),
        "slot_minutes": SLOT_MINUTES,
        "forecast": {
            "cost": savings.get("optimized_cost_euro"),
            "baseline_cost": savings.get("matched_baseline_cost_euro"),
            "savings": savings.get("savings_matched_euro"),
        },
        "slots": slots,
    }


def _exists_on_clock(moment: datetime) -> bool:
    """False for the wall-clock hour skipped when daylight saving time starts."""
    round_trip = moment.astimezone(timezone.utc).astimezone(moment.tzinfo)
    return round_trip.replace(tzinfo=None) == moment.replace(tzinfo=None)


def build_history(day: date, now: datetime | None = None) -> dict[str, Any]:
    """One calendar day of measured slots; today ends before the running slot."""
    from data.planning_window import history_boundary_exclusive
    from runtime_store.history_timeline import SLOT_PRESENT, build_chart_history

    tz = _planning_tz()
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    if day > current.date():
        raise ApiError(400, "bad_date", "date is in the future.")
    start = datetime.combine(day, time.min, tzinfo=tz)
    day_end = datetime.combine(day + timedelta(days=1), time.min, tzinfo=tz)
    end = max(start, min(day_end, history_boundary_exclusive(current)))
    result = build_chart_history(start, end)
    slots = []
    for row, slot_start, quality in zip(result.rows, result.slot_starts, result.slot_qualities):
        if not _exists_on_clock(slot_start):
            continue
        slots.append(
            {
                **_slot_base(row, slot_start),
                "present": quality == SLOT_PRESENT,
                "pv_kw": row.get(_COL_PV_ACTUAL),
                "battery_kw": row.get(_COL_BATTERY_ACTUAL),
                "battery_plan_kw": row.get(_COL_BATTERY_PLAN),
            }
        )
    return {
        "api_version": API_VERSION,
        "date": day.isoformat(),
        "timezone": tz.key,
        "currency": _currency(),
        "slot_minutes": SLOT_MINUTES,
        "missing_slots": sum(1 for slot in slots if not slot["present"]),
        "slots": slots,
    }


def _history_date(query: str) -> date:
    values = parse_qs(query).get("date") or []
    if len(values) != 1:
        raise ApiError(400, "bad_date", "Give exactly one date=YYYY-MM-DD.")
    try:
        return datetime.strptime(values[0], "%Y-%m-%d").date()
    except ValueError:
        raise ApiError(400, "bad_date", "date must be YYYY-MM-DD.") from None


def _route(raw_path: str) -> dict[str, Any]:
    parsed = urlparse(raw_path)
    route = parsed.path.rstrip("/")
    if route == API_V1_PREFIX + "summary":
        return build_summary()
    if route == API_V1_PREFIX + "plan":
        return build_plan()
    if route == API_V1_PREFIX + "history":
        return build_history(_history_date(parsed.query))
    raise ApiError(404, "not_found", "Unknown API path.")


def handle_get(raw_path: str, authorization: str | None) -> tuple[int, bytes]:
    """HTTP status and JSON body for one ``GET /api/…`` request; never raises."""
    try:
        check_authorization(authorization)
        # allow_nan=False: NaN is not JSON and would break strict clients.
        with _build_lock:
            return 200, json.dumps(_route(raw_path), allow_nan=False).encode("utf-8")
    except ApiError as exc:
        status, error = exc.status, {"error": exc.code, "message": exc.message}
    except Exception:  # noqa: BLE001 — logged and reported as 500; the daemon must keep running
        logger.exception("app_api: request failed")
        status, error = 500, {"error": "internal", "message": "Request failed, see earnie.log."}
    return status, json.dumps(error).encode("utf-8")
