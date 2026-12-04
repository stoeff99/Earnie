"""Thermal flex basics: predicates, eligible slots, pulse limits.

Split from ``thermal_flex_context`` (import facade).
"""
from __future__ import annotations

from datetime import date
from typing import TYPE_CHECKING

import pulp

from house_config.generic_schedule import generic_allowed_slot_hours
from optimizer.charging_context import matrix_slot_datetime
from optimizer.live_thermal_binaries import is_relaxed_on_var

if TYPE_CHECKING:
    from optimizer.milp_horizon import MilpHorizonModel

THERMAL_MAX_ON_HOURS = 4
THERMAL_MAX_PULSES_PER_DAY = 4
# Context key of the Live store plan (``LiveStorePlan``) of a heat pump with a store.
LIVE_STORE_PLAN_KEY = "live_store_plan"
# Context key of a Live heating rod beside a fuel source: heat [kWh] it may have added by the
# end of each matrix slot (store room plus draw until then).
ROD_HEAT_CAPS_BY_SLOT_KEY = "heat_cap_by_slot_kwh"


def is_thermal_flex_consumer(consumer: dict) -> bool:
    return consumer.get("daily_target_source") == "thermal_annual"


def is_heating_rod_consumer(consumer: dict) -> bool:
    return consumer.get("daily_target_source") == "heating_rod"


def thermal_flex_window(consumer: dict) -> dict | None:
    window = consumer.get("thermal_flex_window")
    return window if isinstance(window, dict) and window else None


def consumer_thermal_eligible_indices(
    matrix: list,
    consumer: dict,
    schedule_indices: list[int],
) -> list[int]:
    """Erlaubte MILP-Slots für thermische Flex (optional Tagesfenster)."""
    window = thermal_flex_window(consumer)
    if not window:
        return list(schedule_indices)
    allowed_hours = generic_allowed_slot_hours(
        int(window.get("start_hour", 0)) % 24,
        float(window.get("start_shift_h", 0.0) or 0.0),
        float(window.get("duration_h", 24.0) or 24.0),
    )
    eligible: list[int] = []
    for index in schedule_indices:
        if index < 0 or index >= len(matrix):
            continue
        slot_dt = matrix_slot_datetime(matrix, index)
        if slot_dt.hour in allowed_hours:
            eligible.append(index)
    return eligible


def _indices_for_date(matrix: list, day: date) -> list[int]:
    return [
        index
        for index, row in enumerate(matrix)
        if row.get("date") == day
    ]


def _max_on_hours(consumer: dict) -> int:
    """Max consecutive ON slots (config ``max_on_quarterhours`` = real MILP slots)."""
    raw = consumer.get("max_on_quarterhours")
    if raw is not None:
        return max(1, int(raw))
    return THERMAL_MAX_ON_HOURS * 4  # legacy default was hours; keep ~same wall-clock


def _max_pulses_per_day(consumer: dict) -> int:
    raw = consumer.get("max_pulses_per_day")
    if raw is not None:
        return max(1, int(raw))
    return THERMAL_MAX_PULSES_PER_DAY


def _prorate_thermal_day_target_kwh(
    full_day_kwh: float,
    day_slots: int,
    *,
    dt_h: float | None = None,
) -> float:
    """Scale full-calendar HDD kWh to the fraction of the day present in the horizon."""
    from .slot_duration import DEFAULT_DT_H, slots_for_wall_hours, validate_dt_h

    if day_slots <= 0 or full_day_kwh <= 0.0:
        return 0.0
    dt = validate_dt_h(DEFAULT_DT_H if dt_h is None else dt_h)
    slots_per_day = slots_for_wall_hours(24.0, dt)
    if day_slots >= slots_per_day:
        return float(full_day_kwh)
    return round(float(full_day_kwh) * (day_slots * dt / 24.0), 3)


def _max_on_slots_with_limits(
    day_slots: int,
    *,
    max_hours: int,
    max_pulses: int,
) -> int:
    """Upper bound on ON hours under consecutive-ON and pulse caps."""
    if day_slots <= 0 or max_hours < 1 or max_pulses < 1:
        return 0
    by_pulses = max_hours * max_pulses
    if day_slots <= max_hours:
        return min(day_slots, by_pulses)
    # Need ≥1 OFF between pulses; max ON in N slots with run-length ≤ H is
    # N - N // (H + 1) (every window of H + 1 slots needs one OFF).
    gaps_needed = day_slots // (max_hours + 1)
    by_consecutive = day_slots - gaps_needed
    return min(day_slots, by_pulses, by_consecutive)


def add_max_on_duration_constraints(
    prob: pulp.LpProblem,
    on_vars: list,
    *,
    max_hours: int,
    prefix: str,
) -> None:
    """Verbietet mehr als max_hours aufeinanderfolgende EIN-Slots."""
    if max_hours < 1 or not on_vars:
        return
    horizon = len(on_vars)
    for start in range(horizon - max_hours):
        prob += (
            pulp.lpSum(on_vars[start : start + max_hours + 1]) <= max_hours,
            f"{prefix}_max_on_{start}",
        )


def add_max_pulses_per_day_constraints(
    prob: pulp.LpProblem,
    on_vars: list,
    day_indices: list[int],
    *,
    max_pulses: int,
    prefix: str,
    continuing: bool = False,
) -> None:
    """Begrenzt Block-Starts pro Kalendertag."""
    if max_pulses <= 0 or not day_indices:
        return
    sorted_idx = sorted(day_indices)
    starts: list = []
    for position, slot in enumerate(sorted_idx):
        if position == 0:
            prev_on: pulp.LpAffineExpression | int = 1 if continuing else 0
        else:
            prev_slot = sorted_idx[position - 1]
            prev_on = on_vars[prev_slot] if prev_slot == slot - 1 else 0
        # A Live on-variable relaxed in the far horizon (``live_thermal_binaries``) gets a
        # continuous start: a share of a start, like the on-variable is a share of the slot.
        relaxed = is_relaxed_on_var(on_vars[slot])
        start_var = pulp.LpVariable(
            f"{prefix}_start_{slot}",
            lowBound=0,
            upBound=1,
            cat=pulp.LpContinuous if relaxed else pulp.LpBinary,
        )
        prob += start_var >= on_vars[slot] - prev_on
        prob += start_var <= on_vars[slot]
        starts.append(start_var)
    if starts:
        prob += pulp.lpSum(starts) <= max_pulses



def _rod_energy_expr(model: MilpHorizonModel, rod: dict, indices: list[int]):
    from optimizer.milp_consumers import _delivery_energy_expr

    return _delivery_energy_expr(model, rod, indices)


def _force_thermal_on_slots(
    model: MilpHorizonModel,
    cid: str,
    on_vars: list,
    forced_indices: list[int],
    eligible_set: set[int],
) -> None:
    for index in forced_indices:
        if index not in eligible_set or index < 0 or index >= len(on_vars):
            continue
        model.prob += (on_vars[index] >= 1, f"{cid}_thermal_forced_{index}")


def _max_on_slots_cycling(
    day_slots: int,
    *,
    max_hours: int,
    min_off: int,
    max_pulses: int,
    run_left: int = 0,
    pause_left: int = 0,
) -> int:
    """Upper bound on ON slots for a cycling heat pump in one day starting at slot 0."""
    return _max_on_slots_cycling_by_day(
        [(date.min, list(range(day_slots)))],
        max_hours=max_hours,
        min_off=min_off,
        max_pulses=max_pulses,
        run_left=run_left,
        pause_left=pause_left,
    ).get(date.min, 0)


def _max_on_slots_cycling_by_day(
    days: list[tuple[date, list[int]]],
    *,
    max_hours: int,
    min_off: int,
    max_pulses: int,
    run_left: int = 0,
    pause_left: int = 0,
) -> dict[date, int]:
    """ON slots per day of one greedy schedule (run max, pause min) over the whole horizon.

    The run/pause state carries across midnight: a run that starts late in one day forces its
    pause into the next. A per-day bound that starts every day fresh overstates the second day
    and makes back-to-back capacity-bound targets infeasible. The greedy schedule obeys the
    run, pause and per-day start limits, so it is a witness: every day can deliver at least its
    count here at the same time. ``days`` holds each day's usable horizon indices; indices not
    listed (before the first day, gaps) count as OFF. ``run_left``/``pause_left`` describe
    horizon index 0 (live carry-in).
    """
    counts: dict[date, int] = {day: 0 for day, _ in days}
    slots = sorted((index, day) for day, indices in days for index in indices)
    running = run_left > 0
    run_room = run_left
    off_left = pause_left
    starts: dict[date, int] = {}
    previous = -1
    for index, day in slots:
        gap = index - previous - 1
        if gap > 0:
            if running:
                running = False
                off_left = min_off
            off_left = max(0, off_left - gap)
        previous = index
        if running and run_room > 0:
            run_room -= 1
            counts[day] += 1
            continue
        if running:
            running = False
            off_left = min_off
        if off_left > 0:
            off_left -= 1
            continue
        if starts.get(day, 0) >= max_pulses:
            continue
        starts[day] = starts.get(day, 0) + 1
        running = True
        run_room = max_hours - 1
        counts[day] += 1
    return counts


def add_min_off_constraints(
    prob: pulp.LpProblem,
    on_vars: list,
    *,
    min_off: int,
    prefix: str,
    on_before_horizon: bool = False,
) -> None:
    """After a stop (ON→OFF) stay OFF for ``min_off`` slots (compressor lock)."""
    if min_off <= 1 or not on_vars:
        return
    horizon = len(on_vars)
    for t in range(horizon):
        if t == 0:
            if not on_before_horizon:
                continue
            stop = 1 - on_vars[0]
        else:
            stop = on_vars[t - 1] - on_vars[t]
        for k in range(1, min_off):
            if t + k < horizon:
                prob += (on_vars[t + k] + stop <= 1, f"{prefix}_min_off_{t}_{k}")


def add_cycle_carry_in_constraints(
    prob: pulp.LpProblem,
    on_vars: list,
    carry: dict,
    *,
    min_on: int,
    max_hours: int,
    prefix: str,
) -> set[int]:
    """Slot-0 state from the live cycle memory; returns slots blocked by a running pause."""
    horizon = len(on_vars)
    if carry.get("running"):
        elapsed = int(carry.get("run_elapsed_slots") or 0)
        must_run = max(0, min_on - elapsed)
        for t in range(min(must_run, horizon)):
            prob += (on_vars[t] == 1, f"{prefix}_carry_min_on_{t}")
        run_left = max(0, max_hours - elapsed)
        if run_left + 1 <= horizon:
            prob += (
                pulp.lpSum(on_vars[: run_left + 1]) <= run_left,
                f"{prefix}_carry_max_on",
            )
        return set()
    pause_left = min(int(carry.get("pause_left_slots") or 0), horizon)
    for t in range(pause_left):
        prob += (on_vars[t] == 0, f"{prefix}_carry_pause_{t}")
    return set(range(pause_left))


def add_cumulative_heat_targets(
    prob: pulp.LpProblem,
    day_deliveries: list[tuple[pulp.LpAffineExpression, float]],
    *,
    storage_kwh: float,
    prefix: str,
) -> None:
    """Pre-heating across midnight: the building stores up to ``storage_kwh``.

    Per day: ``delivery + carry_in >= target + carry_out`` with ``0 <= carry <=
    storage_kwh`` at each midnight (heat may come early, never late). ``carry = 0``
    is the plain per-day rule, so this never makes a feasible plan infeasible.
    """
    carry_in: pulp.LpVariable | float = 0.0
    for index, (expr, target_kwh) in enumerate(day_deliveries):
        last = index == len(day_deliveries) - 1
        carry_out: pulp.LpVariable | float = (
            0.0
            if last
            else pulp.LpVariable(
                f"{prefix}_carry_{index}", lowBound=0.0, upBound=float(storage_kwh)
            )
        )
        prob += (
            expr + carry_in >= float(target_kwh) + carry_out,
            f"{prefix}_day_{index}",
        )
        carry_in = carry_out
