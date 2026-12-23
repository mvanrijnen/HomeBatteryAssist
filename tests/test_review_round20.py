"""Review round 20: no device address in the diagnostics or attributes, no
import that counts a battery's charging as consumption, and the plan summary
does not claim sun that is not there."""

from __future__ import annotations

import json
from datetime import timedelta
from types import SimpleNamespace

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError

from custom_components.homebatteryassist import const
from custom_components.homebatteryassist.diagnostics import (
    TO_REDACT,
    async_get_config_entry_diagnostics,
)
from custom_components.homebatteryassist.engine.devices.batteries.direct import link
from custom_components.homebatteryassist.engine.explain.plan_summary import (
    plan_summary,
)
from custom_components.homebatteryassist.engine.history.history_import import (
    combine,
    formula_terms,
)
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE,
    plan_batteries,
)
from custom_components.homebatteryassist.output.panel import _summary

from .test_battery_plan import T0, H, _battery, _prices, _slots
from .test_direct_link import FakeVenus, _link
from .test_direct_link import venus as venus_fixture
from .test_review_round17 import DIRECT, _entry

venus = venus_fixture  # the fixture, by its name for the tests below

ADDRESS = DIRECT["direct_address"]


def test_every_address_setting_is_redacted() -> None:
    """A new CONF_*_ADDRESS must be left out of the diagnostics too."""
    addresses = {
        value
        for name, value in vars(const).items()
        if name.startswith("CONF_") and name.endswith("_ADDRESS")
    }
    assert const.CONF_DIRECT_ADDRESS in addresses
    assert addresses <= TO_REDACT


async def test_no_battery_address_in_the_diagnostics(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """Not in the settings, the connection or a text; nor in an attribute."""
    entry = await _entry(hass, "l1")
    attributes = [dict(s.attributes) for s in hass.states.async_all()]
    assert any("commanded_power" in a for a in attributes)  # its connection
    assert ADDRESS not in json.dumps(attributes, default=str)
    entry.runtime_data.decisions.async_log(
        "measurement", "consumption_unavailable", sensors=f"Venus {ADDRESS}"
    )
    diag = await async_get_config_entry_diagnostics(hass, entry)
    (battery,) = diag["config"]["subentries"]
    assert battery["data"]["direct_address"] == "**REDACTED**"
    assert ADDRESS not in json.dumps(diag, default=str)
    assert diag["batteries"][0]["direct_connection"]["state"] == "connected"


async def test_no_address_in_a_connection_error(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    link_ = _link(hass)
    link_.error = f"Connect call failed ('{link_.driver.address}', 502)"
    assert link_.driver.address
    details = link_.as_dict()
    assert details["error"] == "Connect call failed ('***', 502)"
    assert "address" not in details
    assert link_.state != link.STATE_CONNECTED


def _import_entry(*batteries: SimpleNamespace) -> SimpleNamespace:
    return SimpleNamespace(
        runtime_data=SimpleNamespace(
            measurements=SimpleNamespace(
                direct=None,
                pv_meters=[],
                grid_phases=[("grid", None)],
                pv_sensors=[],
                excluded_sensors=[],
            ),
            batteries=SimpleNamespace(configs=list(batteries)),
        )
    )


def _config(name: str, sensor: str = "", virtual: bool = False) -> SimpleNamespace:
    return SimpleNamespace(
        name=name, power_sensor=sensor, virtual=virtual, power_sign="charging_positive"
    )


def test_import_refused_for_a_battery_read_directly() -> None:
    """No history of its power: refused, naming the battery."""
    with pytest.raises(ServiceValidationError) as error:
        formula_terms(_import_entry(_config("Venus")))
    assert error.value.translation_key == "import_direct_battery"
    assert error.value.translation_placeholders == {"name": "Venus"}
    # Older sensors are only of the first battery.
    with pytest.raises(ServiceValidationError):
        formula_terms(_import_entry(_config("A", "a"), _config("B")), ["old"])
    # A battery with a sensor and a virtual one are fine.
    entry = _import_entry(_config("A", "a"), _config("V", virtual=True))
    assert [t.entity_id for t in formula_terms(entry)] == ["grid", "a"]


def test_import_with_the_older_sensor_of_a_direct_battery() -> None:
    """Before the battery existed: fine; with its older sensor: counted; since
    it is read directly (no value any more): skipped, not counted as house."""
    terms = formula_terms(_import_entry(_config("Venus")), iter(["old"]))
    starts = [T0 + i * H for i in range(4)]
    grid = dict.fromkeys(starts, 2500.0)
    series = {"grid": grid, "old": {starts[1]: 2000.0, starts[2]: 0.0}}
    assert combine(terms, series, starts) == {
        starts[0]: 2500.0,
        starts[1]: 500.0,
        starts[2]: 2500.0,
    }
    assert combine(terms, {"grid": grid}, starts) == {}


def _sunny_plan():
    """The sun covers the house exactly: idle, and no grid."""
    slots = _slots([400.0, 400.0])
    pv = {T0: 400.0, T0 + H: 400.0}
    return plan_batteries(
        [_battery(soc=50.0)], slots, pv, _prices([0.3, 0.3]), mode=MODE_ARBITRAGE
    )


@pytest.mark.parametrize(
    ("language", "expected", "measured"),
    [
        ("en", "the plan expects the sun to cover", "Now 850 W comes from the grid"),
        ("nl", "volgens het plan dekt de zon", "Er komt nu 850 W uit het net"),
    ],
)
def test_summary_with_less_sun_than_planned(
    language: str, expected: str, measured: str
) -> None:
    plan = _sunny_plan()
    now = T0 + timedelta(minutes=5)

    def text(grid_w: float | None) -> dict:
        return plan_summary(
            plan, plan.slots, now, plan.strategy, 10, language, "EUR", grid_w=grid_w
        )

    for grid_w in (None, -300.0, 40.0):
        assert expected in text(grid_w)["now"] and " W " not in text(grid_w)["now"]
    assert expected in text(849.0)["now"] and measured in text(849.0)["now"]
    # The sensor's state is only made anew every cycle: no power in it.
    assert text(849.0)["state"] == text(None)["state"]


def test_dashboard_passes_the_measured_grid_power() -> None:
    asked = []

    def summary(configs, now=None, grid_w=None):
        asked.append(grid_w)
        return {"lines": []}

    data = SimpleNamespace(
        batteries=SimpleNamespace(configs=[1], plan_states=lambda: []),
        forecast=SimpleNamespace(data=object(), plan_summary=summary),
        measurements=SimpleNamespace(meter_flow=SimpleNamespace(grid_w=850.0)),
    )
    _summary(data)
    data.measurements.meter_flow = None
    _summary(data)
    assert asked == [850.0, None]
