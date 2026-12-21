"""Tests for the power flow sensors and the status panel's websocket command."""

from datetime import timedelta

from homeassistant.config_entries import ConfigSubentryData
from homeassistant.const import CONF_NAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.typing import WebSocketGenerator

from custom_components.homebatteryassist.const import (
    CONF_CAPACITY,
    CONF_HISTORY_INTERVAL,
    CONF_MAX_CHARGE_POWER,
    CONF_MAX_CURRENT,
    CONF_MAX_DISCHARGE_POWER,
    CONF_PHASE,
    CONF_PHASES,
    CONF_POWER_SENSOR,
    CONF_SENSOR,
    CONF_SOC_SENSOR,
    DOMAIN,
    SUBENTRY_BATTERY,
    SUBENTRY_PV_SOURCE,
)

GRID = {
    CONF_PHASES: 3,
    CONF_MAX_CURRENT: 25,
    "sensor_l1": "sensor.l1",
    "sensor_l2": "sensor.l2",
    "sensor_l3": "sensor.l3",
}


async def _setup(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=GRID,
        options={CONF_HISTORY_INTERVAL: 15},
        subentries_data=[
            ConfigSubentryData(
                data={CONF_NAME: "Roof", CONF_SENSOR: "sensor.pv", CONF_PHASE: "none"},
                subentry_type=SUBENTRY_PV_SOURCE,
                title="Roof",
                unique_id="sensor.pv",
            ),
            ConfigSubentryData(
                data={
                    CONF_NAME: "Venus",
                    CONF_SOC_SENSOR: "sensor.bat_soc",
                    CONF_POWER_SENSOR: "sensor.bat_power",
                    CONF_CAPACITY: 5.12,
                    CONF_MAX_CHARGE_POWER: 2500,
                    CONF_MAX_DISCHARGE_POWER: 800,
                },
                subentry_type=SUBENTRY_BATTERY,
                title="Venus",
                unique_id="sensor.bat_power",
            ),
        ],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


def _set(hass: HomeAssistant, entity_id: str, value: str, unit: str = "W") -> None:
    hass.states.async_set(entity_id, value, {"unit_of_measurement": unit})


async def test_flow_and_phase_load_sensors(hass: HomeAssistant) -> None:
    """Grid import/export, PV and phase load (% of the fuse) are exposed."""
    entry = await _setup(hass)
    registry = er.async_get(hass)

    def value(key: str) -> str:
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"{entry.entry_id}_{key}"
        )
        return hass.states.get(entity_id)

    _set(hass, "sensor.l1", "-1150")  # 5 A export
    _set(hass, "sensor.l2", "200")
    _set(hass, "sensor.l3", "10", "A")  # 2300 W
    _set(hass, "sensor.pv", "3000")
    _set(hass, "sensor.bat_soc", "50", "%")
    _set(hass, "sensor.bat_power", "500")  # charging
    await hass.async_block_till_done()

    assert float(value("grid_power").state) == 1350.0
    assert float(value("grid_import_power").state) == 1350.0
    assert float(value("grid_export_power").state) == 0.0
    assert float(value("pv_power").state) == 3000.0
    # 1350 + 3000 - 500 charging
    assert float(value("house_consumption").state) == 3850.0

    l1 = value("phase_l1_load")
    assert float(l1.state) == 20.0  # 5 A of 25 A
    assert l1.attributes["current"] == 5.0
    assert l1.attributes["max_current"] == 25
    assert float(value("phase_l3_load").state) == 40.0

    _set(hass, "sensor.l3", "-10", "A")
    await hass.async_block_till_done()
    assert float(value("grid_export_power").state) == 3250.0


async def test_status_websocket(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """The panel gets the entity ids, batteries and planning window."""
    entry = await _setup(hass)
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/status"})
    response = await client.receive_json()
    assert response["success"], response
    result = response["result"]

    assert result["phases"] == 3
    assert result["max_current"] == 25
    assert result["has_pv"] is True
    assert result["has_pv_forecast"] is False
    assert result["pv_forecast_now_w"] is None
    assert result["entities"]["house_consumption"].startswith("sensor.")
    assert set(result["entities"]) >= {
        "grid_power",
        "phase_l3_load",
        "batteries_soc",
        "last_decision",
    }
    (battery,) = result["batteries"]
    assert battery["name"] == "Venus"
    assert battery["capacity_kwh"] == 5.12
    assert "battery_soc" in battery["entities"]
    assert battery["last_full"] is None  # not seen full yet
    assert battery["full_interval_days"] >= 0
    assert result["window"]["limited_by"] == "setting"
    assert result["prices"] is None  # no price forecast configured
    assert result["reach"]["has_price"] is False
    assert result["reach"]["price_end"] is None
    assert result["reach"]["has_weather"] is False
    assert result["reach"]["weather_end"] is None
    assert result["reach"]["max_end"] > result["window"]["start"]
    assert result["decisions"][0]["message"]
    assert result["planner"]["key"] == "nom"
    assert result["planner"]["builtin"] is True
    assert result["planner"]["fallback"] is False

    await hass.config_entries.async_unload(entry.entry_id)
    await client.send_json_auto_id({"type": f"{DOMAIN}/status"})
    response = await client.receive_json()
    assert not response["success"]
    assert response["error"]["code"] == "not_loaded"


async def test_history_websocket(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """Hourly series and the day profile per day of the week for the charts."""
    await hass.config.async_set_time_zone("Europe/Amsterdam")
    entry = await _setup(hass)
    history = entry.runtime_data.history
    now = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    # Two hours ago, unless that is an hour of the day profile checked below
    # (12:00 local, or Saturday 03:00).
    back = timedelta(hours=2)
    while dt_util.as_local(now - back).hour == 12 or (
        dt_util.as_local(now - back).weekday(),
        dt_util.as_local(now - back).hour,
    ) == (5, 3):
        back += timedelta(hours=1)
    history.records = [
        # two 15-min records in one hour -> hourly average 300 W
        {
            "start": (now - back).isoformat(),
            "minutes": 15,
            "avg_w": 200.0,
            "coverage": 1.0,
        },
        {
            "start": (now - back + timedelta(minutes=15)).isoformat(),
            "minutes": 15,
            "avg_w": 400.0,
            "coverage": 1.0,
        },
        # Monday 2026-11-09 12:00 local (11:00 UTC), imported hourly record
        {
            "start": "2026-11-09T11:00:00+00:00",
            "minutes": 60,
            "avg_w": 1000.0,
            "coverage": 1.0,
            "source": "import",
        },
        # Saturday 2026-11-14 12:00 local
        {
            "start": "2026-11-14T11:00:00+00:00",
            "minutes": 60,
            "avg_w": 500.0,
            "coverage": 0.5,
        },
    ]
    client = await hass_ws_client(hass)
    await client.send_json_auto_id({"type": f"{DOMAIN}/history", "days": 1})
    result = (await client.receive_json())["result"]

    assert result["interval_minutes"] == 15
    assert result["imported"] == 1
    assert result["hourly"] == [[int((now - back).timestamp() * 1000), 300.0, 0.0]]
    assert result["has_excluded"] is False
    assert result["past"][0][1:] == [300.0, 0.0, None, None]  # no PV/battery measured
    assert result["pv_forecast"] == []
    assert result["temperature"] is None  # no weather source
    assert result["price_series"] == []  # no price forecast configured
    days = result["profile"]["days"]
    assert len(days) == 7
    assert days[0][12] == 1000.0  # Monday
    assert days[5][12] == 500.0  # Saturday
    assert days[5][3] is None and days[2][12] is None
    assert result["profile"]["all"][12] == round((60000 + 15000) / 90, 1)
    # The same per calendar week (Monday-Sunday), oldest first.
    weeks = {w["start"]: w for w in result["profile_weeks"]}
    week = weeks["2026-11-09"]
    assert week["end"] == "2026-11-15"
    assert week["days"][0][12] == 1000.0
    assert week["days"][5][12] == 500.0
    assert week["measured"] == round(90 / 1440, 1)
    assert [w["start"] for w in result["profile_weeks"]] == sorted(weeks)
    assert result["days_covered"] == round((15 + 15 + 60 + 30) / 1440, 1)


def test_prices_now(hass: HomeAssistant) -> None:
    """Current price, the next different price and the export price now."""
    from datetime import timedelta
    from types import SimpleNamespace

    from homeassistant.util import dt as dt_util

    from custom_components.homebatteryassist.engine.sources.prices.price_points import (
        PricePoint,
    )
    from custom_components.homebatteryassist.output.panel import _prices_now

    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    h = timedelta(hours=1)
    prices = [
        PricePoint(hour, hour + h, 0.30),
        PricePoint(hour + h, hour + 2 * h, 0.30),
        PricePoint(hour + 2 * h, hour + 3 * h, 0.25, True),
    ]
    slot = SimpleNamespace(start=hour, end=hour + h, export_price=0.12)
    forecast = SimpleNamespace(
        prices=prices,
        price_unit="EUR/kWh",
        plans={"arbitrage": SimpleNamespace(slots=[slot])},
        plan_mode="arbitrage",
        selected_plan=SimpleNamespace(slots=[slot]),
    )
    market = [
        PricePoint(hour, hour + h, 0.10),
        PricePoint(hour + 2 * h, hour + 3 * h, 0.05),
    ]
    result = _prices_now(
        hass,
        SimpleNamespace(forecast=SimpleNamespace(data=forecast, market_prices=market)),
    )
    assert result["now"] == 0.30
    assert result["next"] == 0.25 and result["next_estimated"] is True
    assert result["next_start"] == (hour + 2 * h).isoformat()
    assert result["export_now"] == 0.12
    # Market and export price now and from the next price change.
    assert result["market_now"] == 0.10 and result["market_next"] == 0.05
    assert result["export_next"] is None  # the plan has no slot there
    assert result["start"] == hour.isoformat()


async def test_today_energy(hass: HomeAssistant) -> None:
    """Energy since local midnight: closed intervals plus the running one;
    grid and battery split by direction per interval."""
    from custom_components.homebatteryassist.engine.history.consumption_history import (
        ConsumptionHistory,
    )

    await hass.config.async_set_time_zone("Europe/Amsterdam")
    history = ConsumptionHistory(hass, "test", 15)
    midnight = dt_util.as_utc(dt_util.start_of_local_day())
    history.records = [
        {  # yesterday: not counted
            "start": (midnight - timedelta(minutes=15)).isoformat(),
            "minutes": 15,
            "avg_w": 4000.0,
            "coverage": 1.0,
        },
        {  # 1 kW house, 2 kW solar, battery charging 400 W -> export 600 W
            "start": midnight.isoformat(),
            "minutes": 60,
            "avg_w": 1000.0,
            "coverage": 1.0,
            "pv_w": 2000.0,
            "battery_w": 400.0,
            "zones": {"z": {"w": 300.0}},
        },
    ]
    today = history.today_energy(midnight + timedelta(hours=1, minutes=5))
    assert today["house"] == 1000 and today["pv"] == 2000
    assert today["charged"] == 400 and today["discharged"] == 0
    assert today["exported"] == 600 and today["imported"] == 0
    assert today["zones"] == {"z": 300}
    # Who supplied whom: solar to the house, the battery and the grid.
    assert today["flows"] == {"pv-house": 1000, "pv-battery": 400, "pv-grid": 600}
    # Earlier days: yesterday's record as a day of its own.
    days = history.energy_days(midnight + timedelta(hours=1, minutes=5))
    # One measured quarter counts for its whole hour (as a gap would).
    assert [d["house"] for d in days] == [4000]
    assert days[0]["flows"] == {"grid-house": 4000}


async def test_expected_extra_consumption_dialog(
    hass: HomeAssistant, hass_ws_client: WebSocketGenerator
) -> None:
    """Add, change and remove energy per day from the dashboard."""
    entry = await _setup(hass)
    client = await hass_ws_client(hass)
    tomorrow = (dt_util.now() + timedelta(days=1)).date().isoformat()
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/adjustment_save",
            "name": "Washing machine",
            "date": tomorrow,
            "from": "13:00",
            "until": "15:00",
            "energy_kwh": 1.5,
            "part": True,
        }
    )
    response = await client.receive_json()
    assert response["success"], response
    (row,) = response["result"]["adjustments"]
    assert (row["date"], row["from"], row["until"]) == (tomorrow, "13:00", "15:00")
    assert row["part"] is True and row["kind"] == "energy_kwh"

    # Change: the whole day, extra.
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/adjustment_save",
            "adjustment_id": row["id"],
            "date": tomorrow,
            "energy_kwh": 3,
        }
    )
    response = await client.receive_json()
    (changed,) = response["result"]["adjustments"]
    assert changed["id"] == row["id"] and changed["from"] is None
    assert changed["value"] == 3 and changed["part"] is False

    # Part of the day's consumption needs a time window.
    await client.send_json_auto_id(
        {
            "type": f"{DOMAIN}/adjustment_save",
            "date": tomorrow,
            "energy_kwh": 1,
            "part": True,
        }
    )
    response = await client.receive_json()
    assert not response["success"]

    await client.send_json_auto_id({"type": f"{DOMAIN}/status"})
    response = await client.receive_json()
    assert [r["id"] for r in response["result"]["adjustments"]] == [row["id"]]

    await client.send_json_auto_id(
        {"type": f"{DOMAIN}/adjustment_delete", "adjustment_id": row["id"]}
    )
    response = await client.receive_json()
    assert response["result"]["adjustments"] == []
    await hass.config_entries.async_unload(entry.entry_id)
