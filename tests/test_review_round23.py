"""Milder weather than usual: the temperature step follows what the heating
uses at that hour (issue #35)."""

from datetime import datetime, timedelta

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.homebatteryassist.engine.forecast.temperature_effect import (
    TemperatureModel,
    fit_temperature,
)

NOW = datetime(2026, 11, 20, 0, 0, tzinfo=dt_util.UTC)
AT = NOW + timedelta(hours=12)


def _model(power: float, **kwargs) -> TemperatureModel:
    hour = dt_util.as_local(AT).hour
    values = {"heat_w_per_deg": 25.0, "cool_w_per_deg": 0.0}
    values |= {"usual_heating": {hour: 10.0}, "usual_cooling": {hour: 0.0}} | kwargs
    return TemperatureModel(days=28, target="zone", usual_power={hour: power}, **values)


def test_milder_goes_down_in_proportion(hass: HomeAssistant) -> None:
    """Usual 10 degrees, now 4: 60 % off the 150 W of that hour, not 150 W."""
    assert _model(150.0).effect(AT, 12.0) == pytest.approx(-90.0)


def test_never_more_than_the_devices_use(hass: HomeAssistant) -> None:
    """No heating needed at all: only what they usually use disappears."""
    assert _model(100.0).effect(AT, 18.0) == pytest.approx(-100.0)
    assert _model(0.0).effect(AT, 18.0) == 0.0


def test_colder_keeps_the_slope(hass: HomeAssistant) -> None:
    """Colder than usual: W per degree, as before."""
    assert _model(150.0).effect(AT, 2.0) == pytest.approx(100.0)


def test_use_apart_from_the_weather_stays(hass: HomeAssistant) -> None:
    """Hot water and standby (base_w) do not go down with milder weather."""
    assert _model(150.0, base_w=50.0).effect(AT, 18.0) == pytest.approx(-100.0)


def test_milder_summer(hass: HomeAssistant) -> None:
    """The same for cooling: usual 6 degrees above 22, now 3."""
    hour = dt_util.as_local(AT).hour
    model = _model(
        80.0,
        heat_w_per_deg=0.0,
        cool_w_per_deg=40.0,
        usual_heating={hour: 0.0},
        usual_cooling={hour: 6.0},
    )
    assert model.effect(AT, 25.0) == pytest.approx(-40.0)


def test_learned_from_a_quiet_night(hass: HomeAssistant) -> None:
    """Heating by day 90 W per degree, at night 10: after cold weeks a mild
    night does not take off the daily average per degree."""
    records = []
    start = NOW - timedelta(days=17)  # after the clock change
    for hour in range(17 * 24):
        when = start + timedelta(hours=hour)
        local = dt_util.as_local(when)
        temp = 5.0 + 3 * (local.toordinal() % 5)  # up to 17: no heating
        night = local.hour < 7
        watts = (10.0 if night else 90.0) * max(16.0 - temp, 0.0)
        records.append(
            {
                "start": when.isoformat(),
                "minutes": 60,
                "avg_w": 300.0 + watts,
                "coverage": 1.0,
                "temp_c": temp,
                "heating_w": watts,
            }
        )
    model = fit_temperature(records, NOW)
    assert model is not None and model.target == "heating_w"
    assert model.heat_w_per_deg > 50
    night = dt_util.as_utc(dt_util.as_local(NOW).replace(hour=3))
    # 10 W per degree at night: at 12 degrees 40 W is left.
    usual = model.usual_power[(dt_util.as_local(night).weekday(), 3)]
    assert usual + model.effect(night, 12.0) == pytest.approx(40.0, abs=1.0)


def test_whole_house_keeps_the_slope(hass: HomeAssistant) -> None:
    """Without a heating meter the heating part is not known: as before."""
    hour = dt_util.as_local(AT).hour
    model = TemperatureModel(50.0, 0.0, 14, "avg_w", {hour: 10.0}, {hour: 0.0})
    assert model.effect(AT, 12.0) == pytest.approx(-300.0)
