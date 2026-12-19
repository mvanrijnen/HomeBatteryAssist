"""Plan summary: waiting with more stored than the next supply takes (#4).

The *Now* line says how much the next supply needs and what the rest is kept
for; the *Plan* line names the batteries' own standby use when it alone costs
what makes the plan worse than no battery."""

from datetime import datetime, timedelta

import pytest
from homeassistant.util import dt as dt_util

import custom_components.homebatteryassist  # noqa: F401
from custom_components.homebatteryassist.engine.explain.plan_summary import (
    plan_summary,
)
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE,
    BatteryPlan,
    PlanSlot,
)

T0 = datetime(2026, 12, 16, 17, 0, tzinfo=dt_util.UTC)  # a Wednesday
Q = timedelta(minutes=15)
FLOOR = 10.0


@pytest.fixture(autouse=True)
def utc():
    """Local time = UTC (the times in the texts are local)."""
    before = dt_util.get_default_time_zone()
    dt_util.set_default_time_zone(dt_util.UTC)
    yield
    dt_util.set_default_time_zone(before)


def _plan(drift: float, later_supply: bool = False, saving: float = -0.10):
    """Full battery (5 kWh), idle 4 h, supply 2 kWh in 2 h, idle 20 h; the
    idle slots lose ``drift`` % each (standby use)."""
    slots = []
    soc = 100.0
    start = T0

    def add(power_w, grid_w, price, count, drop):
        nonlocal soc, start
        for _ in range(count):
            soc -= drop
            slots.append(PlanSlot(start, start + Q, power_w, soc, grid_w, price))
            start += Q

    add(0.0, 500.0, 0.30, 16, drift)
    add(-1000.0, 0.0, 0.40, 8, 5.0)  # 1 kW x 2 h = 2 kWh = 40 %
    if later_supply:
        add(0.0, 500.0, 0.30, 16, drift)
        add(-1000.0, 0.0, 0.41, 4, 5.0)
        add(0.0, 500.0, 0.30, 60, drift)
    else:
        add(0.0, 500.0, 0.30, 80, drift)
    return BatteryPlan(
        MODE_ARBITRAGE,
        MODE_ARBITRAGE,
        slots,
        cost=10.0 - saving,
        cost_without=10.0,
        capacity_kwh=5.0,
        value_per_kwh=0.30,
        start_soc=100.0,
    )


def _summary(plan, lang="nl"):
    return plan_summary(plan, plan.slots, T0, plan.strategy, FLOOR, lang, "EUR")


def test_rest_kept_for_the_standby_use():
    plan = _plan(drift=0.25)  # 80 idle slots after: 20 % = 1 kWh
    nl = _summary(plan)
    assert nl["now"].startswith("Wachten tot ")
    assert (
        "Het leveren vandaag vraagt 2,0 kWh van de 4,5 kWh boven het minimum"
        in nl["now"]
    )
    assert "eigen stand-by verbruik van de batterijen (verwacht 1,0 kWh" in nl["now"]
    # Worse than no battery, explained by the standby use (24 % = 1.2 kWh).
    assert "duurder dan geen batterij, door het eigen stand-by verbruik" in nl["plan"]
    assert "(1,2 kWh, ongeveer € 0,36)" in nl["plan"]
    en = _summary(plan, "en")
    assert "Supplying today takes 2.0 kWh of the 4.5 kWh above the minimum" in en["now"]
    assert "the batteries' own standby use (expected 1.0 kWh" in en["now"]


def test_rest_kept_for_a_later_supply():
    nl = _summary(_plan(drift=0.25, later_supply=True))
    assert "de rest blijft als buffer voor later leveren (do " in nl["now"]


def test_rest_after_the_plan_without_standby_use():
    nl = _summary(_plan(drift=0.0, saving=0.20))
    assert "de rest blijft als buffer voor na " in nl["now"]
    assert "stand-by" not in nl["plan"]
    assert "Verwachte winst tot " in nl["plan"]


def test_no_part_when_the_next_supply_takes_most():
    plan = _plan(drift=0.25)
    # Only 2.2 kWh above the minimum: the 2 kWh supply takes almost all.
    nl = plan_summary(plan, plan.slots, T0, plan.strategy, 56.0, "nl", "EUR")
    assert "boven het minimum" not in nl["now"]


def test_standby_not_named_when_it_does_not_explain_the_loss():
    nl = _summary(_plan(drift=0.25, saving=-1.00))
    assert "duurder dan geen batterij." in nl["plan"]
    assert "stand-by" not in nl["plan"]


def test_story_says_what_the_rest_is_kept_for():
    """The plan story (Last decision) tells the same as the summary."""
    from custom_components.homebatteryassist.engine.explain.plan_story import (
        plan_story,
    )

    plan = _plan(drift=0.25)
    text = plan_story(plan, {}, T0, "nl", 0.9, 0.05, False, None, (), "EUR", FLOOR)
    assert "ze bewaren hun energie voor " in text
    assert "Het leveren vandaag vraagt 2,0 kWh van de 4,5 kWh boven het minimum" in text
    assert "eigen stand-by verbruik van de batterijen (verwacht 1,0 kWh" in text
    # Without the minimum (older callers): as before.
    old = plan_story(plan, {}, T0, "nl", 0.9, 0.05, False)
    assert "boven het minimum" not in old


def test_supplies_of_one_day_counted_together():
    """A plan that supplies in short blocks: all of that day count, and only
    a supply on another day is 'later'."""
    slots = []
    soc = 100.0
    start = T0

    def add(power_w, grid_w, price, count, drop):
        nonlocal soc, start
        for _ in range(count):
            soc -= drop
            slots.append(PlanSlot(start, start + Q, power_w, soc, grid_w, price))
            start += Q

    add(0.0, 500.0, 0.30, 8, 0.0)  # 17:00-19:00 wait
    add(-1000.0, 0.0, 0.40, 1, 5.0)  # 19:00 0.25 kWh
    add(0.0, 500.0, 0.30, 4, 0.0)
    add(-1000.0, 0.0, 0.41, 3, 5.0)  # 20:15 0.75 kWh
    add(0.0, 500.0, 0.30, 4, 0.0)
    add(-1000.0, 0.0, 0.40, 4, 5.0)  # 22:00 1 kWh
    add(0.0, 500.0, 0.30, 20, 0.0)  # past midnight
    add(-1000.0, 0.0, 0.42, 2, 5.0)  # Thu 04:00
    add(0.0, 500.0, 0.30, 20, 0.0)
    plan = BatteryPlan(
        MODE_ARBITRAGE,
        MODE_ARBITRAGE,
        slots,
        10.0,
        10.2,
        capacity_kwh=5.0,
        value_per_kwh=0.30,
        start_soc=100.0,
    )
    nl = _summary(plan)
    assert "Het leveren vandaag vraagt 2,0 kWh van de 4,5 kWh" in nl["now"]
    assert "later leveren (do 04:00)" in nl["now"]
