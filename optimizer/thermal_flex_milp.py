"""Thermal flex MILP constraints: day delivery, pulse limits, rods.

Split from ``thermal_flex_context`` (import facade).
"""
from __future__ import annotations

import logging
from datetime import date
from typing import TYPE_CHECKING

import pulp

from optimizer.heatpump_cycle import min_off_slots
from optimizer.hp_store import HP_STORE_CONTEXT_KEY
from optimizer.rod_store import STORE_BALANCE_CONTEXT_KEY
from optimizer.thermal_flex_base import (
    LIVE_STORE_PLAN_KEY,
    _force_thermal_on_slots,
    _indices_for_date,
    _max_on_hours,
    _max_on_slots_cycling_by_day,
    _max_on_slots_with_limits,
    _max_pulses_per_day,
    _prorate_thermal_day_target_kwh,
    _rod_energy_expr,
    add_cumulative_heat_targets,
    add_cycle_carry_in_constraints,
    add_max_on_duration_constraints,
    add_max_pulses_per_day_constraints,
    add_min_off_constraints,
    consumer_thermal_eligible_indices,
    is_heating_rod_consumer,
    is_thermal_flex_consumer,
)
from optimizer.thermal_flex_store import (
    _add_fuel_parent_rod_caps,
    _add_hp_store_balance,
    _add_live_store_consumer,
    _add_rod_store_balance,
)

if TYPE_CHECKING:
    from optimizer.milp_horizon import MilpHorizonModel

logger = logging.getLogger(__name__)


def add_thermal_flex_constraints(
    model: MilpHorizonModel,
    matrix: list,
    schedule_indices: list[int],
    thermal_contexts: dict[str, dict],
    *,
    consumer_continue_on: dict[str, bool] | None = None,
) -> None:
    """Tages-Lieferung, max. Pulsdauer und max. Pulse/Tag für thermal_annual."""
    continue_on = consumer_continue_on or {}

    def running_day(consumer_id: str) -> date | None:
        # Already running = ON before the plan's first slot: exempts only that day's first block.
        return matrix[0]["date"] if continue_on.get(consumer_id, False) and matrix else None

    rods = [c for c in model.planned_consumers if is_heating_rod_consumer(c)]
    covered: dict[str, set[int]] = {str(rod["id"]): set() for rod in rods}
    for consumer in model.planned_consumers:
        if not is_thermal_flex_consumer(consumer):
            continue
        _add_heat_source_constraints(
            model,
            matrix,
            schedule_indices,
            consumer,
            _context(thermal_contexts, consumer["id"]),
            running_day=running_day(consumer["id"]),
            rods=[rod for rod in rods if rod["parent_id"] == consumer["id"]],
            rod_covered=covered,
        )
    for rod in rods:
        _add_rod_constraints(
            model,
            matrix,
            schedule_indices,
            rod,
            _context(thermal_contexts, rod["id"]),
            covered[str(rod["id"])],
            running_day=running_day(rod["id"]),
        )


def _context(thermal_contexts: dict[str, dict], consumer_id: str) -> dict:
    return thermal_contexts.get(consumer_id) or {}


def _add_heat_source_constraints(
    model: MilpHorizonModel,
    matrix: list,
    schedule_indices: list[int],
    consumer: dict,
    ctx: dict,
    *,
    running_day: date | None,
    rods: list[dict],
    rod_covered: dict[str, set[int]],
) -> None:
    """One thermal_annual consumer: Live store level, or day delivery plus the SE store balance."""
    if ctx.get(LIVE_STORE_PLAN_KEY) is not None:
        _add_live_store_consumer(
            model,
            matrix,
            schedule_indices,
            consumer,
            ctx,
            running_day=running_day,
            rods=rods,
            rod_covered=rod_covered,
        )
        return
    effective_by_day = _add_one_thermal_flex_consumer(
        model,
        matrix,
        schedule_indices,
        consumer,
        ctx,
        running_day=running_day,
        rods=rods,
        rod_covered=rod_covered,
    )
    hp_balance = ctx.get(HP_STORE_CONTEXT_KEY)
    if hp_balance is not None:
        _add_hp_store_balance(
            model, matrix, schedule_indices, consumer, hp_balance, rods, effective_by_day
        )


def _add_rod_constraints(
    model: MilpHorizonModel,
    matrix: list,
    schedule_indices: list[int],
    rod: dict,
    ctx: dict,
    covered: set[int],
    *,
    running_day: date | None,
) -> None:
    """One heating rod: fuel-parent cap, store balance, off outside its slots, Live pulse limit."""
    if not rod["parent_heat_electric"]:
        _add_fuel_parent_rod_caps(model, matrix, schedule_indices, rod, ctx, covered)
    balance = ctx.get(STORE_BALANCE_CONTEXT_KEY)
    if balance is not None:
        _add_rod_store_balance(model, matrix, schedule_indices, rod, balance, covered)
    _force_rod_off_outside(model, rod, covered)
    if ctx.get("live_pulse_limit"):
        _add_live_rod_pulse_limit(model, matrix, rod, covered, running_day=running_day)


def _force_rod_off_outside(model: MilpHorizonModel, rod: dict, covered: set[int]) -> None:
    """No heat demand (or outside the window / book) on a slot → the rod stays off."""
    on_vars = model.consumer_on[rod["id"]]
    for index in range(len(on_vars)):
        if index not in covered:
            model.prob += (on_vars[index] == 0, f"{rod['id']}_rod_off_{index}")


def _add_live_rod_pulse_limit(
    model: MilpHorizonModel,
    matrix: list,
    rod: dict,
    covered: set[int],
    *,
    running_day: date | None,
) -> None:
    """A real rod hangs on a relay: no 15-minute flicker (SE keeps its goldens unchanged)."""
    for day in sorted({matrix[index].get("date") for index in covered}):
        add_max_pulses_per_day_constraints(
            model.prob,
            model.consumer_on[rod["id"]],
            [index for index in _indices_for_date(matrix, day) if index in covered],
            max_pulses=_max_pulses_per_day(rod),
            prefix=f"{rod['id']}_{day.isoformat()}",
            continuing=running_day is not None and day == running_day,
        )


def _thermal_day_want_kwh(
    ctx: dict,
    day: date,
    day_indices: list[int],
    daily_targets: dict[date, float],
) -> float:
    """Energy [kWh] the thermal consumer should deliver on ``day`` (before caps)."""
    slot_energy = list(ctx.get("slot_energy_kwh") or [])
    slot_aligned = bool(ctx.get("targets_slot_aligned")) and bool(slot_energy)
    if slot_aligned:
        return round(
            sum(
                float(slot_energy[index])
                for index in day_indices
                if index < len(slot_energy)
            ),
            3,
        )
    return _prorate_thermal_day_target_kwh(
        float(daily_targets.get(day, 0.0) or 0.0), len(day_indices)
    )


def _add_one_thermal_flex_consumer(
    model: MilpHorizonModel,
    matrix: list,
    schedule_indices: list[int],
    consumer: dict,
    ctx: dict,
    *,
    running_day: date | None,
    rods: list[dict] | None = None,
    rod_covered: dict[str, set[int]] | None = None,
) -> dict[date, float]:
    """Constraints of one thermal_annual consumer; returns the energy [kWh] it must deliver per day."""
    daily_targets: dict[date, float] = dict(ctx.get("daily_targets") or {})
    forced_indices = [int(i) for i in (ctx.get("forced_indices") or [])]
    if not daily_targets and not forced_indices:
        return {}
    cycle = _thermal_cycle_setup(matrix, consumer, ctx, forced_indices, running_day)
    forced_indices = cycle["forced_indices"]
    eligible_set = _thermal_on_setup(
        model, matrix, schedule_indices, consumer, forced_indices, cycle
    )
    target_days: list[tuple[date, list[int]]] = []
    for day in sorted(daily_targets):
        day_indices = [i for i in _indices_for_date(matrix, day) if i in eligible_set]
        if day_indices:
            target_days.append((day, day_indices))
    day_run = {
        "ctx": ctx,
        "matrix": matrix,
        "daily_targets": daily_targets,
        "forced": bool(forced_indices),
        "running_day": cycle["running_day"],
        "rods": rods or [],
        "rod_covered": rod_covered if rod_covered is not None else {},
        "max_pulses": _max_pulses_per_day(consumer),
        "blocked": cycle["blocked"],
        "cycling_slots": _cycling_slots_by_day(consumer, cycle, target_days),
    }
    effective_by_day: dict[date, float] = {}
    day_targets: list[tuple[date, pulp.LpAffineExpression, float]] = []
    for day, day_indices in target_days:
        effective, delivered = _add_thermal_day(model, consumer, day, day_indices, day_run)
        if effective > 1e-9:
            effective_by_day[day] = effective
            day_targets.append((day, delivered, effective))
    _add_day_delivery_targets(model, consumer, day_targets, forced=bool(forced_indices))
    return effective_by_day


def _thermal_cycle_setup(
    matrix: list,
    consumer: dict,
    ctx: dict,
    forced_indices: list[int],
    running_day: date | None,
) -> dict:
    """Live cycle memory (fork): carry-in, slots blocked by a running pause, min pause."""
    carry = dict(ctx.get("cycle_carry_in") or {})
    running_before = bool(carry.get("running"))
    if running_before and running_day is None and matrix:
        # Carry-in says the compressor runs: exempt the first day's first block.
        running_day = matrix[0]["date"]
    horizon = len(matrix)
    blocked = set(range(min(int(carry.get("pause_left_slots") or 0), horizon)))
    return {
        "carry": carry,
        "running_before": running_before,
        "running_day": running_day,
        "blocked": blocked,
        "min_off": min_off_slots(consumer),
        # The compressor lock wins over a comfort floor: it cannot run in its pause.
        "forced_indices": [index for index in forced_indices if index not in blocked],
    }


def _thermal_on_setup(
    model: MilpHorizonModel,
    matrix: list,
    schedule_indices: list[int],
    consumer: dict,
    forced_indices: list[int],
    cycle: dict,
) -> set[int]:
    """Run/pause limits (without forced hours) and forced slots; returns the eligible slots."""
    cid = consumer["id"]
    on_vars = model.consumer_on[cid]
    max_hours = _max_on_hours(consumer)
    if not forced_indices:
        # Structural run/pause limits only without a comfort floor (store overlay),
        # which may need longer runs than the cycle allows.
        add_max_on_duration_constraints(model.prob, on_vars, max_hours=max_hours, prefix=cid)
        add_min_off_constraints(
            model.prob,
            on_vars,
            min_off=cycle["min_off"],
            prefix=cid,
            on_before_horizon=cycle["running_before"],
        )
        add_cycle_carry_in_constraints(
            model.prob,
            on_vars,
            cycle["carry"],
            min_on=int(consumer.get("min_on_quarterhours", 1) or 1),
            max_hours=max_hours,
            prefix=cid,
        )
    else:
        add_cycle_carry_in_constraints(
            model.prob, on_vars, {"pause_left_slots": len(cycle["blocked"])}, min_on=1,
            max_hours=max_hours, prefix=cid,
        )
    # Sunrise: schedule_indices are book (SA1→SA2). Spec/plausibility WP is
    # book-window energy — require delivery only on those slots, using the
    # exact slot-aligned kWh (not calendar HDD × day_slots/96).
    eligible_set = set(
        consumer_thermal_eligible_indices(matrix, consumer, schedule_indices)
    )
    _force_thermal_on_slots(model, cid, on_vars, forced_indices, eligible_set)
    return eligible_set


def _cycling_slots_by_day(
    consumer: dict, cycle: dict, target_days: list[tuple[date, list[int]]]
) -> dict[date, int] | None:
    """ON slots per day the run/pause cycle allows (None: no cycle pause or forced hours)."""
    min_off = cycle["min_off"]
    if cycle["forced_indices"] or min_off <= 1:
        return None
    max_hours = _max_on_hours(consumer)
    carry = cycle["carry"]
    running_before = cycle["running_before"]
    blocked = cycle["blocked"]
    run_left = (
        max(0, max_hours - int(carry.get("run_elapsed_slots") or 0)) if running_before else 0
    )
    # A run already at its limit must stop at slot 0 and then pause.
    pause_left = len(blocked) if run_left or not running_before else max(len(blocked), min_off)
    return _max_on_slots_cycling_by_day(
        [(day, [i for i in indices if i not in blocked]) for day, indices in target_days],
        max_hours=max_hours,
        min_off=min_off,
        max_pulses=_max_pulses_per_day(consumer),
        run_left=run_left,
        pause_left=pause_left,
    )


def _add_thermal_day(
    model: MilpHorizonModel,
    consumer: dict,
    day: date,
    day_indices: list[int],
    run: dict,
) -> tuple[float, pulp.LpAffineExpression | None]:
    """Pulse limit and delivery expression of one day; returns (energy [kWh], delivery)."""
    from optimizer.milp_consumers import _delivery_energy_expr

    cid = consumer["id"]
    effective = _thermal_day_effective_kwh(model, consumer, day, day_indices, run)
    if effective <= 1e-9:
        return effective, None
    if not run["forced"]:
        add_max_pulses_per_day_constraints(
            model.prob,
            model.consumer_on[cid],
            day_indices,
            max_pulses=run["max_pulses"],
            prefix=f"{cid}_{day.isoformat()}",
            continuing=run["running_day"] is not None and day == run["running_day"],
        )
    delivered = _add_rod_day_heat(
        model,
        run["matrix"],
        run["rods"],
        day,
        day_indices,
        effective,
        _delivery_energy_expr(model, consumer, day_indices),
        run["rod_covered"],
    )
    return effective, delivered


def _add_day_delivery_targets(
    model: MilpHorizonModel,
    consumer: dict,
    day_targets: list[tuple[date, pulp.LpAffineExpression, float]],
    *,
    forced: bool,
) -> None:
    """Day delivery ≥ day energy; with ``preheat_storage_kwh`` heat may come a day early."""
    cid = consumer["id"]
    preheat_kwh = float(consumer.get("preheat_storage_kwh") or 0.0)
    if preheat_kwh > 1e-9 and not forced:
        add_cumulative_heat_targets(
            model.prob,
            [(delivered, kwh) for _, delivered, kwh in day_targets],
            storage_kwh=preheat_kwh,
            prefix=f"{cid}_thermal_cum",
        )
        return
    for day, delivered, effective in day_targets:
        model.prob += (
            delivered >= effective,
            f"{cid}_thermal_day_{day.isoformat()}",
        )


def _thermal_day_effective_kwh(
    model: MilpHorizonModel,
    consumer: dict,
    day: date,
    day_indices: list[int],
    run: dict,
) -> float:
    """Energy [kWh] the consumer must deliver on ``day``: the want, capped by what it can run."""
    from optimizer.consumer_power import power_limits_kw
    from optimizer.milp_consumers import _max_deliverable_kwh

    _, max_kw = power_limits_kw(consumer)
    max_deliverable = _max_deliverable_kwh(
        consumer, [index for index in day_indices if index not in run["blocked"]],
        dt_h=model.dt_h,
    )
    want = _thermal_day_want_kwh(run["ctx"], day, day_indices, run["daily_targets"])
    cycling_slots = run["cycling_slots"]
    if run["forced"]:
        op_max_kwh = max_deliverable
    elif cycling_slots is not None:
        op_max_kwh = cycling_slots.get(day, 0) * float(max_kw) * float(model.dt_h)
    else:
        op_slots = _max_on_slots_with_limits(
            len(day_indices),
            max_hours=_max_on_hours(consumer),
            max_pulses=run["max_pulses"],
        )
        op_max_kwh = op_slots * float(max_kw) * float(model.dt_h)
    if op_max_kwh < min(want, max_deliverable) - 1e-6:
        logger.info(
            "%s %s: Taktung begrenzt Tagesenergie auf %.2f kWh (Bedarf %.2f kWh) — "
            "max. Laufzeit / Mindest-Pause lassen nicht mehr zu.",
            consumer["id"],
            day.isoformat(),
            op_max_kwh,
            want,
        )
    return min(want, max_deliverable, op_max_kwh)


def _add_rod_day_heat(
    model: MilpHorizonModel,
    matrix: list,
    rods: list[dict],
    day: date,
    day_indices: list[int],
    effective: float,
    delivered,
    rod_covered: dict[str, set[int]],
):
    """Add the rods' heat to the day's delivery; each rod capped at the day's heat."""
    for rod in rods:
        # Rod heat (η = 1) replaces heat-pump electricity × JAZ; capped at the day's heat.
        eff = float(rod["parent_heat_efficiency"])
        rod_indices = [
            index
            for index in day_indices
            if index in set(consumer_thermal_eligible_indices(matrix, rod, day_indices))
        ]
        if not rod_indices:
            continue
        rod_kwh = _rod_energy_expr(model, rod, rod_indices)
        delivered = delivered + rod_kwh * (1.0 / eff)
        model.prob += (
            rod_kwh <= effective * eff,
            f"{rod['id']}_rod_cap_{day.isoformat()}",
        )
        rod_covered.setdefault(str(rod["id"]), set()).update(rod_indices)
    return delivered
