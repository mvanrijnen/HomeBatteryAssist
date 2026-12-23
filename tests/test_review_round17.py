"""Review round 17: a battery is always handed back (failed releases, the
watchdog, reloads, a connection that ends), and a one-phase battery read
directly has a phase."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from homeassistant.config_entries import SOURCE_USER, ConfigSubentryData
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import InvalidData
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homebatteryassist.const import (
    CONF_HISTORY_INTERVAL,
    CONF_MAX_CURRENT,
    CONF_PHASE,
    CONF_PHASES,
    CONF_POWER_SENSOR,
    CONF_POWER_SIGN,
    CONF_SOC_SENSOR,
    DOMAIN,
    SUBENTRY_BATTERY,
)
from custom_components.homebatteryassist.engine.control import control_loop
from custom_components.homebatteryassist.engine.control.control_loop import ControlLoop
from custom_components.homebatteryassist.engine.devices.batteries.direct import link
from custom_components.homebatteryassist.engine.devices.transports.modbus_tcp import (
    ModbusError,
)
from custom_components.homebatteryassist.engine.measure.battery_monitor import (
    BatteryState,
)
from custom_components.homebatteryassist.engine.measure.phase_check import (
    ISSUE_PHASE,
    check_battery_phases,
)

from .test_batteries import BATTERY_INPUT, _connection
from .test_control_loop import CONTROLLED, T0, _flow, _forecast
from .test_direct_link import CONFIG, FakeLog, FakeVenus, _link
from .test_direct_link import venus as venus_fixture

venus = venus_fixture  # the fixture, by its name for the tests below

S = timedelta(seconds=1)
FORCED = (0x55AA, 2, 300)  # RS485 control on, discharging at 300 W
RELEASED = (0x55BB, 0, 0)
VENUS_V3 = "marstek_venus_e_v3_modbus"
GRID_3P = {
    CONF_PHASES: 3,
    CONF_MAX_CURRENT: 25,
    "sensor_l1": "sensor.grid_l1",
    "sensor_l2": "sensor.grid_l2",
    "sensor_l3": "sensor.grid_l3",
}
DIRECT = {
    **{
        k: v
        for k, v in BATTERY_INPUT.items()
        if k not in (CONF_SOC_SENSOR, CONF_POWER_SENSOR, CONF_POWER_SIGN)
    },
    "direct_address": "192.0.2.158",
}


@pytest.fixture(autouse=True)
def no_stop_delay():
    """No waiting between the release tries at a stop."""
    with patch.object(control_loop, "STOP_RETRY_DELAY", 0):
        yield


def _registers(venus: FakeVenus) -> tuple[int, ...]:
    return tuple(venus.registers[r] for r in (42000, 42010, 42021))


def _told(loop: ControlLoop) -> int:
    return [k for k, _ in loop._decisions.keys].count("control_release_failed")


async def _forced(hass: HomeAssistant, venus: FakeVenus):
    """A battery the control loop makes discharge at 300 W."""
    link_ = _link(hass)
    await link_.async_start()
    batteries = SimpleNamespace(
        configs=[CONTROLLED],
        states={"b1": BatteryState(CONTROLLED, 60.0, 0.0)},
        plan_states=lambda: [],
        price_now=lambda: None,
    )
    measurements = SimpleNamespace(
        flow=_flow(600.0, 0.0),
        max_current=25,
        spike=SimpleNamespace(ignore_w=0.0),
        has_pv=False,
        pv_known=True,
        async_add_listener=lambda listener: lambda: None,
    )
    tests = SimpleNamespace(runs={}, releasing={})
    loop = ControlLoop(
        hass, batteries, measurements, _forecast(), FakeLog(), tests=tests
    )
    loop._quiet_until = loop._last = T0
    loop.step(T0 + 5 * S)
    await hass.async_block_till_done()
    assert _registers(venus) == FORCED
    return link_, loop


async def test_release_over_a_lost_connection_is_no_release(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """The connection is gone: the release fails (it used to count as done);
    it is told once and tried again, also while the battery is held."""
    link_, loop = await _forced(hass, venus)
    state = loop.controllers["b1"].state
    venus.down = True
    await link_.driver.client.close()
    with pytest.raises(ModbusError):
        await link_.async_release()
    assert link_.controlled
    loop._measurements.flow = None  # the meter is gone too: held
    loop.step(T0 + 10 * S)
    await hass.async_block_till_done()
    assert loop.holding == {"b1": "meter"} and state.release_pending
    await loop._async_watch(T0 + 11 * S)
    assert _told(loop) == 1 and _registers(venus) == FORCED
    venus.down = False
    await loop._async_watch(T0 + 15 * S)  # not every second
    assert state.release_pending
    await loop._async_watch(T0 + 22 * S)  # still held, no new command
    assert not state.release_pending and not link_.controlled
    assert _registers(venus) == RELEASED and _told(loop) == 1
    await loop.async_stop_all()
    await link_.async_stop()


async def test_no_alarm_for_a_battery_without_a_command(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """Not reachable, but never commanded: tried again, not told."""
    link_, loop = await _forced(hass, venus)
    await loop.controllers["b1"].async_release()
    await link_.driver.async_close()
    link_._open = False
    venus.down = True
    loop._measurements.flow = None
    loop.step(T0 + 10 * S)
    await hass.async_block_till_done()
    await loop._async_watch(T0 + 11 * S)
    assert loop.controllers["b1"].state.release_pending and _told(loop) == 0
    venus.down = False
    await loop.async_stop_all()
    await link_.async_stop()


async def test_watchdog_without_working_rounds(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """No round gives a command any more: free after two minutes."""
    link_, loop = await _forced(hass, venus)
    await loop._async_watch(T0 + 120 * S)
    assert _registers(venus) == FORCED
    await loop._async_watch(T0 + 126 * S)
    assert _registers(venus) == RELEASED
    await loop.async_stop_all()
    await link_.async_stop()


async def test_the_watch_runs_on_its_own_timer(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """Started and stopped with the control."""
    link_, loop = await _forced(hass, venus)
    loop.async_start()
    assert loop._unsub_watch is not None
    await loop.async_stop_all()
    assert loop._unsub_watch is None and _registers(venus) == RELEASED
    await link_.async_stop()


async def test_watch_leaves_a_test_alone(hass: HomeAssistant, venus: FakeVenus) -> None:
    """A test has the battery: no watchdog in the middle of it, and what the
    loop sent before no longer counts afterwards."""
    link_, loop = await _forced(hass, venus)
    loop._tests.runs["b1"] = object()
    await loop._async_watch(T0 + 300 * S)
    assert _registers(venus) == FORCED
    loop.step(T0 + 301 * S)
    await hass.async_block_till_done()
    assert loop.holding == {"b1": "test"}
    assert not loop.controllers["b1"].state.active
    await loop.async_stop_all()
    assert _registers(venus) == FORCED  # the test's to release
    await link_.async_stop()


async def test_backup_port_in_use(hass: HomeAssistant, venus: FakeVenus) -> None:
    """A battery that must not be handed back counts as not released (told),
    and a new command still reaches it."""
    link_, loop = await _forced(hass, venus)
    state = loop.controllers["b1"].state
    venus.registers[41200] = 0  # backup function on ...
    venus.registers[32302] = 500  # ... with load on its port
    flow, loop._measurements.flow = loop._measurements.flow, None
    loop.step(T0 + 10 * S)
    await hass.async_block_till_done()
    await loop._async_watch(T0 + 11 * S)
    assert state.release_pending and state.release_refused and link_.controlled
    assert _told(loop) == 1
    loop._measurements.flow = flow
    venus.writes.clear()
    loop.step(T0 + 15 * S)
    await hass.async_block_till_done()
    assert venus.writes and not state.release_pending
    venus.registers[41200] = 1
    await loop.async_stop_all()
    assert _registers(venus) == RELEASED
    await link_.async_stop()


async def test_stop_tries_a_failed_release_again(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """One failed release at a stop does not leave the battery forced."""
    link_, loop = await _forced(hass, venus)
    release, tries = link_.driver.async_release, []

    async def fails_once() -> None:
        tries.append(1)
        if len(tries) == 1:
            raise ModbusError("timeout")
        await release()

    link_.driver.async_release = fails_once
    await loop.async_stop_all()
    assert len(tries) == 2 and _registers(venus) == RELEASED
    await link_.async_stop()


async def test_stop_waits_for_a_command_on_its_way(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """A command still being sent at the stop is undone before the stop ends."""
    link_, loop = await _forced(hass, venus)
    gate, send = asyncio.Event(), link_.driver.async_set_power

    async def slow(power_w: float) -> None:
        await gate.wait()
        await send(power_w)

    link_.driver.async_set_power = slow
    loop._measurements.flow = _flow(2000.0, 0.0)
    loop.step(T0 + 15 * S)
    await asyncio.sleep(0)
    stop = hass.async_create_task(loop.async_stop_all())
    await asyncio.sleep(0)
    assert not stop.done()
    gate.set()
    await stop
    assert _registers(venus) == RELEASED and not link_.controlled
    await link_.async_stop()


@pytest.mark.parametrize("in_time", [True, False])
async def test_a_stopped_link_stays_stopped(
    hass: HomeAssistant, venus: FakeVenus, in_time: bool
) -> None:
    """A reading under way at the stop neither retries nor connects again,
    and no command opens the connection any more."""
    link_ = _link(hass)
    await link_.async_start()
    gate, read = asyncio.Event(), link_.driver.async_read

    async def slow():
        await gate.wait()
        return await read()

    link_.driver.async_read = slow
    poll = hass.async_create_task(link_._async_poll(dt_util.utcnow()))
    await asyncio.sleep(0)
    with patch.object(link, "STOP_WAIT", 5 if in_time else 0.01):
        stop = hass.async_create_task(link_.async_stop())
        await asyncio.sleep(0)
        assert not stop.done()  # waits for the reading
        if in_time:
            gate.set()
        await stop
    gate.set()
    await poll
    assert link_.state == link.STATE_STOPPED and link_._unsub_retry is None
    assert not link_.driver.client.connected
    connects = venus.connects
    await link_._async_poll(dt_util.utcnow())
    with pytest.raises(RuntimeError):
        await link_.async_set_power(500)
    await link_.async_release()  # released already
    assert venus.connects == connects and venus.writes == []


async def test_one_connection_at_a_time(hass: HomeAssistant, venus: FakeVenus) -> None:
    """A reading and a command that both find it closed open it once."""
    link_ = _link(hass)
    opened, original = [], link_.driver.async_open

    async def slow_open() -> None:
        opened.append(1)
        await asyncio.sleep(0)
        await original()

    link_.driver.async_open = slow_open
    await asyncio.gather(
        link_._async_poll(dt_util.utcnow()), link_.async_set_power(500)
    )
    assert len(opened) == 1
    await link_.async_stop()
    assert _registers(venus) == RELEASED


async def _entry(hass: HomeAssistant, phase: str | None) -> MockConfigEntry:
    """HomeBatteryAssist on three phases, with a Venus read directly."""
    data = {**DIRECT, CONF_PHASE: phase, "direct_driver": VENUS_V3, "control": True}
    battery = ConfigSubentryData(
        data=data, subentry_type=SUBENTRY_BATTERY, title="Venus", unique_id="direct"
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        data=GRID_3P,
        options={CONF_HISTORY_INTERVAL: 15, "control_enabled": True},
        subentries_data=[battery] if phase else [],
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    return entry


async def test_unload_stops_the_control_before_the_connection(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """The control hands the battery back while its connection still runs;
    nothing connects again afterwards."""
    entry = await _entry(hass, "l1")
    control = entry.runtime_data.control
    assert control is not None and control.controllers
    order = []
    stop_control, stop_link = ControlLoop.async_stop_all, link.DirectLink.async_stop

    async def control_stops(self, _event=None) -> None:
        order.append("control")
        await stop_control(self)

    async def link_stops(self) -> None:
        order.append("link")
        await stop_link(self)

    with (
        patch.object(ControlLoop, "async_stop_all", control_stops),
        patch.object(link.DirectLink, "async_stop", link_stops),
    ):
        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
    assert order[:2] == ["control", "link"]
    assert control.controllers == {}
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PHASE) is None


async def test_a_one_phase_battery_asks_its_phase(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """A new direct Marstek Venus on three phases: no silent "all phases"."""
    entry = await _entry(hass, None)
    flows = hass.config_entries.subentries
    result = await flows.async_init(
        (entry.entry_id, SUBENTRY_BATTERY), context={"source": SOURCE_USER}
    )
    result = await _connection(hass, result, VENUS_V3)
    for data in (DIRECT, {**DIRECT, CONF_PHASE: "none"}):
        with pytest.raises(InvalidData):
            await flows.async_configure(result["flow_id"], data)
    await flows.async_configure(result["flow_id"], {**DIRECT, CONF_PHASE: "l2"})
    await hass.async_block_till_done()
    (battery,) = entry.subentries.values()
    assert battery.data[CONF_PHASE] == "l2"


async def test_reconfigure_asks_a_missing_phase(
    hass: HomeAssistant, venus: FakeVenus
) -> None:
    """One linked before: a repair issue, and the form offers no "all"."""
    entry = await _entry(hass, "none")
    issue = ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PHASE)
    assert issue is not None
    assert issue.translation_placeholders == {"batteries": "Venus"}
    (battery_id,) = entry.subentries
    result = await entry.start_subentry_reconfigure_flow(hass, battery_id)
    result = await _connection(hass, result, VENUS_V3)
    (phase,) = [k for k in result["data_schema"].schema if k == CONF_PHASE]
    assert (phase.description or {}).get("suggested_value") is None
    await hass.config_entries.subentries.async_configure(
        result["flow_id"], {**DIRECT, CONF_PHASE: "l3"}
    )
    await hass.async_block_till_done()
    assert entry.subentries[battery_id].data[CONF_PHASE] == "l3"
    assert ir.async_get(hass).async_get_issue(DOMAIN, ISSUE_PHASE) is None


def test_phase_check_only_for_one_phase_types(hass: HomeAssistant) -> None:
    """Not on one phase, nor for a type that may be on three."""
    issues = ir.async_get(hass)
    spread = replace(CONFIG, phase="none")
    check_battery_phases(hass, [spread], 1)
    assert issues.async_get_issue(DOMAIN, ISSUE_PHASE) is None
    check_battery_phases(hass, [replace(spread, direct_driver="victron_gx")], 3)
    assert issues.async_get_issue(DOMAIN, ISSUE_PHASE) is None
    check_battery_phases(hass, [spread], 3)
    assert issues.async_get_issue(DOMAIN, ISSUE_PHASE) is not None
