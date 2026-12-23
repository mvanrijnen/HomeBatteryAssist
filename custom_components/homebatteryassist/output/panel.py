"""Status dashboard: a sidebar panel plus the websocket command it reads.

The panel (``frontend/panel.js``) asks ``homebatteryassist/status`` which
entities and batteries exist, then shows their live states from ``hass.states``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, NAME, NOMINAL_VOLTAGE, SUBENTRY_EXCLUDED_LOAD
from ..engine.devices.batteries import telemetry as battery_telemetry
from ..engine.devices.meters.discovery import SOURCE_NAMES, find_direct_meters
from ..engine.devices.meters.via_ha_integration import find_meter_candidates
from ..engine.evaluation.forecast_accuracy import (
    BUCKET_KEYS,
    HEATING_KIND,
    KINDS,
    PV_CORRECTOR_KIND,
)
from ..engine.evaluation.plan_check import slot_saving
from ..engine.evaluation.pv_corrections import BUILTIN as PV_CORRECTORS
from ..engine.forecast.forecasters import BUILTIN as FORECASTERS
from ..engine.history.chart_series import (
    day_profile,
    days_covered,
    hourly_series,
    week_profiles,
)
from ..engine.measure.battery_monitor import twinned_ids
from ..engine.measure.house_measurement import MeasurementInput
from ..engine.planning.battery_plan import (
    ARBITRAGE_MODES,
    MODE_ARBITRAGE,
    MODE_NOM,
    compare_modes,
    reach_times,
)
from ..engine.planning.phase_limit import phase_limit_w
from ..models import HomeBatteryAssistConfigEntry
from .adjustments_ws import (
    adjustment_rows,
    websocket_adjustment_delete,
    websocket_adjustment_save,
)
from .batteries import BATTERY_SENSORS, TOTAL_SENSORS, TWIN_SENSOR
from .day_review import forecast_points, websocket_day_review, websocket_export
from .ev_ws import websocket_ev_advice

_LOGGER = logging.getLogger(__name__)

PANEL_URL_PATH = DOMAIN
PANEL_COMPONENT = "homebatteryassist-panel"
STATIC_URL = f"/{DOMAIN}_static"
FRONTEND_DIR = Path(__file__).parent.parent / "frontend"
DATA_REGISTERED = f"{DOMAIN}_panel_registered"
RECENT_DECISIONS = 10

MAIN_KEYS = (
    "house_consumption",
    "grid_power",
    "grid_import_power",
    "grid_export_power",
    "pv_power",
    "excluded_power",
    "planning_horizon",
    "last_decision",
    "phase_l1_load",
    "phase_l2_load",
    "phase_l3_load",
    *(d.key for d in TOTAL_SENSORS),
)


async def async_setup_panel(hass: HomeAssistant, version: str) -> None:
    """Register the websocket command and, if the frontend runs, the panel."""
    if hass.data.get(DATA_REGISTERED):
        return
    websocket_api.async_register_command(hass, websocket_status)
    websocket_api.async_register_command(hass, websocket_history)
    websocket_api.async_register_command(hass, websocket_activity)
    websocket_api.async_register_command(hass, websocket_adjustment_save)
    websocket_api.async_register_command(hass, websocket_adjustment_delete)
    websocket_api.async_register_command(hass, websocket_ev_advice)
    websocket_api.async_register_command(hass, websocket_day_review)
    websocket_api.async_register_command(hass, websocket_export)
    if "frontend" in hass.config.components:
        from homeassistant.components import panel_custom
        from homeassistant.components.http import StaticPathConfig

        # The file's time in the URL too: a new panel between two releases
        # (same version) is not taken from the browser's cache.
        stamp = await hass.async_add_executor_job(_panel_stamp)
        await hass.http.async_register_static_paths(
            [StaticPathConfig(STATIC_URL, str(FRONTEND_DIR), cache_headers=False)]
        )
        await panel_custom.async_register_panel(
            hass,
            frontend_url_path=PANEL_URL_PATH,
            webcomponent_name=PANEL_COMPONENT,
            sidebar_title=NAME,
            sidebar_icon="mdi:home-battery-outline",
            module_url=f"{STATIC_URL}/panel.js?v={version}-{stamp}",
            require_admin=False,
        )
        _LOGGER.debug("Status panel registered")
    hass.data[DATA_REGISTERED] = True


def _panel_stamp() -> int:
    """When ``panel.js`` was last changed (0 if it cannot be read)."""
    try:
        return int((FRONTEND_DIR / "panel.js").stat().st_mtime)
    except OSError:
        return 0


def _entity_ids(registry: er.EntityRegistry, prefix: str, keys: Any) -> dict[str, str]:
    ids = {}
    for key in keys:
        if entity_id := registry.async_get_entity_id(
            "sensor", DOMAIN, f"{prefix}_{key}"
        ):
            ids[key] = entity_id
    return ids


def _iso(value: Any) -> str | None:
    return value.isoformat() if value else None


def _battery_details(hass: HomeAssistant, batteries: Any, config: Any) -> dict:
    """Details for a battery card: what its driver reads, the cell spread now,
    and today's energy and the measured efficiency from HomeBatteryAssist's
    own counters (the same for every battery, the virtual ones included)."""
    details: dict[str, float] = battery_telemetry(hass, config).as_dict()
    if "cell_min_v" in details and "cell_max_v" in details:
        details["cell_spread_v"] = round(
            details["cell_max_v"] - details["cell_min_v"], 3
        )
    if (today := batteries.today(config.id)) is not None:
        details["charged_today_kwh"], details["discharged_today_kwh"] = today
    if (efficiency := batteries.efficiency(config.id)) is not None:
        details["efficiency_measured_pct"] = efficiency.pct
    return details


def _expected_reach(data: Any, battery_id: str) -> dict[str, str | None]:
    """When the battery is expected to be empty / full: following the selected
    plan, and (if that is another mode) at zero on the meter — the usual own
    control of a home battery. Only for a single battery: the plans pool all
    batteries."""
    states = [s for s in data.batteries.states.values() if s.available]
    if len(states) != 1 or states[0].config.id != battery_id:
        return {}
    state = states[0]
    config = state.config
    floor = min(max(config.min_soc, data.forecast.rules.reserve_soc), config.max_soc)
    forecast = data.forecast.data
    result: dict[str, str | None] = {}
    modes = {"expected": forecast.plan_mode}
    if forecast.plan_mode != MODE_NOM:
        modes["nom"] = MODE_NOM
    for prefix, mode in modes.items():
        plan = forecast.plans.get(mode)
        if plan is None:
            continue
        empty, full = reach_times(
            plan.slots, state.soc, floor, config.max_soc, dt_util.utcnow()
        )
        result[f"{prefix}_empty"] = empty.isoformat() if empty else None
        result[f"{prefix}_full"] = full.isoformat() if full else None
    return result


def _planner_info(forecast: Any) -> dict[str, Any]:
    plan = forecast.data.selected_plan
    return {
        "key": forecast.plan_mode,
        "name": forecast.planner_name(forecast.plan_mode),
        "builtin": forecast.plan_mode not in forecast.planners,
        "fallback": forecast.plan_fallback,
        "saving": round(plan.saving, 2) if plan and plan.saving is not None else None,
        "until": forecast.data.window.end.isoformat(),
        "own": len(forecast.planners),
        "forecaster": {
            "key": forecast.forecaster_key,
            "name": forecast.forecaster_name(forecast.forecaster_key),
            "builtin": forecast.forecaster_key not in forecast.forecasters,
            "fallback": forecast.forecaster_fallback,
        },
        "pv_corrector": {
            "key": forecast.pv_corrector_key,
            "name": forecast.pv_corrector_name(forecast.pv_corrector_key),
            "builtin": forecast.pv_corrector_key not in forecast.pv_correctors,
            "fallback": forecast.pv_corrector_fallback,
        }
        if forecast.pv_entries
        else None,
        "tariff": {
            "key": forecast.tariff_key,
            "name": forecast.tariff_name(forecast.tariff_key),
            "builtin": forecast.tariff_key not in forecast.tariffs,
            "fallback": forecast.tariff_fallback,
        },
    }


def _meter_info(hass: HomeAssistant, measurements: MeasurementInput) -> dict[str, Any]:
    """Which grid meter is used: brand/type, how it is read, its address."""
    if measurements.direct is not None:
        name = next(
            (
                c.name
                for c in find_direct_meters(hass)
                if c.source == measurements.source
                and c.address == measurements.direct.address
            ),
            SOURCE_NAMES.get(measurements.source, measurements.source),
        )
        return {
            "name": name,
            "direct": True,
            "address": measurements.direct.address,
        }
    sensors = {main for main, _ in measurements.grid_phases}
    meter = next(
        (c for c in find_meter_candidates(hass) if set(c.sensors.values()) == sensors),
        None,
    )
    return {
        "name": f"{meter.profile.label}" if meter else None,
        "direct": False,
        "address": meter.address if meter else None,
    }


def _protection(data: Any) -> dict[str, Any] | None:
    sim = data.simulator
    if sim is None:
        return None
    return {
        "relief": {f"L{i + 1}": round(w) for i, w in sim.relief_now.items()},
        "limited": [f"L{i + 1}" for i in sim.limited_phases],
        "peak_w": round(sim.peak_now),
        "peak_limit_w": data.forecast.peak_w,
    }


def _vs_none(forecast: Any) -> list[list[float]]:
    plan = forecast.data.selected_plan
    if plan is None or not plan.slots or plan.cost is None:
        return []
    # From the state of charge now (a slot's SoC is at its end).
    start_soc = plan.start_soc if plan.start_soc is not None else plan.slots[0].soc
    total = 0.0
    series = []
    for slot in plan.slots:
        total += slot_saving(slot, forecast.export_factor, forecast.cycle_cost) or 0.0
        stored = plan.stored_value(slot.soc) - plan.stored_value(start_soc)
        series.append([int(slot.start.timestamp() * 1000), round(total + stored, 4)])
    return series


def _prices_now(hass: HomeAssistant, data: Any) -> dict[str, Any] | None:
    """The current and the next power price, and what export earns now."""
    forecast = data.forecast.data
    if not forecast.prices:
        return None
    now = dt_util.utcnow()
    current = next((p for p in forecast.prices if p.start <= now < p.end), None)
    if current is None:
        return None
    upcoming = next(
        (
            p
            for p in forecast.prices
            if p.start >= current.end and round(p.price, 4) != round(current.price, 4)
        ),
        None,
    )
    plan = forecast.selected_plan
    slots = plan.slots if plan else []

    def export_at(when: datetime) -> float | None:
        # The export price period holding ``when`` (a quarter stays a
        # quarter), else the plan slot.
        for p in getattr(forecast, "export_prices", None) or ():
            if p.start <= when < p.end:
                return p.price
        slot = next((s for s in slots if s.start <= when < s.end), None)
        return slot.export_price if slot else None

    def market_at(when: datetime) -> float | None:
        point = next(
            (p for p in data.forecast.market_prices if p.start <= when < p.end), None
        )
        return point.price if point else None

    return {
        "unit": forecast.price_unit,
        "currency": hass.config.currency,
        "now": current.price,
        "now_estimated": current.estimated,
        "until": current.end.isoformat(),
        "next": upcoming.price if upcoming else None,
        "next_start": upcoming.start.isoformat() if upcoming else None,
        "next_estimated": upcoming.estimated if upcoming else False,
        "start": current.start.isoformat(),
        "market_now": market_at(now),
        "export_now": export_at(now),
        "market_next": market_at(upcoming.start) if upcoming else None,
        "export_next": export_at(upcoming.start) if upcoming else None,
    }


def _interceptor_info(entry: HomeBatteryAssistConfigEntry) -> dict[str, Any] | None:
    """The active interceptor and what it changes now (None = none)."""
    data = entry.runtime_data
    interceptor = data.forecast.interceptor
    if interceptor is None or interceptor.key == "none":
        return None
    names = {c.id: c.name for c in data.batteries.configs}
    return {
        "key": interceptor.key,
        "name": interceptor.name or interceptor.key,
        "builtin": False,
        "fallback": False,
        "changes": [
            {
                "battery": names.get(i, i),
                "action": action,
                "power_w": round(power),
                "reason": reason,
            }
            for i, action, power, reason in data.simulator.intercepted
        ],
    }


def _today_expected(
    data: Any, today: dict[str, Any] | None = None
) -> dict[str, float | None]:
    """The whole day as expected (Wh): measured so far plus the forecast
    until local midnight (house consumption, PV, heating/cooling zones) and
    the battery plan (charge / discharge, grid import / export). Excluded
    devices are not forecast."""
    now = dt_util.utcnow()
    end = dt_util.as_utc(
        dt_util.start_of_local_day(dt_util.as_local(now)) + timedelta(days=1)
    )
    if today is None:
        today = data.history.today_energy(now)
    forecast = data.forecast
    fdata = forecast.data

    def rest(start: datetime, stop: datetime, watts: float) -> float:
        """Wh of ``watts`` in the part of [start, stop) between now and end."""
        overlap = (min(stop, end) - max(start, now)).total_seconds()
        return watts * overlap / 3600 if overlap > 0 else 0.0

    house = sum(rest(s.start, s.end, s.power_w) for s in fdata.consumption)
    pv = None
    if forecast.pv_entries:
        pv = today["pv"] + sum(
            rest(start, start + timedelta(hours=1), wh)
            for start, wh in fdata.pv_wh.items()
        )
    zones = None
    model = forecast.temperature_model
    slots = forecast.temperature_slots
    if model is not None and model.active and slots:
        step = (slots[1][0] - slots[0][0]) if len(slots) > 1 else timedelta(minutes=15)
        zones = sum(today["zones"].values()) + sum(
            rest(start, start + step, model.demand(start, temp) or 0.0)
            for start, temp in slots
        )
    plan = fdata.selected_plan
    battery = {"charged": 0.0, "discharged": 0.0, "imported": 0.0, "exported": 0.0}
    for slot in plan.slots if plan else []:
        battery["charged"] += rest(slot.start, slot.end, max(slot.power_w, 0.0))
        battery["discharged"] += rest(slot.start, slot.end, max(-slot.power_w, 0.0))
        battery["imported"] += rest(slot.start, slot.end, max(slot.grid_w, 0.0))
        battery["exported"] += rest(slot.start, slot.end, max(-slot.grid_w, 0.0))
    planned = plan is not None and bool(plan.slots)
    measured = {key: today.get(key) for key in battery}
    batteries = getattr(data, "batteries", None)
    if planned and batteries is not None:
        # The plan is of the planned batteries (virtual ones, a twin in
        # place of its real battery); the measurement so far of the real
        # ones and the real grid. When they differ: the counters of the
        # planned batteries so far, and no grid (the grid as the planned
        # batteries make it is not measured).
        plan_ids = {s.config.id for s in batteries.plan_states()}
        real_ids = {c.id for c in batteries.configs if not c.virtual}
        if plan_ids != real_ids:
            charged = discharged = 0.0
            for battery_id in plan_ids:
                energy = batteries.today(battery_id)
                if energy is not None:
                    charged += energy[0] * 1000
                    discharged += energy[1] * 1000
            measured = {
                "charged": charged,
                "discharged": discharged,
                "imported": None,
                "exported": None,
            }
    return {
        "house": round(today["house"] + house),
        "pv": None if pv is None else round(pv),
        "zones": None if zones is None else round(zones),
        **{
            key: round(measured[key] + value)
            if planned and measured[key] is not None
            else None
            for key, value in battery.items()
        },
    }


def _temperature_series(forecast: Any) -> dict[str, Any] | None:
    """The expected outdoor temperature, the learned room temperature and
    the heating/cooling power to expect per slot (None without weather)."""
    if forecast.weather is None:
        return None
    model = forecast.temperature_model
    learned = model is not None and model.active
    rows = []
    for start, temp in forecast.temperature_slots:
        demand = model.demand(start, temp) if learned else None
        room = model.room_at(start) if model is not None else None
        rows.append(
            [
                int(start.timestamp() * 1000),
                None if temp is None else round(temp, 1),
                None if room is None else round(room, 1),
                None if demand is None else round(demand),
            ]
        )
    return {
        "slots": rows,
        "learned": learned,
        "days": model.days if model is not None else 0,
    }


def status(hass: HomeAssistant, entry: HomeBatteryAssistConfigEntry) -> dict[str, Any]:
    """Everything the panel needs besides live entity states."""
    data = entry.runtime_data
    registry = er.async_get(hass)
    forecast_data = data.forecast.data
    window = forecast_data.window
    today = data.history.today_energy(dt_util.utcnow())  # once
    return {
        # Adjustments of the consumption forecast (dialog *Expected extra
        # consumption*).
        "adjustments": adjustment_rows(entry),
        "phases": data.measurements.phases,
        "meter": _meter_info(hass, data.measurements),
        "max_current": data.measurements.max_current,
        "phase_limit_a": round(
            phase_limit_w(data.measurements.max_current, data.forecast.phase_margin)
            / NOMINAL_VOLTAGE,
            1,
        ),
        "phase_margin": data.forecast.phase_margin,
        "has_pv": bool(data.measurements.pv_sensors),
        "has_pv_forecast": bool(data.forecast.pv_entries),
        "pv_forecast_now_w": (
            data.forecast.data.pv_at(dt_util.utcnow())
            if data.forecast.pv_entries
            else None
        ),
        "has_excluded": bool(data.measurements.excluded_sensors),
        # For the energy flow diagram: excluded devices and heating/cooling
        # zones by name (their power sensors are read live by the panel).
        "excluded_names": [
            sub.title
            for sub in entry.subentries.values()
            if sub.subentry_type == SUBENTRY_EXCLUDED_LOAD
        ],
        # Per excluded device its power sensor(s) as the measurement uses
        # them: per phase when there are phase sensors (3 phases), else the
        # total.
        "excluded": [
            {"name": sub.title, "sensors": _device_sensors(sub.data, data)}
            for sub in entry.subentries.values()
            if sub.subentry_type == SUBENTRY_EXCLUDED_LOAD
        ],
        "zones": [
            {"name": zone.name, "sensor": zone.power_sensor, "id": zone.zone_id}
            for zone in data.forecast.zones
        ],
        # Energy since local midnight (Wh), incl. the interval running now.
        "today": today,
        "today_expected": _today_expected(data, today),
        "entities": _entity_ids(registry, entry.entry_id, MAIN_KEYS),
        "batteries": [
            {
                "id": config.id,
                "name": config.name,
                "virtual": config.virtual,
                # A twin: the real battery it replaces in the plan; a real
                # battery with a twin: not planned (its own control).
                "twin_of": config.twin_of,
                "twinned": config.id in twinned_ids(data.batteries.configs),
                "capacity_kwh": config.capacity_kwh,
                "min_soc": config.min_soc,
                "max_soc": config.max_soc,
                "max_charge_w": config.max_charge_w,
                "max_discharge_w": config.max_discharge_w,
                "phase": config.phase,
                # When it was last full (100 %; for the battery's health)
                # and how often a periodic full charge is wanted (0 = off).
                "last_full": data.batteries.stats.get(config.id, {}).get(
                    "last_full_charge"
                ),
                "full_interval_days": config.full_charge_interval_days,
                # Extra details: the battery's driver (temperature, cells,
                # ...) and HomeBatteryAssist's own counters.
                "details": _battery_details(hass, data.batteries, config),
                # The command it has now and whether it follows it.
                "command": (data.commands.state(config.id) if data.commands else None),
                "entities": _entity_ids(
                    registry,
                    config.id,
                    (*(d.key for d in BATTERY_SENSORS), TWIN_SENSOR.key),
                ),
                **_expected_reach(data, config.id),
            }
            for config in data.batteries.configs
        ],
        "window": {
            "start": window.start.isoformat(),
            "end": window.end.isoformat(),
            "hours": round(window.hours, 1),
            "limited_by": window.limited_by.value,
        },
        "prices": _prices_now(hass, data),
        # The plan at a glance (label + text per line).
        "summary": _summary(data),
        # What the phase protection, phase limits and peak shaving do now.
        "protection": _protection(data),
        # How far each forecast reaches (ISO end or None), for the indicators.
        "reach": {
            "max_end": (
                window.start + timedelta(days=data.forecast.max_days)
            ).isoformat(),
            "consumption_end": (
                forecast_data.consumption[-1].end.isoformat()
                if forecast_data.consumption
                else None
            ),
            "price_end": _iso(forecast_data.price_end),
            "pv_end": _iso(forecast_data.pv_end),
            "has_price": data.forecast.price_configured,
            "has_pv_forecast": bool(data.forecast.pv_entries),
            "weather_end": _iso(data.forecast.weather_end),
            "has_weather": data.forecast.weather is not None,
        },
        # The active planner module (built-in mode or own planner).
        "planner": {
            **_planner_info(data.forecast),
            "interceptor": _interceptor_info(entry),
        },
        # Control by HomeBatteryAssist (None: off).
        "control": _control_info(data),
        "decisions": [
            {"time": d["time"], "category": d["category"], "message": d["message"]}
            for d in reversed(data.decisions.entries[-RECENT_DECISIONS:])
        ],
    }


def _control_info(data: Any) -> dict[str, Any] | None:
    """Whether HomeBatteryAssist controls batteries now, and how."""
    control = getattr(data, "control", None)
    if control is None or not control.controllers:
        return None
    names = {c.id: c.name for c in data.batteries.configs}
    info = control.as_dict()
    return {
        "mode": info["mode"],
        "batteries": [
            {"name": names.get(i, i), "held": b["held"], "sent": b["sent"]}
            for i, b in info["batteries"].items()
        ],
    }


def _summary(data: Any) -> list[dict[str, str]]:
    """The lines of the plan summary; none without batteries or a plan."""
    if not data.batteries.configs or data.forecast.data is None:
        return []
    configs = [s.config for s in data.batteries.plan_states() if s.soc is not None]
    try:
        flow = data.measurements.meter_flow
        return data.forecast.plan_summary(
            configs, grid_w=flow.grid_w if flow is not None else None
        )["lines"]
    except Exception:  # the panel must not fail on an explanation
        _LOGGER.exception("Plan summary failed")
        return []


def _device_sensors(sub: Any, data: Any) -> list[str]:
    phases = [v for k, v in sorted(sub.items()) if v and k.startswith("phase_sensor_")]
    if data.measurements.phases > 1 and phases:
        return phases[: data.measurements.phases]
    return [sub["sensor"]] if sub.get("sensor") else []


def _loaded_entry(hass: HomeAssistant) -> HomeBatteryAssistConfigEntry | None:
    return next(
        (
            e
            for e in hass.config_entries.async_entries(DOMAIN)
            if e.state is ConfigEntryState.LOADED
        ),
        None,
    )


@websocket_api.websocket_command({vol.Required("type"): f"{DOMAIN}/status"})
@callback
def websocket_status(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Return the status of the (single) loaded HomeBatteryAssist entry."""
    if (entry := _loaded_entry(hass)) is None:
        connection.send_error(msg["id"], "not_loaded", f"{NAME} is not loaded")
        return
    result = status(hass, entry)
    if not connection.user.is_admin and isinstance(result.get("meter"), dict):
        # The meter's address on the network is for admins only.
        result["meter"] = {**result["meter"], "address": None}
    connection.send_result(msg["id"], result)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/activity",
        vol.Optional("days", default=7): vol.All(int, vol.Range(min=1, max=30)),
    }
)
@callback
def websocket_activity(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """The activity log: what each real battery did, newest first."""
    if (entry := _loaded_entry(hass)) is None:
        connection.send_error(msg["id"], "not_loaded", f"{NAME} is not loaded")
        return
    activity = entry.runtime_data.activity
    connection.send_result(
        msg["id"],
        {
            "periods": activity.recent(msg["days"]) if activity else [],
            "price_unit": (
                data.price_unit
                if (data := entry.runtime_data.forecast.data) is not None
                else None
            ),
        },
    )


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/history",
        vol.Optional("days", default=7): vol.All(int, vol.Range(min=1, max=28)),
    }
)
@callback
def websocket_history(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Consumption history for the dashboard: hourly series and day profile."""
    if (entry := _loaded_entry(hass)) is None:
        connection.send_error(msg["id"], "not_loaded", f"{NAME} is not loaded")
        return
    records = entry.runtime_data.history.records
    forecast = entry.runtime_data.forecast
    batteries = entry.runtime_data.batteries
    # The batteries HomeBatteryAssist plans for (a twin, not its real one).
    planned_ids = {st.config.id for st in batteries.plan_states()}
    now = dt_util.utcnow()
    since = now - timedelta(days=msg["days"])
    series = list(hourly_series(records, since))  # once, used twice
    connection.send_result(
        msg["id"],
        {
            "interval_minutes": entry.runtime_data.history.minutes,
            # Energy (and flows) of every earlier day, for the flow diagram.
            "energy_days": entry.runtime_data.history.energy_days(now),
            "days_covered": days_covered(records),
            "imported": sum(1 for r in records if r.get("source") == "import"),
            # [time ms, house consumption W, excluded devices W]
            "hourly": [
                [int(t.timestamp() * 1000), house, excluded]
                for t, house, excluded, _, _ in series
            ],
            # Measured per hour over the requested days:
            # [time ms, house, excluded, PV, battery] (W)
            "past": [
                [int(t.timestamp() * 1000), house, excluded, pv, battery]
                for t, house, excluded, pv, battery in series
            ],
            # PV forecast (corrected) within the planning window, average W per hour
            "pv_forecast": [
                [int(t.timestamp() * 1000), wh]
                for t, wh in sorted(forecast.data.pv_wh.items())
            ],
            "plan_mode": forecast.data.plan_mode,
            # Names of own planner modules (built-in modes are translated).
            "planner_names": {
                key: planner.name or key for key, planner in forecast.planners.items()
            },
            "plans": {
                mode: {
                    "strategy": plan.strategy,
                    "saving": round(plan.saving, 2)
                    if plan.saving is not None
                    else None,
                }
                for mode, plan in forecast.data.plans.items()
            },
            # Battery plan of the selected mode: [time ms, power W, SoC %, grid W]
            "battery_forecast": [
                [int(s.start.timestamp() * 1000), s.power_w, s.soc, s.grid_w]
                for s in forecast.data.battery
            ],
            # Capacity behind the plan's state of charge (real + virtual).
            "battery_capacity_kwh": round(
                sum(
                    s.config.capacity_kwh
                    for s in entry.runtime_data.batteries.plan_states()
                    if s.soc is not None
                ),
                2,
            ),
            # Cumulative advantage of the selected plan over no battery, incl.
            # the value of the energy stored at that moment: [time ms, amount]
            "selected_vs_none": _vs_none(forecast),
            # Cumulative advantage of arbitrage over NOM: [time ms, amount]
            "arbitrage_vs_nom": [
                [int(t.timestamp() * 1000), value]
                for t, value in compare_modes(
                    forecast.data.plans,
                    (
                        forecast.data.plan_mode
                        if forecast.data.plan_mode in ARBITRAGE_MODES
                        else MODE_ARBITRAGE
                    ),
                    MODE_NOM,
                    forecast.export_factor,
                    forecast.cycle_cost,
                )
            ],
            # Realised value of all batteries so far, and the expected value
            # of the selected plan until the end of the planning window.
            "value": {
                # After wear (cycle cost per kWh through the batteries), like
                # the expected saving.
                "realized": round(
                    sum(
                        s.get("value", 0.0)
                        - s.get("value_kwh", 0.0) * forecast.cycle_cost
                        for battery_id, s in batteries.stats.items()
                        if battery_id in planned_ids
                    ),
                    2,
                ),
                "since": min(
                    (
                        s["value_since"]
                        for battery_id, s in batteries.stats.items()
                        if "value_since" in s and battery_id in planned_ids
                    ),
                    default=None,
                ),
                "expected": (
                    round(plan.saving, 2)
                    if (plan := forecast.data.selected_plan) and plan.saving is not None
                    else None
                ),
                # The selected mode compared with the other mode(s): expected
                # saving difference until the end of the window (+ = better).
                "expected_vs": {
                    mode: round(plan.saving - other.saving, 2)
                    for mode, other in forecast.data.plans.items()
                    if (plan := forecast.data.selected_plan)
                    and mode != forecast.data.plan_mode
                    and plan.saving is not None
                    and other.saving is not None
                },
                # Expected saving of every mode compared with no battery.
                "by_mode": {
                    mode: round(other.saving, 2)
                    for mode, other in forecast.data.plans.items()
                    if other.saving is not None
                },
                "mode": forecast.data.plan_mode,
                "max_cycles": forecast.max_cycles,
                "time_slots": len(forecast.time_slots),
                "manual_w": forecast.manual_power,
                "until": forecast.data.window.end.isoformat(),
                "currency": hass.config.currency,
            },
            # State of charge in kWh: measured per battery (every quarter), and
            # the plan's total ahead.
            "soc": {
                "batteries": [
                    {
                        "name": c.name,
                        "virtual": c.virtual,
                        "capacity_kwh": c.capacity_kwh,
                        # In the plan (a real battery with a twin is not).
                        "planned": c.id in planned_ids,
                        "points": [
                            [
                                int(dt_util.parse_datetime(t).timestamp() * 1000),
                                round(soc / 100 * c.capacity_kwh, 3),
                            ]
                            for t, soc in batteries.soc_log.get(c.id, [])
                            if t >= since.isoformat()
                        ],
                    }
                    for c in batteries.configs
                ],
            },
            "has_pv": bool(entry.runtime_data.measurements.pv_sensors),
            "has_battery": bool(entry.runtime_data.batteries.configs),
            "has_excluded": bool(entry.runtime_data.measurements.excluded_sensors),
            # Whole planning window: [time ms, expected W, before adjustments W]
            "forecast": [
                [int(s.start.timestamp() * 1000), s.power_w, s.base_w]
                for s in forecast.data.consumption
            ],
            # With a weather source: [time ms, outdoor °C, room °C, heating /
            # cooling W] per slot (room and W once learned).
            "temperature": _temperature_series(forecast),
            # Last 24 h checked afterwards: [time ms, measured W, predicted W]
            # (predicted = the prediction with the shortest lead time).
            "verification": [
                [
                    int(dt_util.parse_datetime(r["start"]).timestamp() * 1000),
                    r["actual"],
                    next((r["pred"][b] for b in BUCKET_KEYS if b in r["pred"]), None),
                ]
                for r in forecast.accuracy.results["consumption"]
                if r["start"] >= since.isoformat()
            ],
            # Also checked afterwards, to set beside the measured lines:
            # [time ms, PV forecast W] (shortest lead time, corrected)
            "pv_verification": forecast_points(
                forecast.accuracy.results,
                f"{PV_CORRECTOR_KIND}{forecast.pv_corrector_key}"
                if forecast.accuracy.results.get(
                    f"{PV_CORRECTOR_KIND}{forecast.pv_corrector_key}"
                )
                else "pv",
                since,
                "late",
            ),
            # The batteries' plan when each slot started: [time ms, planned W]
            "plan_verification": [
                [int(t.timestamp() * 1000), r.get("plan_w")]
                for r in entry.runtime_data.plan_check.records
                if r["start"] >= since.isoformat()
                and (t := dt_util.parse_datetime(r["start"])) is not None
            ],
            "accuracy": {
                kind: {
                    "mode": forecast.accuracy.mode(kind, now),
                    "lead_times": forecast.accuracy.summary(kind),
                }
                for kind in KINDS
            }
            # The heating/cooling part on its own (only measured, no
            # correction), once it is followed.
            | (
                {
                    HEATING_KIND: {
                        "mode": None,
                        "lead_times": forecast.accuracy.summary(HEATING_KIND),
                    }
                }
                if HEATING_KIND in forecast.accuracy.kinds
                else {}
            ),
            "price_unit": forecast.data.price_unit,
            # Accuracy of every consumption forecaster, side by side.
            "forecasters": {
                key: {
                    "name": forecast.forecaster_name(key),
                    "builtin": key not in forecast.forecasters,
                    "chosen": key == forecast.forecaster_key,
                    "lead_times": summary,
                }
                for key, summary in forecast.accuracy.forecasters().items()
                if key in forecast.forecasters or key in FORECASTERS
            },
            # Accuracy of every PV correction, side by side.
            "pv_correctors": {
                key: {
                    "name": forecast.pv_corrector_name(key),
                    "builtin": key not in forecast.pv_correctors,
                    "chosen": key == forecast.pv_corrector_key,
                    "lead_times": summary,
                }
                for key, summary in forecast.accuracy.pv_correctors().items()
                if key in forecast.pv_correctors or key in PV_CORRECTORS
            },
            "price_series": [
                [
                    int(start.timestamp() * 1000),
                    int(end.timestamp() * 1000),
                    price,
                    export,
                    estimated,
                ]
                for start, end, price, export, estimated in forecast.price_series(now)
                if start >= now - timedelta(days=8)
            ],
            # The plan afterwards, per day: planned saving vs realised value.
            "plan_check": entry.runtime_data.plan_check.days(7),
            # How well the plan was followed, last 7 days, real and virtual.
            "plan_followed": entry.runtime_data.plan_check.followed(now, 7),
            "profile": day_profile(records),
            "profile_weeks": week_profiles(records),
        },
    )
