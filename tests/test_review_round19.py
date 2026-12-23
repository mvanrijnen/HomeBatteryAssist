"""Review round 19: a full charge stays with its battery, a gap before the
first price only affects that part, frozen PV and device sensors."""

from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import async_fire_time_changed

from custom_components.homebatteryassist.const import (
    CONF_PHASES,
    DEFAULT_CYCLE_COST,
    DEFAULT_EXPORT_FACTOR,
    SUBENTRY_EXCLUDED_LOAD,
    SUBENTRY_PV_SOURCE,
)
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE,
    MODE_NOM,
    compare_modes,
    plan_batteries,
)

from .test_battery_plan import T0, H, _battery, _prices, _slots
from .test_measurements import _set, _setup, _subentry

HOUSE = "custom_components.homebatteryassist.engine.measure.house_measurement"


def _two(soc_a: float, soc_b: float) -> list[SimpleNamespace]:
    batteries = [_battery(soc=soc_a), _battery(soc=soc_b)]
    for battery, name in zip(batteries, "ab", strict=True):
        battery.config.id = name
    return batteries


def _charged(plan) -> list[float]:
    return [round(max(s.power_w, 0.0)) for s in plan.slots]


def test_a_full_charge_is_not_moved_to_the_other_battery() -> None:
    """Battery a is due in the last two of four slots with the same price:
    the other battery gets nothing, and it is not charged earlier."""
    forced = {T0 + 2 * H: 1000.0, T0 + 3 * H: 1000.0}
    plan = plan_batteries(
        _two(50.0, 50.0),
        _slots([0.0] * 4),
        {},
        _prices([0.30] * 4),
        mode=MODE_ARBITRAGE,
        forced=forced,
        forced_by={start: {"a": w} for start, w in forced.items()},
    )
    charged = _charged(plan)
    assert charged[:2] == [0, 0]
    assert sum(charged) == pytest.approx(2000, abs=150)  # the plan's levels


def test_a_grid_charge_is_still_done_at_full_power_first() -> None:
    """Besides the full charge, a cheap block is still charged up front."""
    forced = {T0 + 3 * H: 500.0}
    plan = plan_batteries(
        _two(10.0, 10.0),
        _slots([0.0] * 4 + [3000.0] * 2),
        {},
        _prices([0.10] * 4 + [0.60] * 2),
        mode=MODE_ARBITRAGE,
        forced=forced,
        forced_by={T0 + 3 * H: {"a": 500.0}},
    )
    charged = _charged(plan)[:4]
    assert charged[0] == max(charged) and charged[0] > 3000
    assert charged[0] >= charged[1] >= charged[2]


def test_no_price_for_the_first_slots() -> None:
    """Zero on the meter until the first price, arbitrage from there on."""
    house = [400.0] * 2 + [500.0] * 4
    known = _prices([0.0, 0.0, 0.10, 0.10, 0.50, 0.50])[2:]
    plans = {
        mode: plan_batteries([_battery(soc=30.0)], _slots(house), {}, known, mode=mode)
        for mode in (MODE_ARBITRAGE, MODE_NOM)
    }
    plan = plans[MODE_ARBITRAGE]
    assert plan.strategy == MODE_ARBITRAGE
    assert [s.power_w for s in plan.slots[:2]] == [-400.0, -400.0]
    assert plan.slots[2].power_w > 100  # charges when it is cheap
    assert [s.power_w for s in plan.slots[4:]] == [-500.0, -500.0]
    # The state of charge goes on through the gap.
    assert plan.slots[1].soc == pytest.approx(30 - 2 * 0.4 / 0.9 / 5 * 100, abs=0.2)
    # Costs and savings are known, and the plans are comparable.
    assert plan.saving > plans[MODE_NOM].saving
    rows = compare_modes(
        plans,
        MODE_ARBITRAGE,
        MODE_NOM,
        DEFAULT_EXPORT_FACTOR,
        DEFAULT_CYCLE_COST,
    )
    difference = plan.saving - plans[MODE_NOM].saving
    assert rows[-1][1] == pytest.approx(difference, abs=0.01)


def test_no_price_at_all_is_still_zero_on_the_meter() -> None:
    plan = plan_batteries(
        [_battery()], _slots([400.0] * 3), {}, [], mode=MODE_ARBITRAGE
    )
    assert plan.strategy == MODE_NOM and plan.saving is None


def test_full_charge_during_the_gap() -> None:
    """A periodic full charge in a slot without a price still happens."""
    plan = plan_batteries(
        _two(50.0, 50.0),
        _slots([0.0] * 4),
        {},
        _prices([0.0, 0.30, 0.30, 0.30])[1:],
        mode=MODE_ARBITRAGE,
        forced={T0: 1000.0},
        forced_by={T0: {"a": 1000.0}},
    )
    assert _charged(plan)[0] == 1000
    assert sum(_charged(plan)) == pytest.approx(1000, abs=150)


async def test_price_gap_told_once(hass: HomeAssistant) -> None:
    entry = await _setup(hass, {CONF_PHASES: 1, "sensor_l1": "sensor.grid"})
    forecast = entry.runtime_data.forecast
    forecast.plan_mode = MODE_ARBITRAGE
    later = [p for p in _prices([0.1] * 5) if p.start >= T0 + 2 * H]
    for _ in range(2):
        forecast._explain_price_gap(later, T0)
    keys = [d["key"] for d in entry.runtime_data.decisions.entries]
    assert keys.count("price_gap") == 1
    forecast._explain_price_gap(later, T0 + 2 * H)  # there now
    assert forecast._price_gap is None


class _Frozen:
    """A grid that keeps reporting, and a device that stops doing so."""

    def __init__(self, hass, freezer, entry, sensor: str) -> None:
        self.hass, self.freezer, self.sensor = hass, freezer, sensor
        self.measurements = entry.runtime_data.measurements
        self.decisions = entry.runtime_data.decisions

    async def run(self, minutes: int, grid: str, device: str | None = None) -> None:
        for _ in range(minutes):
            self.freezer.tick(timedelta(minutes=1))
            # A real meter changes all the time (each change is an update).
            _set(self.hass, "sensor.grid", str(float(grid) + 7))
            _set(self.hass, "sensor.grid", grid)
            if device is not None:
                _set(self.hass, self.sensor, device)
            async_fire_time_changed(self.hass)
            await self.hass.async_block_till_done()

    def told(self) -> list[str]:
        return [
            d["key"]
            for d in self.decisions.entries
            if d["key"].startswith(("device_", "consumption_"))
        ]


async def _frozen(hass, freezer, kind: str) -> _Frozen:
    freezer.move_to(datetime(2026, 11, 16, 12, 0, tzinfo=dt_util.UTC))
    _set(hass, "sensor.grid", "500")
    _set(hass, "sensor.device", "3000")
    entry = await _setup(
        hass,
        {CONF_PHASES: 1, "sensor_l1": "sensor.grid"},
        [_subentry(kind, "Device", "sensor.device")],
    )
    return _Frozen(hass, freezer, entry, "sensor.device")


@pytest.mark.frozen_grid
async def test_frozen_pv(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch
) -> None:
    """By day: unknown for a while, then 0 W; reported again: counted again,
    also with the same value."""
    monkeypatch.setattr(f"{HOUSE}.is_up", lambda _hass: True)
    test = await _frozen(hass, freezer, SUBENTRY_PV_SOURCE)
    await test.run(5, "500", "3000")
    assert test.measurements.power == 3500.0
    await test.run(29, "500")
    assert test.measurements.power == 3500.0
    await test.run(3, "500")
    assert test.measurements.power is None and not test.measurements.pv_known
    assert test.measurements.meter_flow.grid_w == 500.0
    assert test.measurements.meter_flow.phase_pv_w == (0.0,)
    assert test.measurements.pv_per_source() == [None]
    await test.run(31, "500")
    assert test.measurements.power == 500.0
    await test.run(2, "500", "3000")
    assert test.measurements.power == 3500.0
    told = test.told()
    assert told.count("device_stale") == told.count("device_stale_ended") == 1
    assert "consumption_unavailable" not in told


@pytest.mark.frozen_grid
async def test_frozen_pv_at_night_is_no_consumption(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch
) -> None:
    """The sun is down: 0 W at once, the batteries go on."""
    monkeypatch.setattr(f"{HOUSE}.is_up", lambda _hass: False)
    test = await _frozen(hass, freezer, SUBENTRY_PV_SOURCE)
    await test.run(3, "500", "3000")
    await test.run(32, "500")
    assert test.measurements.power == 500.0
    assert test.measurements.flow.phase_house_w == (500.0,)


@pytest.mark.frozen_grid
async def test_frozen_excluded_device(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory
) -> None:
    """A car charger's sensor: unknown after an hour, until it reports."""
    test = await _frozen(hass, freezer, SUBENTRY_EXCLUDED_LOAD)
    await test.run(3, "3400", "3000")
    await test.run(55, "3400")
    assert test.measurements.power == 400.0
    await test.run(8, "3400")
    assert test.measurements.power is None
    await test.run(1, "3400", "3000")
    assert test.measurements.power == 400.0


@pytest.mark.frozen_grid
async def test_a_slow_or_idle_sensor_is_not_frozen(
    hass: HomeAssistant, freezer: FrozenDateTimeFactory, monkeypatch
) -> None:
    """One that always reports every 15 minutes gets longer; one near 0 W is
    left alone."""
    monkeypatch.setattr(f"{HOUSE}.is_up", lambda _hass: True)
    test = await _frozen(hass, freezer, SUBENTRY_PV_SOURCE)
    for _ in range(3):
        await test.run(14, "500")
        await test.run(1, "500", "3000")
    await test.run(40, "500")
    assert test.measurements.power == 3500.0
    await test.run(8, "500")
    assert test.measurements.power is None
    await test.run(1, "500", "10")
    await test.run(90, "500")
    assert test.measurements.power == 510.0
    assert test.measurements.frozen_devices == set()
