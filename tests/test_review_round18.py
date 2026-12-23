"""Review round 18: the cycle limit counts what was discharged already today,
and a price or PV source that drops out for a while does not drop the plan."""

from __future__ import annotations

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

from custom_components.homebatteryassist.const import (
    CONF_HISTORY_INTERVAL,
    CONF_MAX_CURRENT,
    CONF_PHASES,
    CONF_PRICE_FORECAST,
    CONF_PV_FORECAST,
    DOMAIN,
)
from custom_components.homebatteryassist.engine.coordinator import KEEP_FOR
from custom_components.homebatteryassist.engine.forecast.consumption_forecast import (
    ForecastSlot,
)
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE_FULL,
    cycles_per_day,
    plan_batteries,
)
from custom_components.homebatteryassist.engine.planning.planners.arbitrage import (
    ArbitragePlanner,
)
from custom_components.homebatteryassist.engine.sources.prices.price_points import (
    PricePoint,
)

from .test_battery_plan import _battery

NOW = datetime(2026, 11, 16, 12, 0, tzinfo=dt_util.UTC)
H = timedelta(hours=1)
CAPACITY = 5.0
# Two cheap and two expensive blocks per day.
DAY = [0.05] * 6 + [0.60] * 6 + [0.05] * 6 + [0.62] * 6


@pytest.fixture(autouse=True)
def cold_start():
    """No penalties left from another test."""
    ArbitragePlanner._penalty.clear()
    yield
    ArbitragePlanner._penalty.clear()


def _midnight() -> datetime:
    return dt_util.as_utc(dt_util.start_of_local_day(dt_util.as_local(NOW)))


def _plan(first: int, soc: float, done: float, days: int = 1, limit: float = 1.0):
    """The plan from hour ``first`` of the day, ``done`` kWh discharged."""
    start = _midnight()
    hours = range(first, 24 * days)
    return plan_batteries(
        [_battery(soc=soc)],
        [ForecastSlot(start + i * H, start + (i + 1) * H, 0, 0, "hour") for i in hours],
        {},
        [
            PricePoint(start + i * H, start + (i + 1) * H, DAY[i % 24] + i * 0.0001)
            for i in hours
        ],
        mode=MODE_ARBITRAGE_FULL,
        export_factor=1.0,
        max_cycles_per_day=limit,
        now=start + first * H,
        discharged_today_kwh=done,
    )


def _follow_a_day(limit: float) -> float:
    """Plan again every 3 hours and do what the plan says: the cycles made."""
    soc, done = 10.0, 0.0
    for hour in range(0, 24, 3):
        for slot in _plan(hour, soc, done, limit=limit).slots[:3]:
            done += max(-slot.power_w, 0.0) / 1000
            soc = slot.soc
    return done / CAPACITY


def test_cycle_limit_holds_when_planning_again() -> None:
    """Every new plan counts what was discharged before it today."""
    assert _follow_a_day(0.0) > 1.4  # without a limit
    assert 0.5 < _follow_a_day(1.0) <= 1.02


def test_a_used_up_day_leaves_the_next_one_alone() -> None:
    """Today's cycles are used up: nothing discharged today, but tomorrow as
    much as the limit allows."""
    plan = _plan(12, 90.0, done=CAPACITY * 1.1, days=2)
    today = dt_util.as_local(NOW).date()
    cycles = cycles_per_day(plan)
    assert cycles.get(today, 0.0) == pytest.approx(0.0, abs=0.001)
    assert 0.5 < cycles[today + timedelta(days=1)] <= 1.02


def test_every_day_within_the_limit_also_from_a_warm_start() -> None:
    """Several days over the limit, searched together; again near the last."""
    free = _plan(0, 10.0, 0.0, days=2, limit=0.0)
    assert max(cycles_per_day(free).values()) > 1.2
    for _ in range(2):
        cycles = cycles_per_day(_plan(0, 10.0, 0.0, days=2))
        assert max(cycles.values()) <= 1.02
        assert min(cycles.values()) > 0.5


async def _setup(hass: HomeAssistant, options: dict) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_PHASES: 1, CONF_MAX_CURRENT: 35, "sensor_l1": "sensor.l1"},
        options={CONF_HISTORY_INTERVAL: 15, **options},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _set_prices(hass: HomeAssistant, price: float, hours: int) -> None:
    hass.states.async_set(
        "sensor.prices",
        str(price),
        {
            "unit_of_measurement": "EUR/kWh",
            "prices": [
                {
                    "start": (NOW + i * H).isoformat(),
                    "end": (NOW + (i + 1) * H).isoformat(),
                    "price": price,
                }
                for i in range(hours)
            ],
        },
    )


async def test_prices_stay_while_their_sensor_is_away(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Unavailable: no recalculation, and the last prices stay in use; back:
    the new ones."""
    freezer.move_to(NOW)
    _set_prices(hass, 0.25, 40)
    entry = await _setup(hass, {CONF_PRICE_FORECAST: "sensor.prices"})
    forecast = entry.runtime_data.forecast
    before = forecast.data
    hass.states.async_set("sensor.prices", "unavailable", {})
    freezer.tick(timedelta(seconds=15))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()
    assert forecast.data is before

    freezer.move_to(NOW + 2 * H)
    await forecast.async_refresh()
    data = forecast.data
    assert data.window.end == NOW + 40 * H
    assert [p.price for p in data.prices] == [0.25] * 38
    assert data.price_unit == "EUR/kWh"
    assert "import" in forecast.kept_prices

    _set_prices(hass, 0.30, 30)
    await forecast.async_refresh()
    assert forecast.data.window.end == NOW + 30 * H
    assert forecast.data.prices[0].price == 0.30
    assert not forecast.kept_prices


async def test_kept_prices_end(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """Not longer than KEEP_FOR, and not past their own end."""
    freezer.move_to(NOW)
    _set_prices(hass, 0.25, 40)
    entry = await _setup(hass, {CONF_PRICE_FORECAST: "sensor.prices"})
    forecast = entry.runtime_data.forecast
    hass.states.async_set("sensor.prices", "unavailable", {})
    freezer.move_to(NOW + KEEP_FOR + H)
    await forecast.async_refresh()
    assert forecast.data.window.is_empty and not forecast.kept_prices
    points = [PricePoint(NOW, NOW + 2 * H, 0.1)]
    assert forecast._keep("x", points, NOW)[0] == points
    assert forecast._keep("x", [], NOW + H)[0] == points
    assert forecast._keep("x", [], NOW + 2 * H)[0] == []


async def test_pv_forecast_stays_while_a_source_is_away(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """One of two PV sources (or both) gives nothing: the last complete
    forecast stays in use, and is not learned from."""
    freezer.move_to(NOW)
    full = {NOW + h * H: 100.0 for h in range(36)}
    answers = {"east": full, "west": full}

    async def read(_hass, entry_ids):
        return dict(answers.get(entry_ids[0], {}))

    with patch(
        "custom_components.homebatteryassist.engine.sources.pv_forecasts.solar_forecast_integrations.async_get_pv_forecast",
        AsyncMock(side_effect=read),
    ):
        entry = await _setup(hass, {CONF_PV_FORECAST: ["east", "west"]})
        forecast = entry.runtime_data.forecast
        assert forecast.data.pv_now_w == 200.0 and not forecast.pv_partial
        del answers["west"]
        await forecast.async_refresh()
        assert forecast.data.pv_now_w == 200.0 and forecast.pv_partial
        del answers["east"]
        await forecast.async_refresh()
        assert forecast.data.pv_now_w == 200.0 and not forecast.data.window.is_empty
        answers.update(east=full, west={k: 50.0 for k in full})
        await forecast.async_refresh()
        assert forecast.data.pv_now_w == 150.0 and not forecast.pv_partial


async def test_discharged_today(hass: HomeAssistant) -> None:
    """Only the energy since today's midnight, not the last counted day's."""
    entry = await _setup(hass, {})
    batteries = entry.runtime_data.batteries
    assert batteries.discharged_today("b", NOW) == 0.0
    batteries.stats["b"] = {
        "charged_kwh": 9.0,
        "discharged_kwh": 7.5,
        "days": [{"date": "2026-11-16", "charged": 8.0, "discharged": 5.0}],
    }
    assert batteries.discharged_today("b", NOW) == 2.5
    assert batteries.discharged_today("b", NOW + 24 * H) == 0.0
    del batteries.stats["b"]
