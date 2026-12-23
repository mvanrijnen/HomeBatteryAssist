"""Standby use makes room for a charge, the activity log with several
batteries, and a failing battery check logged once."""

import logging
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.homebatteryassist.engine.devices.batteries import BatteryCommand
from custom_components.homebatteryassist.engine.evaluation.command_check import (
    CommandMonitor,
)
from custom_components.homebatteryassist.engine.explain.activity_log import ActivityLog
from custom_components.homebatteryassist.engine.forecast.consumption_forecast import (
    ForecastSlot,
)
from custom_components.homebatteryassist.engine.measure.battery_monitor import (
    BatteryConfig,
)
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE,
    PlanRules,
    plan_batteries,
)
from custom_components.homebatteryassist.engine.sources.prices.price_points import (
    PricePoint,
)

T0 = datetime(2026, 12, 23, 14, 0, tzinfo=dt_util.UTC)
H = timedelta(hours=1)
MINUTE = timedelta(minutes=1)
CHEAP = (14, 15, 16)  # hours after T0


def _plan(standby_w: float, soc: float = 12.0, pv: dict | None = None, **rules):
    """Two days: a cheap night far ahead, expensive the evening after."""
    config = SimpleNamespace(
        capacity_kwh=5.12,
        min_soc=12.0,
        max_soc=100.0,
        max_charge_w=2500.0,
        max_discharge_w=2500.0,
        efficiency=0.81,
    )
    prices = [0.15 if i in CHEAP else 0.45 if 28 <= i < 40 else 0.30 for i in range(48)]
    return plan_batteries(
        [SimpleNamespace(soc=soc, config=config, standby_w=standby_w)],
        [
            ForecastSlot(T0 + i * H, T0 + (i + 1) * H, 500.0, 500.0, "hour")
            for i in range(48)
        ],
        pv or {},
        [PricePoint(T0 + i * H, T0 + (i + 1) * H, p) for i, p in enumerate(prices)],
        mode=MODE_ARBITRAGE,
        export_factor=0.2,  # the sun is worth storing
        rules=PlanRules(**rules),
    )


@pytest.mark.parametrize("standby_w", [0.0, 3.0, 9.2, 20.0])
def test_a_charge_far_ahead_goes_to_full(standby_w: float) -> None:
    """What standby took by then does not take up room: the cheap night
    charges to the maximum, not to a few percent under it."""
    plan = _plan(standby_w)
    top = max(plan.slots[i].soc for i in CHEAP)
    # At most the standby use of the cheap hours themselves is missing.
    assert 100.0 - standby_w * len(CHEAP) / 51.2 - 0.05 <= top <= 100.0
    assert all(s.soc <= 100.0 for s in plan.slots)


def test_room_for_the_sun_stays() -> None:
    """An expected solar surplus after the charge still gets its room."""
    noon = T0 + 21 * H
    plan = _plan(9.2, pv={noon: 1500.0}, min_discharge_price=0.40)
    night = max(plan.slots[i].soc for i in CHEAP)
    assert night < 90.0
    assert plan.slots[21].power_w > 0  # stored, not exported
    assert plan.slots[21].grid_w == pytest.approx(0.0, abs=60.0)
    assert plan.slots[21].soc > 98.0


def test_hysteresis_after_full_with_standby_use() -> None:
    """Once full, no topping up of the standby use within the band."""
    plan = _plan(9.2, soc=100.0, charge_hysteresis=10.0, min_discharge_price=0.40)
    assert all(s.power_w <= 0 for s in plan.slots[: CHEAP[-1] + 1])


def _period(battery: str, start: datetime, end: datetime) -> dict:
    return {
        "id": battery,
        "start": start.isoformat(),
        "end": end.isoformat(),
        "cost": 0.0,
        "priced_kwh": 0.0,
    }


async def test_log_keeps_a_long_period_of_another_battery(
    hass: HomeAssistant,
) -> None:
    """A battery with one long period started before a short, old one of
    another battery: it is still going on, so it is told (#24)."""
    log = ActivityLog(hass, "e1", list)
    now = T0
    log.periods = [
        _period("long", now - 72 * H, now - MINUTE),
        _period("short", now - 70 * H, now - 69 * H),
        _period("short", now - 2 * H, now - H),
    ]
    assert [p["id"] for p in log.recent(1, now)] == ["short", "long"]


CONFIG = BatteryConfig(
    id="b1",
    name="Venus",
    soc_sensor="sensor.venus_battery_soc",
    power_sensor="sensor.venus_ac_power",
    power_sign="discharging_positive",
    capacity_kwh=5.12,
    max_charge_w=2500,
    max_discharge_w=2500,
    min_soc=12,
    max_soc=100,
    efficiency=0.85,
    full_charge_interval_days=0,
    phase=None,
)


@pytest.mark.parametrize("step", ["command", "state", "check"])
def test_a_failing_battery_is_logged_once(
    hass: HomeAssistant, caplog: pytest.LogCaptureFixture, step: str
) -> None:
    """The check runs every 15 s: a lasting error is logged in full once, and
    again when it comes back after it worked; per battery."""
    broken = {"b1", "b2"}

    def fail(where: str, config: BatteryConfig) -> None:
        if where == step and config.id in broken:
            raise TypeError("no answer")

    def read(_hass: HomeAssistant, config: BatteryConfig) -> BatteryCommand | None:
        fail("command", config)
        return None if step == "state" else BatteryCommand(0)

    def readable(_hass: HomeAssistant, config: BatteryConfig) -> bool:
        fail("state", config)
        return True

    observer = SimpleNamespace(observe=lambda _now, config, *_: fail("check", config))
    monitor = CommandMonitor(
        hass,
        SimpleNamespace(
            configs=[CONFIG, replace(CONFIG, id="b2", name="Other")],
            states={b: SimpleNamespace(soc=50.0, power_w=0.0) for b in ("b1", "b2")},
        ),
        SimpleNamespace(async_log=lambda *_a, **_k: None),
        read=read,
        readable=readable,
        observer=observer,
    )

    def errors() -> list[str]:
        return [r.getMessage() for r in caplog.records if r.levelno >= logging.ERROR]

    for i in range(20):
        monitor.async_check(T0 + i * timedelta(seconds=15))
    assert len(errors()) == 2  # one per battery
    assert "Venus" in errors()[0] and "Other" in errors()[1]
    broken.clear()
    monitor.async_check(T0 + 10 * MINUTE)
    broken.add("b1")
    monitor.async_check(T0 + 11 * MINUTE)
    monitor.async_check(T0 + 12 * MINUTE)
    assert len(errors()) == 3
