"""Built-in planners: arbitrage own use and arbitrage with export.

- ``arbitrage`` (for own use): cost-optimal; may also charge from the grid when
  cheap, and discharges to cover the own consumption when expensive, but never
  exports battery energy to the grid.
- ``arbitrage_full`` (maximum profit): like arbitrage, but may also discharge
  to the grid when the export price makes that worthwhile.

The planner chooses per slot the battery power that minimises the expected
energy cost over the window:

    cost = sum(grid import * price - grid export * export price)
         + cycle_cost * energy through the battery
         + price_margin * energy from / for the grid in slots with an
           estimated price (steering: acting on an estimate must bring more)
         + STICK_MARGIN * energy the slot of now differs from the previous
           plan (steering: no flipping between cycles at a threshold)
         - value of the energy left at the end

with grid = house - PV + battery power (+ charging). Solved exactly by dynamic
programming over the stored energy, discretised in ``SOC_STEPS`` steps, within
the batteries' power limits, min/max state of charge and efficiency.

Peak shaving (``peak_w`` > 0): grid import above ``peak_w`` gets a high extra
cost, so energy is kept for expected peaks; below the peak reserve
(``peak_floor_wh``) only that import is discharged for. Night reserve
(``reserve_wh`` per slot): never discharged below during the night; where it is
not there when the sun comes up (``reserve_due``), the missing energy costs
``RESERVE_PENALTY`` per kWh, so it is charged from the grid at the cheapest
moment before. ``max_cycles_per_day``: when the
cheapest plan cycles more on a day, discharging on that day gets an extra cost
per kWh, raised (bisection) until the day is within the limit. What was
discharged already today (``discharged_today_wh``) counts too.

Without prices arbitrage is not possible and falls back to zero on the meter;
when only the first slots have no price (a gap until the first one), just those
are zero on the meter.

To make your own variant: copy this file (and change the relative imports, see
``nom.py``) to ``/config/homebatteryassist/planners/``.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import replace
from datetime import date
from typing import ClassVar

from homeassistant.util import dt as dt_util

from .base import (
    STANDBY_BELOW,
    Planner,
    PlannerInput,
    PlannerResult,
    discharge_room,
    grid_cost,
    may_discharge,
    outlook_split,
    stored_value,
)
from .zero_on_meter import follow

SOC_STEPS = 100  # resolution of the stored energy (1 % of the usable range)
CYCLE_SEARCH_STEPS = 6  # bisection steps for the cycle limit
CYCLE_SLACK = 0.01  # cycles a day may go over the limit (the plan has steps)
FIRST_PENALTY = 0.5  # extra cost per kWh the search starts with ...
MAX_PENALTY = 8.0  # ... and ends at
PEAK_PENALTY = 5.0  # extra cost per kWh imported above the peak limit
RESERVE_PENALTY = 5.0  # per kWh of night reserve missing when the sun comes up
MIN_GAIN_PER_KWH = 0.01  # a cycle must bring at least this per kWh discharged
# Per kWh the slot of now differs from the previous plan (steering only): a
# new plan changes what the batteries do now only when that brings at least
# this; else a price right at a threshold flips the plan every cycle.
STICK_MARGIN = 0.01
# The worth of a kWh in the batteries (for the price thresholds) is measured
# over this many levels around the planned stored energy (3 % of the usable
# range: one level alone is noisy with the fractional choices).
WORTH_LEVELS = 3
# The batteries' own standby use may take them this far (% of the capacity)
# under their minimum before it costs RESERVE_PENALTY per kWh: a top-up is
# planned at the cheapest moment before (the final check tops up only from
# STANDBY_BELOW, so it is not needed then).
STANDBY_SLACK = STANDBY_BELOW / 2


class _Powers(list[float]):
    """The planned powers, with the price thresholds per slot."""

    thresholds: list[tuple[float | None, float | None]]


def _cycles_per_day(data: PlannerInput, powers: list[float]) -> dict[date, float]:
    """Full cycles the plan itself makes per local day (the slot of now
    counts with the time left)."""
    days: dict[date, float] = {}
    for slot, power in zip(data.slots, powers, strict=False):
        if power < 0:
            day = dt_util.as_local(slot.start).date()
            days[day] = days.get(day, 0.0) - power * slot.hours / 1000
    capacity = data.battery.capacity_wh / 1000
    return {d: kwh / capacity for d, kwh in days.items()} if capacity else {}


def _optimise(
    data: PlannerInput,
    allow_export: bool,
    penalties: Mapping[date, float] | None = None,
) -> _Powers:
    """Dynamic programming over the stored energy (backward), then forward.

    ``penalties``: extra cost per kWh discharged on a local day, only to
    steer the choices (cycle limit). Also gives per slot the price thresholds (``thresholds``):
    what a kWh in the batteries is worth after the slot (the change of the
    cost of the rest of the plan with a little more or less stored), turned
    into the price above which using them pays and below which charging
    from the grid pays, after losses, wear and the margins.
    """
    battery = data.battery
    rules = data.rules
    eff = battery.efficiency
    span = max(battery.ceiling_wh - battery.floor_wh, 0.0)
    slots = data.slots
    # Per kWh discharged, steering only: the user's minimum margin on top of
    # a built-in floor, so a cycle that brings next to nothing is not done.
    extras = [
        (penalties.get(dt_util.as_local(s.start).date(), 0.0) if penalties else 0.0)
        + rules.min_margin
        + MIN_GAIN_PER_KWH
        for s in slots
    ]
    step = span / SOC_STEPS
    count = len(slots)
    # The batteries' own standby use: the levels count the stored energy
    # plus what standby took until then (``drift``), so a charge choice is
    # the same in every slot; after slot t a level below ``short[t]`` is
    # more than STANDBY_SLACK under the minimum and costs like a missing
    # reserve: the plan tops up before, at the cheapest moment.
    drift: list[float] = []
    lost = 0.0
    for s in slots:
        lost += battery.standby_wh(s.hours)
        drift.append(lost)
    # What standby took also made room: the highest level per slot (full) goes
    # up with it. Whole levels, never more than fits.
    gone = [0.0, *drift[:-1]]
    caps = [SOC_STEPS + (int(d / step + 1e-9) if step > 0 else 0) for d in gone]
    levels = (caps[-1] if caps else SOC_STEPS) + 1
    slack = STANDBY_SLACK * battery.capacity_wh / 100
    short = [
        min(math.ceil((d - slack) / step - 1e-9), levels - 1)
        if step > 0 and d > slack
        else 0
        for d in drift
    ]

    def level(wh: float) -> int:
        """The lowest level at or above ``wh`` stored."""
        if step <= 0 or wh <= battery.floor_wh:
            return 0
        return min(math.ceil((wh - battery.floor_wh) / step - 1e-9), levels - 1)

    # Night reserve per slot and the peak reserve, as levels.
    night = [level(s.reserve_wh) for s in slots]
    peak_level = level(battery.peak_floor_wh) if data.peak_w > 0 else 0

    # Value of energy left at the end: what it saves later, at the average
    # price, minus what using it then costs (wear, the minimum gain), as a
    # discharge now pays them too; else with flat prices nothing is used.
    avg_price = sum(s.price for s in slots) / count if count else 0.0
    # (Not the cycle limit's steering penalty: that is for discharging now.)
    # Energy kept for after the window counts on prices not even estimated
    # yet: as uncertain as the most uncertain slot (else keeping it would
    # look safer than discharging at an estimated price).
    unsure = max((s.price_margin for s in slots), default=0.0)
    later = max(
        avg_price * eff
        - data.cycle_cost
        - rules.min_margin
        - MIN_GAIN_PER_KWH
        - unsure,
        0.0,
    )
    # The sun after the window fills the battery again (``Outlook``): of what
    # is left, the part above what the house uses before that sun plus the
    # room the surplus cannot fill only pushes that surplus to the grid —
    # worth its export price, not the import price. (So in summer the battery
    # is used in the evening and night instead of the grid.)
    keep, overflow = outlook_split(data, span, eff, later)

    def left_value(wh: float) -> float:
        """The value of what is left (under the minimum: what is missing)."""
        if wh < 0:
            return wh / 1000 * later
        return stored_value(wh, keep, later, overflow)

    used = drift[-1] if drift else 0.0
    terminal = [-left_value(i * step - used) for i in range(levels)]

    # Charge hysteresis (as zero on the meter and the virtual batteries): once
    # the battery was full, it does not charge again until it has dropped
    # below the band under its maximum. The state per level: 1 = free to
    # charge, 0 = held (it was full and is still in the band).
    band = rules.charge_hysteresis * battery.capacity_wh / 100

    def free_to(taken: float) -> int:
        """The highest level below the band, after ``taken`` standby use."""
        if band <= 0:
            return levels
        return max(int((span - band + taken) / step), 0)

    tops = [free_to(d) for d in gone]  # before each slot
    tops_after = [free_to(d) for d in drift]
    flags = (0, 1) if band > 0 else (0,)

    def after(flag: int, level: float, t: int) -> int:
        """The state after reaching ``level`` in slot ``t`` from ``flag``."""
        if band <= 0:
            return 0
        if level >= caps[t] - 1e-9:
            return 0  # full: held until it drops below the band
        if level <= tops_after[t]:
            return 1  # below the band: free again
        return flag

    # Next level per slot, flag and level; a fraction means "cover the house
    # load, using part of a level" (see below).
    best_next: list[list[list[float]]] = [
        [[0] * levels for _ in flags] for _ in range(count)
    ]
    # What a fractional next level means: "surplus" (store the solar
    # surplus), "cover" (cover the house load), "max" (charge at the slot's
    # full power, also from the grid).
    kinds: list[list[list[str]]] = [
        [[""] * levels for _ in flags] for _ in range(count)
    ]
    future = [terminal for _ in flags]
    # The cost of the rest of the plan after each slot (per flag and level).
    rest: list[list[list[float]]] = [[] for _ in range(count)]
    for t in range(count - 1, -1, -1):
        rest[t] = future
        slot = slots[t]
        hours, net, price = slot.hours, slot.net_w, slot.price
        margin = slot.price_margin
        extra = extras[t]
        previous_w = data.previous_w if t == 0 else None

        def stick(
            power: float, hours: float = hours, was: float | None = previous_w
        ) -> float:
            """Steering: what changing the previous plan's power now costs."""
            if was is None:
                return 0.0
            return abs(power - was) * hours / 1000 * STICK_MARGIN

        sun = max(-net, 0.0)  # solar surplus: storing it needs no estimate
        export = slot.export_price if slot.export_price is not None else price
        up = int(slot.max_charge_w * hours * eff / step)
        down = int(slot.max_discharge_w * hours / eff / step)
        # Levels above what fits (never reached) stay infinite.
        current = [[math.inf] * levels for _ in flags]
        cap, top = caps[t], tops[t]
        reserve = night[t]
        normal = max(reserve, peak_level)  # discharging below: restricted
        lowest = short[t]

        def drifted(j: float, lowest: int = lowest) -> float:
            """What ending the slot at level ``j`` costs for the standby use
            taking the batteries under their minimum."""
            if j >= lowest:
                return 0.0
            return (lowest - j) * step / 1000 * RESERVE_PENALTY

        above_peak = max(net - data.peak_w, 0.0) if data.peak_w > 0 else 0.0
        # A periodic full charge in this slot (finalise adds it anyway): no
        # choice charges less than that.
        forced_w = data.forced.get(slot.start, 0.0)
        for flag in flags:
            choice = best_next[t][flag]
            kind = kinds[t][flag]
            for i in range(cap + 1):
                best = math.inf
                best_j: float = i
                best_kind = ""
                for j in range(max(0, i - down), min(cap, i + up) + 1):
                    if j > i and i > top and not flag and forced_w <= 0:
                        continue  # no top-up charge inside the hysteresis band
                    delta = (j - i) * step  # Wh stored
                    power = delta / (hours * eff) if delta >= 0 else delta * eff / hours
                    if (
                        forced_w > 0
                        and power < forced_w - 1e-6
                        and j < min(cap, i + up)
                    ):
                        continue  # less than the full charge
                    # Own use: never discharge more than the house needs (no export).
                    if not allow_export and power < 0 and power < -max(net, 0.0) - 1e-6:
                        continue
                    if power < 0 and not may_discharge(rules, price):
                        continue
                    if j < i and j < normal:
                        if j < reserve:
                            continue  # the night reserve stays
                        # Below the peak reserve: only for import above the peak.
                        deep = (min(i, normal) - j) * step * eff / hours
                        if deep > max(above_peak - (-power - deep), 0.0) + 1e-6:
                            continue
                    if (
                        power > max(-net, 0.0) + 1e-6
                        and rules.max_charge_price is not None
                        and price > rules.max_charge_price
                        and forced_w <= 0  # a full charge must happen
                    ):
                        continue  # charging from the grid only when cheap enough
                    cost = (
                        grid_cost(net + power, hours, price, export)
                        + abs(power) * hours / 1000 * data.cycle_cost
                        + (-power * hours / 1000 * extra if power < 0 else 0.0)
                        + (
                            (-power if power < 0 else max(power - sun, 0.0))
                            * hours
                            / 1000
                            * margin
                        )
                        + (
                            max(net + power - data.peak_w, 0.0)
                            * hours
                            / 1000
                            * PEAK_PENALTY
                            if data.peak_w > 0
                            else 0.0
                        )
                        + future[after(flag, j, t)][j]
                        + stick(power)
                    )
                    if slot.reserve_due and j < reserve:
                        cost += (reserve - j) * step / 1000 * RESERVE_PENALTY
                    cost += drifted(j)
                    if cost < best:
                        best, best_j, best_kind = cost, j, ""
                # Covering the house load exactly: discharge just that, also
                # when it is not a whole number of levels (valued as a mix of
                # the two levels around it). Without this the plan could only
                # discharge whole levels (e.g. 331 or 663 W for a 640 W load)
                # and would leave energy unused.
                # (At most the slot's discharge power: a larger load is
                # covered as far as it goes, not in whole levels only.)
                need = min(max(net, 0.0), slot.max_discharge_w)
                part = need * hours / eff / step if need > 0 else 0.0
                target = i - part
                if (
                    part > 0
                    and part != int(part)
                    and target >= normal
                    and may_discharge(rules, price)
                    and forced_w <= 0
                ):
                    low = int(target)
                    frac = target - low
                    cost = (
                        stick(-need)
                        + grid_cost(net - need, hours, price, export)
                        + need * hours / 1000 * data.cycle_cost
                        + need * hours / 1000 * (extra + margin)
                        + (
                            max(net - need - data.peak_w, 0.0)
                            * hours
                            / 1000
                            * PEAK_PENALTY
                            if data.peak_w > 0
                            else 0.0
                        )
                        + (1 - frac) * future[after(flag, low, t)][low]
                        + frac
                        * future[after(flag, min(low + 1, cap), t)][min(low + 1, cap)]
                    )
                    if slot.reserve_due and target < reserve:
                        cost += (reserve - target) * step / 1000 * RESERVE_PENALTY
                    cost += drifted(target)
                    if cost < best:
                        best, best_j, best_kind = cost, target, "cover"
                # Storing the solar surplus exactly: charge just that, also
                # when it is not a whole number of levels (else a small surplus
                # could only be exported, or rounded up with grid power).
                surplus = min(max(-net, 0.0), slot.max_charge_w)
                part = surplus * hours * eff / step if surplus > 0 else 0.0
                target = i + part
                if (
                    part > 0
                    and part != int(part)
                    and target <= cap
                    and surplus >= forced_w - 1e-6
                    and not (i > top and not flag)
                ):
                    low = int(target)
                    frac = target - low
                    cost = (
                        stick(surplus)
                        + grid_cost(net + surplus, hours, price, export)
                        + surplus * hours / 1000 * data.cycle_cost
                        + (1 - frac) * future[after(flag, low, t)][low]
                        + frac
                        * future[after(flag, min(low + 1, cap), t)][min(low + 1, cap)]
                    )
                    if slot.reserve_due and target < reserve:
                        cost += (reserve - target) * step / 1000 * RESERVE_PENALTY
                    cost += drifted(target)
                    if cost < best:
                        best, best_j, best_kind = cost, target, "surplus"
                # Charging at the slot's full power (also from the grid),
                # when that is not a whole number of levels (a short slot or
                # a low power would else charge less or not at all).
                full_w = slot.max_charge_w
                part = full_w * hours * eff / step if full_w > 0 else 0.0
                target = i + part
                grid_part = full_w > max(-net, 0.0) + 1e-6
                if (
                    part > 0
                    and part != int(part)
                    and target <= cap
                    and not (i > top and not flag)
                    and not (
                        grid_part
                        and rules.max_charge_price is not None
                        and price > rules.max_charge_price
                        and forced_w <= 0
                    )
                ):
                    low = int(target)
                    frac = target - low
                    cost = (
                        stick(full_w)
                        + grid_cost(net + full_w, hours, price, export)
                        + full_w * hours / 1000 * data.cycle_cost
                        + max(full_w - sun, 0.0) * hours / 1000 * margin
                        + (
                            max(net + full_w - data.peak_w, 0.0)
                            * hours
                            / 1000
                            * PEAK_PENALTY
                            if data.peak_w > 0
                            else 0.0
                        )
                        + (1 - frac) * future[after(flag, low, t)][low]
                        + frac
                        * future[after(flag, min(low + 1, cap), t)][min(low + 1, cap)]
                    )
                    if slot.reserve_due and target < reserve:
                        cost += (reserve - target) * step / 1000 * RESERVE_PENALTY
                    cost += drifted(target)
                    if cost < best:
                        best, best_j, best_kind = cost, target, "max"
                current[flag][i] = best
                choice[i] = best_j
                kind[i] = best_kind
        future = current

    # Forward pass, following the real stored energy (the nearest level picks
    # the choice).
    stored = battery.stored_wh
    # Held when it is (nearly) full now; else free to charge.
    flag = 0 if band <= 0 or stored >= battery.ceiling_wh - 1.0 or battery.held else 1
    powers = _Powers()
    powers.thresholds = []
    # Thresholds beyond this are the steering penalties (reserve, peak), no
    # price anyone can use.
    sane = 3 * max((abs(s.price) for s in slots), default=0.0) + 0.1
    for t, slot in enumerate(slots):
        # The level counts the standby use so far (see ``drift``).
        taken = drift[t - 1] if t > 0 else 0.0
        before = stored + taken
        i = min(max(round((before - battery.floor_wh) / step), 0), caps[t])
        j = best_next[t][flag][i]
        kind = kinds[t][flag][i]
        if kind == "max":
            # Charge at the slot's full power.
            room = max(battery.ceiling_wh - stored, 0.0) / (slot.hours * eff)
            power = min(slot.max_charge_w, room)
        elif kind == "surplus" or (j != int(j) and j > i):
            # Store the solar surplus with part of a level.
            room = max(battery.ceiling_wh - stored, 0.0) / (slot.hours * eff)
            power = min(max(-slot.net_w, 0.0), room)
        elif kind == "cover" or j != int(j):
            # Cover the house load with part of a level.
            power = -min(max(slot.net_w, 0.0), discharge_room(data, slot, stored))
        else:
            target = battery.floor_wh + int(j) * step
            if j > i and j == caps[t]:
                target = battery.ceiling_wh + taken  # full, also between levels
            delta = target - before if j != i else 0.0
            power = (
                delta / (slot.hours * eff) if delta >= 0 else delta * eff / slot.hours
            )
        power = max(min(power, slot.max_charge_w), -slot.max_discharge_w)
        if not allow_export and power < 0:
            power = max(power, -max(slot.net_w, 0.0))  # own use: no export
        stored += power * slot.hours * eff if power >= 0 else power * slot.hours / eff
        stored = max(stored - battery.standby_wh(slot.hours), 0.0)
        flag = after(flag, (stored + drift[t] - battery.floor_wh) / step, t)
        powers.append(power)
        # Only the levels that fit after this slot.
        fits = caps[min(t + 1, count - 1)] + 1
        powers.thresholds.append(
            _thresholds(
                rest[t][flag][:fits],
                (before - battery.floor_wh) / step if step > 0 else 0.0,
                (stored + drift[t] - battery.floor_wh) / step if step > 0 else 0.0,
                step,
                eff,
                data.cycle_cost + extras[t] + slot.price_margin,
                data.cycle_cost + slot.price_margin,
                sane,
            )
        )
    return powers


def _front_load(data: PlannerInput, powers: _Powers) -> _Powers:
    """A grid charge spread over slots of the same price: at full power in the
    first ones instead.

    The plan works in levels; where the price is the same (e.g. an hour
    price over four quarters) where in that time it charges costs the same,
    and it may plan part of the power in each slot. A battery that slows
    down itself near full then ends below the plan, and the rest is charged
    later at a higher price (live 2026-12-04: 1569 W planned in a cheap
    hour, 96 % at its end, topped up at a dearer quarter). Charging at full
    power first leaves the end of such a run free for that. Same energy per
    run, never more stored than at its end; only slots without a solar
    surplus (grid charge) and below the peak limit. A periodic full charge
    (``forced``) stays in its own slots: it is for one battery at its own
    power; moved, the other batteries would get part of it.
    """
    slots = data.slots
    t = 0
    while t < len(slots):
        start = slots[t]
        if start.price is None or start.net_w < 0 or powers[t] < 0:
            t += 1
            continue
        end = t
        while (
            end + 1 < len(slots)
            and slots[end + 1].price is not None
            and abs(slots[end + 1].price - start.price) < 1e-9
            and abs(slots[end + 1].price_margin - start.price_margin) < 1e-9
            and slots[end + 1].net_w >= 0
            and powers[end + 1] >= 0
        ):
            end += 1
        if end > t:
            run = range(t, end + 1)
            # Per slot what stays there: its part of a full charge.
            stays = {
                k: min(powers[k], max(data.forced.get(slots[k].start, 0.0), 0.0))
                for k in run
            }
            # Wh charged besides that.
            energy = sum((powers[k] - stays[k]) * slots[k].hours for k in run)
            for k in run:
                room = slots[k].max_charge_w
                if data.peak_w > 0:
                    room = min(room, max(data.peak_w - slots[k].net_w, 0.0))
                room = max(room, powers[k])  # never less than planned there
                own = (
                    min(room - stays[k], energy / slots[k].hours) if energy > 0 else 0.0
                )
                powers[k] = stays[k] + own
                energy -= own * slots[k].hours
        t = end + 1
    return powers


def _thresholds(
    table: list[float],
    start: float,
    end: float,
    step: float,
    eff: float,
    use_cost: float,
    charge_cost: float,
    sane: float,
) -> tuple[float | None, float | None]:
    """(use above, charge below) from the cost of the rest of the plan
    ``table`` (per level after the slot; the slot starts at level ``start``
    and ends at ``end``, may be fractions): a kWh less stored costs the rest
    of the plan ``down`` more, a kWh more saves ``up``. Using the batteries
    pays when the price is above ``down`` / efficiency plus the costs per
    kWh of using them; charging from the grid when it is below ``up`` x
    efficiency minus the costs of charging.

    Idle: ``down`` and ``up`` around ``start``. A slot that charges (or
    discharges) gets the worth of the energy it charges (discharges) on
    average, so the threshold says up to which price that block pays (the
    last kWh alone can be worth a little less: the plan works in levels).
    None at the floor / the top, or when it is a penalty, not a price."""
    levels = len(table)
    if step <= 0 or levels < 2 or eff <= 0:
        return None, None
    top = levels - 1
    start = min(max(start, 0.0), top)
    end = min(max(end, 0.0), top)
    position = start

    def at(pos: float) -> float:
        low = min(int(pos), levels - 1)
        high = min(low + 1, levels - 1)
        part = pos - low
        return (1 - part) * table[low] + part * table[high]

    def worth(low: float, high: float) -> float:
        """What a kWh stored between levels ``low`` and ``high`` saves."""
        return (at(low) - at(high)) / ((high - low) * step / 1000)

    use = charge = None
    if end > start + 0.5:
        charge = worth(start, end) * eff - charge_cost
    elif position + WORTH_LEVELS <= top + 1e-9:
        charge = worth(position, position + WORTH_LEVELS) * eff - charge_cost
    if end < start - 0.5:
        use = worth(end, start) / eff + use_cost
    elif position - WORTH_LEVELS >= -1e-9:
        use = worth(position - WORTH_LEVELS, position) / eff + use_cost
    if use is not None and (not math.isfinite(use) or abs(use) > sane):
        use = None
    if charge is not None and (not math.isfinite(charge) or abs(charge) > sane):
        charge = None
    return use, charge


WARM_SEARCH_STEPS = 3  # bisection steps when starting near the last penalty


class ArbitragePlanner(Planner):
    """Cost-optimal for own use (no battery energy to the grid)."""

    # The last cycle limit penalties per planner key and day (a warm start).
    _penalty: ClassVar[dict[str, dict[date, float]]] = {}

    key = "arbitrage"
    verified = True
    name = "Arbitrage own use"
    allow_export = False

    def plan(self, data: PlannerInput) -> PlannerResult:
        battery = data.battery
        gap = next((i for i, s in enumerate(data.slots) if s.price is not None), 0)
        if gap and all(s.price is not None for s in data.slots[gap:]):
            return self._after_gap(data, gap)
        if not data.priced or battery.ceiling_wh - battery.floor_wh <= 0:
            result = follow(data, False)
            result.strategy = "nom" if not data.priced else self.key
            return result
        powers = _optimise(data, self.allow_export)
        if data.max_cycles_per_day > 0:
            powers = self._within_cycles(data, powers)
        powers = _front_load(data, powers)
        return PlannerResult(
            list(powers), strategy=self.key, thresholds=powers.thresholds
        )

    def _after_gap(self, data: PlannerInput, gap: int) -> PlannerResult:
        """No price for the first ``gap`` slots: zero on the meter there, and
        the plan from the first price on with what the batteries have then."""
        battery = data.battery
        eff = battery.efficiency
        head = data.slots[:gap]
        followed = follow(replace(data, slots=head), False).powers
        start = data.slots[gap].start
        day = dt_util.as_local(start).date()
        same_day = dt_util.as_local(data.now).date() == day
        discharged = data.discharged_today_wh if same_day else 0.0
        stored = battery.stored_wh
        powers: list[float] = []
        for slot, own in zip(head, followed, strict=True):
            # A periodic full charge happens anyway.
            power = max(own, data.forced.get(slot.start, 0.0)) if own >= 0 else own
            powers.append(power)
            wh = power * slot.hours
            stored += wh * eff if wh >= 0 else wh / eff
            stored -= battery.standby_wh(slot.hours)
            stored = min(max(stored, 0.0), battery.capacity_wh)
            if wh < 0 and dt_util.as_local(slot.start).date() == day:
                discharged -= wh
        rest = self.plan(
            replace(
                data,
                now=start,
                slots=data.slots[gap:],
                battery=replace(battery, stored_wh=stored),
                previous_w=None,
                discharged_today_wh=discharged,
            )
        )
        return PlannerResult(
            [*powers, *rest.powers],
            strategy=rest.strategy,
            thresholds=[(None, None)] * gap + rest.thresholds
            if rest.thresholds is not None
            else None,
        )

    def _within_cycles(self, data: PlannerInput, powers: _Powers) -> _Powers:
        """The cheapest plan that keeps every day within the cycle limit
        (``powers``: the plan without it).

        Every day over it gets its own extra cost per kWh discharged, so a
        day whose cycles are used up does not hold back the next one. All
        days are searched together: a run of the plan per step.
        """
        limit = data.max_cycles_per_day + CYCLE_SLACK
        today = dt_util.as_local(data.now).date()
        capacity = data.battery.capacity_wh
        used = data.discharged_today_wh / capacity if capacity > 0 else 0.0
        left = max(limit - used, 0.0)  # today

        def over(candidate: list[float]) -> set[date]:
            return {
                day
                for day, cycles in _cycles_per_day(data, candidate).items()
                if cycles > (left if day == today else limit) + 1e-6
            }

        def run(penalties: Mapping[date, float]) -> tuple[_Powers, set[date]]:
            found = _optimise(data, self.allow_export, penalties)
            return found, over(found)

        days = over(powers)
        if not days:
            return powers
        # The extra cost hardly changes from one plan to the next: the search
        # starts around the last one (a few runs instead of a dozen).
        last = self._penalty.get(self.key, {})
        high = {
            d: min(last[d] * 1.3, MAX_PENALTY) if last.get(d) else FIRST_PENALTY
            for d in days
        }
        if left <= 0 and today in high:
            high[today] = MAX_PENALTY  # nothing left: no search needed
        low = dict.fromkeys(high, 0.0)
        best, bad = run(high)
        while any(high.get(d, 0.0) < MAX_PENALTY for d in bad):
            for day in bad:
                low[day] = high.get(day, 0.0)
                high[day] = min(max(low[day] * 2, FIRST_PENALTY), MAX_PENALTY)
            best, bad = run(high)
        best_bad = bad
        if left <= 0 and today in high:
            low[today] = MAX_PENALTY
        warm = [d for d in high if last.get(d) and not low[d]]
        if warm:
            trial = {**high, **{d: last[d] * 0.7 for d in warm}}
            _, bad = run(trial)
            for day in warm:
                (low if day in bad else high)[day] = trial[day]
        steps = WARM_SEARCH_STEPS if all(low.values()) else CYCLE_SEARCH_STEPS
        if all(high[d] - low[d] < 1e-9 for d in high):
            steps = 0
        for _ in range(steps):
            middle = {d: (low[d] + high[d]) / 2 for d in high}
            _, bad = run(middle)
            for day, penalty in middle.items():
                (low if day in bad else high)[day] = penalty
        self._penalty[self.key] = dict(high)
        if steps or warm:
            # Every day was searched on its own: check them together.
            found, bad = run(high)
            if bad <= best_bad:
                return found
        return best


class ArbitrageFullPlanner(ArbitragePlanner):
    """Maximum profit: may also discharge to the grid."""

    key = "arbitrage_full"
    verified = False
    name = "Arbitrage with export"
    allow_export = True
