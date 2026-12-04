"""A grid charge in slots of the same price is planned at full power in the
first ones: a battery that slows down itself near full then still gets full
before the price goes up (live 2026-12-04: part power spread over a cheap
hour, 96 % at its end, topped up later at a dearer quarter)."""

from datetime import datetime, timedelta
from itertools import pairwise
from types import SimpleNamespace

from homeassistant.util import dt as dt_util

import custom_components.homebatteryassist  # noqa: F401
from custom_components.homebatteryassist.engine.forecast.consumption_forecast import (
    ForecastSlot,
)
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE,
    plan_batteries,
)
from custom_components.homebatteryassist.engine.sources.prices.price_points import (
    PricePoint,
)

T0 = datetime(2026, 12, 4, 3, 0, tzinfo=dt_util.UTC)
Q = timedelta(minutes=15)
H = timedelta(hours=1)


def _plan(soc: float):
    config = SimpleNamespace(
        capacity_kwh=5.12,
        min_soc=12.0,
        max_soc=100.0,
        max_charge_w=2500.0,
        max_discharge_w=2500.0,
        efficiency=0.85,
    )
    battery = SimpleNamespace(soc=soc, config=config)
    # One cheap hour (an hour price over four quarters), then a dear day.
    slots = [
        ForecastSlot(T0 + i * Q, T0 + (i + 1) * Q, 300.0, 300.0, "quarter")
        for i in range(4 * 12)
    ]
    prices = [PricePoint(T0, T0 + H, 0.45)] + [
        PricePoint(T0 + i * H, T0 + (i + 1) * H, 0.95) for i in range(1, 12)
    ]
    return plan_batteries([battery], slots, {}, prices, mode=MODE_ARBITRAGE, now=T0)


def test_grid_charge_first_at_full_power() -> None:
    plan = _plan(66.0)  # needs about 1.7 kWh: less than an hour at full power
    cheap = [slot.power_w for slot in plan.slots[:4]]
    assert sum(cheap) > 0
    # Full power first, the rest (if any) after it: never less before more.
    assert cheap[0] > 2400
    assert all(a >= b - 1e-6 for a, b in pairwise(cheap))
    assert cheap[-1] < 2400
    # The same energy as planned: full at the end of the cheap hour.
    assert plan.slots[3].soc >= 99.0
