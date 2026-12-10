"""Heat pump control next to a room/climate controller: comfort boost and price lock.

Loxone (or another controller) stays the comfort master and decides *whether* the
house needs heat. Earnie adds *when* via two 0/1 signals per cycling heat pump
(``min_off_quarterhours`` > 1):

* ``set_heat_boost`` = 1 in slots that are a good moment to store extra heat, whether
  or not the plan heats there (see :func:`boost_slot`, thresholds per heat pump in
  :data:`BOOST_FIELDS`): by default PV surplus covers 150 % of the heat pump, or 50 %
  with a grid price at most 5 above the cheapest price of the horizon, or the grid price
  is at most 2 above that cheapest price. Loxone switches the
  rooms from Eco to Comfort, so heat is drawn into the building mass now. The current
  slot uses the measured PV and house load.
* ``set_enable`` = 0 (lock) only in slots where the plan does not heat and the import
  price is at least ``heat_lock_margin_cent`` above the cheapest planned heating slot
  of the horizon. A lock never lasts longer than ``heat_lock_max_quarterhours``; after
  that the heat pump is released for ``RELEASE_SLOTS`` before the next lock may start.
  ``heat_lock_max_quarterhours`` = 0 never locks. A boost slot is never locked.
* Slots without a dynamic price (the EKZ feed sent its flat fallback or has not published
  yet, ``dynamic`` False): the price rules are off. ``heat_boost_without_prices`` decides:
  True = Comfort (boost) in every such slot, False = boost only on PV surplus
  (``heat_boost_pv_percent``). Such a slot is never locked.

The rule is a pure function over the plan (:func:`control_bands`); the live daemon
carries the running lock / release count from one quarter-hour slot to the next in a
small runtime file, so a lock cannot be stretched by re-planning every cycle.
"""
from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Sequence

from optimizer.heatpump_cycle import uses_cycle_pause

logger = logging.getLogger(__name__)

STATE_FILENAME = "heat_control_state.json"
RELEASE_SLOTS = 4
DEFAULT_LOCK_MARGIN_CENT = 5.0
DEFAULT_MAX_LOCK_QUARTERHOURS = 8
# Boost defaults (Haus Wärme fields): PV surplus in % of the heat pump's nominal power,
# grid margins in Cent (Rp) per kWh above the cheapest import price of the horizon.
DEFAULT_BOOST_PV_PERCENT = 150.0
DEFAULT_BOOST_MIXED_PV_PERCENT = 50.0
DEFAULT_BOOST_MIXED_MARGIN_CENT = 5.0
DEFAULT_BOOST_GRID_MARGIN_CENT = 2.0

BOOST_FIELDS: dict[str, float] = {
    "heat_boost_pv_percent": DEFAULT_BOOST_PV_PERCENT,
    "heat_boost_mixed_pv_percent": DEFAULT_BOOST_MIXED_PV_PERCENT,
    "heat_boost_mixed_margin_cent": DEFAULT_BOOST_MIXED_MARGIN_CENT,
    "heat_boost_grid_margin_cent": DEFAULT_BOOST_GRID_MARGIN_CENT,
}


BOOST_WITHOUT_PRICES_FIELD = "heat_boost_without_prices"


@dataclass(frozen=True)
class BoostRule:
    pv_percent: float = DEFAULT_BOOST_PV_PERCENT
    mixed_pv_percent: float = DEFAULT_BOOST_MIXED_PV_PERCENT
    mixed_margin_cent: float = DEFAULT_BOOST_MIXED_MARGIN_CENT
    grid_margin_cent: float = DEFAULT_BOOST_GRID_MARGIN_CENT
    # Slots without a dynamic price: True = Comfort, False = PV-surplus boost only.
    without_prices: bool = False
_SLOT = timedelta(minutes=15)
_lock = threading.Lock()


@dataclass(frozen=True)
class Carry:
    """Lock / release count at the start of slot 0."""

    locked_slots: int = 0
    release_left: int = 0


@dataclass(frozen=True)
class Bands:
    boost: list[int]
    enable: list[int]
    carry_after_first: Carry


def uses_heat_control(consumer: dict) -> bool:
    return str(consumer.get("type") or "") == "thermal_annual" and uses_cycle_pause(consumer)


def lock_margin_cent(consumer: dict) -> float:
    value = consumer.get("heat_lock_margin_cent")
    return DEFAULT_LOCK_MARGIN_CENT if value is None else max(0.0, float(value))


def max_lock_slots(consumer: dict) -> int:
    value = consumer.get("heat_lock_max_quarterhours")
    return DEFAULT_MAX_LOCK_QUARTERHOURS if value is None else max(0, int(value))


def boost_rule(consumer: dict) -> BoostRule:
    """Boost thresholds of a heat pump (Haus Wärme fields, defaults when unset)."""
    values = {
        key: DEFAULT if consumer.get(key) is None else max(0.0, float(consumer[key]))
        for key, DEFAULT in BOOST_FIELDS.items()
    }
    return BoostRule(
        pv_percent=values["heat_boost_pv_percent"],
        mixed_pv_percent=values["heat_boost_mixed_pv_percent"],
        mixed_margin_cent=values["heat_boost_mixed_margin_cent"],
        grid_margin_cent=values["heat_boost_grid_margin_cent"],
        without_prices=bool(consumer.get(BOOST_WITHOUT_PRICES_FIELD, False)),
    )


def boost_slot(
    pv_surplus_kw: float,
    price: float,
    *,
    nominal_kw: float,
    cheapest_price: float,
    rule: BoostRule = BoostRule(),
) -> bool:
    """Good moment to store extra heat (independent of the plan)."""
    surplus_percent = 100.0 * float(pv_surplus_kw) / float(nominal_kw) if nominal_kw > 0 else 0.0
    above_cheapest = float(price) - float(cheapest_price)
    return (
        surplus_percent >= rule.pv_percent
        or (
            surplus_percent >= rule.mixed_pv_percent
            and above_cheapest <= rule.mixed_margin_cent
        )
        or above_cheapest <= rule.grid_margin_cent
    )


def boost_slot_without_price(pv_surplus_kw: float, *, nominal_kw: float, rule: BoostRule) -> bool:
    """Slot without a dynamic price: the chosen Comfort setting, else PV surplus alone."""
    if rule.without_prices:
        return True
    surplus_percent = 100.0 * float(pv_surplus_kw) / float(nominal_kw) if nominal_kw > 0 else 0.0
    return surplus_percent >= rule.pv_percent


def control_bands(
    on: Sequence[bool],
    prices: Sequence[float],
    pv_surplus_kw: Sequence[float],
    *,
    nominal_kw: float,
    margin_cent: float,
    max_lock: int,
    carry: Carry = Carry(),
    release_slots: int = RELEASE_SLOTS,
    rule: BoostRule = BoostRule(),
    dynamic: Sequence[bool] | None = None,
) -> Bands:
    """Boost and enable per slot from the plan, the import price and the PV surplus.

    ``dynamic``: per slot, whether its price is a real dynamic price (``None`` = all are).
    """
    if not len(on) == len(prices) == len(pv_surplus_kw):
        raise ValueError(
            "Wärmepumpen-Steuerung: Plan, Preise und PV-Überschuss müssen gleich lang sein."
        )
    if dynamic is None:
        dynamic = [True] * len(prices)
    elif len(dynamic) != len(prices):
        raise ValueError(
            "Wärmepumpen-Steuerung: Preis-Kennzeichen und Preise müssen gleich lang sein."
        )
    if not prices:
        return Bands([], [], Carry())
    real_prices = [float(p) for p, real in zip(prices, dynamic) if real]
    cheapest = min(real_prices) if real_prices else 0.0
    boost = [
        1
        if (
            boost_slot(surplus, price, nominal_kw=nominal_kw, cheapest_price=cheapest, rule=rule)
            if real
            else boost_slot_without_price(surplus, nominal_kw=nominal_kw, rule=rule)
        )
        else 0
        for surplus, price, real in zip(pv_surplus_kw, prices, dynamic)
    ]
    planned_prices = [float(p) for p, flag, real in zip(prices, on, dynamic) if flag and real]
    if max_lock <= 0 or not planned_prices:
        # Without a planned heating slot there is no price to compare against.
        return Bands(boost, [1] * len(on), Carry())
    threshold = min(planned_prices) + float(margin_cent)
    run, release = carry.locked_slots, carry.release_left
    enable: list[int] = []
    after_first = Carry()
    for index, (flag, price) in enumerate(zip(on, prices)):
        wants_lock = (
            dynamic[index] and not flag and not boost[index] and float(price) >= threshold
        )
        if release > 0:
            enable.append(1)
            release -= 1
            run = 0
        elif wants_lock and run >= max_lock:
            enable.append(1)
            run = 0
            release = release_slots - 1
        elif wants_lock:
            enable.append(0)
            run += 1
        else:
            enable.append(1)
            run = 0
        if index == 0:
            after_first = Carry(locked_slots=run, release_left=release)
    return Bands(boost, enable, after_first)


# --- live ----------------------------------------------------------------------------------


def _state_path() -> str:
    from runtime_store.persist_paths import runtime_path

    return runtime_path(STATE_FILENAME)


def _load_state() -> dict[str, dict[str, Any]]:
    try:
        with open(_state_path(), encoding="utf-8") as handle:
            return dict(json.load(handle).get("consumers") or {})
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"Wärmepumpen-Steuerung: {STATE_FILENAME} nicht lesbar ({exc}).") from exc


def _save_state(consumers: dict[str, dict[str, Any]]) -> None:
    path = _state_path()
    tmp = f"{path}.tmp"
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    with open(tmp, "w", encoding="utf-8") as handle:
        json.dump({"consumers": consumers}, handle, indent=1, sort_keys=True)
    os.replace(tmp, path)


def _carry_in(entry: dict[str, Any] | None, slot: datetime) -> Carry:
    """Same slot again → same carry-in; next slot → previous result; gap → fresh."""
    if not entry:
        return Carry()
    previous = datetime.fromisoformat(str(entry["slot"]))
    if previous == slot:
        return Carry(**entry["carry_in"])
    if previous + _SLOT == slot:
        return Carry(**entry["carry_after"])
    return Carry()


def pv_surplus_kw(row: dict[str, Any]) -> float:
    """PV minus house load without flexible consumers (slot 0 = live snapshot)."""
    return float(row.get("expected_p_pv") or 0.0) - float(row.get("expected_p_act") or 0.0)


def _slot_start(row: dict[str, Any]) -> datetime:
    slot = row.get("slot_datetime")
    if not isinstance(slot, datetime):
        raise ValueError("Wärmepumpen-Steuerung: Matrix-Slot ohne slot_datetime.")
    return slot.replace(tzinfo=None, second=0, microsecond=0)


def _dynamic_price_flags(matrix: Sequence[dict[str, Any]]) -> list[bool] | None:
    """Per matrix slot: real dynamic price from the external feed (``None`` = no feed)."""
    import config
    from data.external_prices import published_price_flags

    starts = []
    for row in matrix:
        _slot_start(row)  # validates slot_datetime
        starts.append(row["slot_datetime"])
    return published_price_flags(starts, config.get_planning_timezone())


def live_heat_controls(
    consumers: Sequence[dict],
    kw_horizon: dict[str, Sequence[float]],
    matrix: Sequence[dict[str, Any]],
) -> dict[str, dict[str, int]]:
    """Slot-0 ``{"boost", "enable"}`` per heat-controlled consumer; updates the state file.

    A heat pump missing from ``kw_horizon`` is not in the plan (e.g. its day's heat target
    is already met): it plans no heating, so it is never locked and boosts by the rules.
    """
    targets = [c for c in consumers if uses_heat_control(c)]
    if not targets or not matrix:
        return {}
    slot = _slot_start(matrix[0])
    dynamic_all = _dynamic_price_flags(matrix)
    out: dict[str, dict[str, int]] = {}
    with _lock:
        state = _load_state()
        for consumer in targets:
            cid = str(consumer["id"])
            kws = list(kw_horizon.get(cid) or [0.0] * len(matrix))
            horizon = min(len(kws), len(matrix))
            carry = _carry_in(state.get(cid), slot)
            rows = matrix[:horizon]
            bands = control_bands(
                [kw > 1e-3 for kw in kws[:horizon]],
                [float(row["k_act"]) for row in rows],
                [pv_surplus_kw(row) for row in rows],
                nominal_kw=float(consumer["nominal_power_kw"]),
                margin_cent=lock_margin_cent(consumer),
                max_lock=max_lock_slots(consumer),
                carry=carry,
                rule=boost_rule(consumer),
                dynamic=None if dynamic_all is None else dynamic_all[:horizon],
            )
            out[cid] = {"boost": bands.boost[0], "enable": bands.enable[0]}
            state[cid] = {
                "slot": slot.isoformat(),
                "carry_in": carry.__dict__,
                "carry_after": bands.carry_after_first.__dict__,
            }
            logger.info(
                "Wärmepumpe %s: Boost=%d Freigabe=%d (Sperre seit %d Slots, Freigabe-Rest %d)%s%s",
                cid,
                bands.boost[0],
                bands.enable[0],
                bands.carry_after_first.locked_slots,
                bands.carry_after_first.release_left,
                ""
                if dynamic_all is None or dynamic_all[0]
                else " — kein dynamischer Preis, Einstellung 'Ohne dynamische Preise'",
                "" if cid in kw_horizon else " — nicht im Plan (Tagesziel erreicht), keine Sperre",
            )
        _save_state(state)
    return out
