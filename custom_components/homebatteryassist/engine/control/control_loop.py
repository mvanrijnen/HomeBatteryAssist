"""The control loop: HomeBatteryAssist controls real batteries.

Off unless the setting *Control on* (``control_enabled``) is on, and then only
for the batteries whose form says *Controlled by HomeBatteryAssist*
(``control``). Each round it gives such a battery the power the virtual
batteries would get in its place: the loop IS the virtual battery simulator
(``VirtualBatterySimulator``) on the controlled real batteries, so both share
every step — zero on the meter (PD control on the measured grid) or the
selected plan, as the active planner module says (one choice: *Zero on the
meter* gives zero on the meter, *Arbitrage* the plan), full charges, phase
protection, peak shaving, the interceptor, the state of charge limits and the
system limits.

What differs from the simulation:

- the grid is the measured grid **without** the controlled batteries (their
  measured power taken off, as for a twin): what the house and the sun ask;
- the powers are not simulated but sent, per battery through its
  ``BatteryController`` (watchdog, throttle, deadband, limits, release on any
  error) over its direct connection (``LinkDriver``) or, without one, its
  integration (``ReaderDriver``);
- what the batteries do is what they are measured to do (no simulated delay).

A battery is handed back to its own control (released) and not commanded
while a test runs on it (``ControlTest``), while it does not follow its
command (``CommandMonitor``), while its state of charge or power is unknown,
or while the grid measurement is gone; it is taken up again when that ends.
On stop (unload, Home Assistant stopping) every battery is released.
"""

from __future__ import annotations

import asyncio
import logging
import math
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant
from homeassistant.helpers.event import async_track_time_interval

from ..devices.batteries import reader_for
from ..devices.batteries.response import BatteryResponse
from ..devices.batteries.virtual import (
    PhaseDevice,
    VirtualBatterySimulator,
    limit_power,
    without_batteries,
)
from ..explain import DecisionLog
from ..measure.battery_monitor import (
    BatteryConfig,
    BatteryInput,
    direct_link,
    twinned_ids,
)
from ..measure.house_measurement import STORES_ALL_W, covers, nom_balance
from .battery_controller import BatteryController
from .pd_controller import PdController, PdSettings
from .reader_driver import LinkDriver, ReaderDriver

_LOGGER = logging.getLogger(__name__)

CONTROL_MODE_NOM = "nom"  # zero on the meter (the planner module says so)
CONTROL_MODE_PLAN = "plan"  # the selected plan (arbitrage, full charges, ...)

HOLD_TEST = "test"
HOLD_NOT_FOLLOWING = "not_following"
HOLD_METER = "meter"
HOLD_UNKNOWN = "unknown"
HOLD_OSCILLATING = "oscillating"

# Zero on the meter on a real battery: from the previous command, a part of
# what the meter shows per round (the battery's own reading comes seconds
# late and must not steer). The direction only turns for a real need.
REAL_NOM = PdSettings(kp=0.5, kd=0.0, max_step_w=1000.0, hysteresis_w=100.0)
# Safety: the direction turning this often within the window = oscillating:
# the batteries go back to their own control for OSCILLATION_PAUSE.
OSCILLATION_FLIPS = 4
OSCILLATION_WINDOW = timedelta(minutes=1)
OSCILLATION_PAUSE = timedelta(minutes=10)
WATCH = timedelta(seconds=1)  # watchdog and release retries, own timer
STOP_WAIT = 15.0  # s to wait at a stop for a command that is being sent
STOP_RETRIES = 2  # a failed release at a stop is tried again so many times
STOP_RETRY_DELAY = 1.0  # s between those
FLIP_W = 100.0  # a command at least this big counts for its direction


class ControlLoop(VirtualBatterySimulator):
    """Turns zero on the meter (or the plan) into commands per real battery."""

    def __init__(
        self,
        hass: HomeAssistant,
        batteries: BatteryInput,
        measurements: Any,
        forecast: Any,
        decisions: DecisionLog,
        *,
        monitor: Any = None,  # CommandMonitor: does a battery follow?
        tests: Any = None,  # ControlTest: a running test has the battery
    ) -> None:
        """Initialize: a controller per battery that may and can be controlled."""
        super().__init__(hass, batteries, measurements, forecast, decisions)
        self._monitor = monitor
        self._tests = tests
        self.controllers: dict[str, BatteryController] = {}
        self.writers: dict[str, str] = {}  # battery id -> how it is reached
        twins = twinned_ids(batteries.configs)
        for config in batteries.configs:
            if config.virtual or not config.control or config.id in twins:
                continue
            link = direct_link(hass, config)
            reader = reader_for(hass, config)
            if link is not None and link.can_write:
                driver: Any = LinkDriver(hass, link, config)
                self.writers[config.id] = link.driver.name
            elif link is None and reader is not None and reader.can_write:
                driver = ReaderDriver(hass, reader, config)
                self.writers[config.id] = reader.name
            else:
                decisions.async_log("battery", "control_not_possible", name=config.name)
                continue
            self.controllers[config.id] = BatteryController(
                driver,
                enabled=True,
                limits=(config.max_charge_w, config.max_discharge_w),
            )
        self.holding: dict[str, str] = {}  # battery id -> why it is released now
        self.sent: dict[str, float | None] = {}  # last power asked (None: held)
        self._failed: set[str] = set()
        self._busy = False
        self._send_task: asyncio.Task[None] | None = None
        self._unsub_watch: CALLBACK_TYPE | None = None
        self._stuck: set[str] = set()  # could not be handed back (told)
        # Zero on the meter as an integrating controller on the meter alone:
        # never "direct" from the battery's measured power (a real battery's
        # reading lags; steering on it turned the direction every round).
        self._direct = False
        self._pd = PdController(
            REAL_NOM
            if getattr(forecast, "nom_control", "direct") != "pd"
            else replace(forecast.pd_settings, kd=0.0)
        )
        self._flips: list[datetime] = []
        self._direction = 0
        self._paused_until: datetime | None = None
        # A planned discharge on the meter alone too (as zero on the meter):
        # its own integrating controller and last command.
        self._plan_pd = PdController(self._pd.settings)
        self._plan_command: float | None = None

    # -- what differs from the simulation ---------------------------------
    @property
    def virtual(self) -> list[BatteryConfig]:
        """The batteries this loop drives (the name is the simulator's)."""
        return [c for c in self._batteries.configs if c.id in self.controllers]

    def _flow(self) -> Any:
        """The measured grid without the controlled batteries: what the
        house and the sun ask of them."""
        flow = super()._flow()
        if flow is None:
            return None
        states = self._batteries.states
        if any(states[c.id].power_w is None for c in self.virtual):
            return None  # the grid without them is not known now
        phases = max(len(flow.phase_w), 1)
        return without_batteries(
            flow,
            [
                (
                    PhaseDevice.from_config(c, phases).phase,
                    states[c.id].power_w or 0.0,
                )
                for c in self.virtual
            ],
        )

    def _plan_live(
        self,
        planned_w: float,
        flow: Any,
        slot: Any,
        hours: float,
        expected_w: float | None,
    ) -> float:
        """The plan on a real battery, where it depends on what the meter
        shows, steered on the meter from the previous command (a battery's
        own power reading lags: working out the surplus or the need from it
        switched the command between 0 W and the full power every round):

        - a discharge: never into the grid unless the plan chose to, at most
          the planned power unless using the batteries pays now (``covers``);
        - a charge with solar power: the grid part the plan chose stays
          fixed, on top the real surplus (all of it when the plan stores the
          whole forecast surplus, else at most the planned power).

        A charge without a known solar surplus is a fixed power: as planned."""
        fixed_charge = planned_w >= 0 and (expected_w is None or slot is None)
        if self.holding or fixed_charge:
            self._plan_pd.reset()
            self._plan_command = None
            return self._unlimited(
                super()._plan_live(planned_w, flow, slot, hours, expected_w)
            )
        if planned_w < 0:
            ideal = min(nom_balance(flow, min(slot.grid_w, 0.0)), 0.0)
            low, high = (-math.inf if covers(slot) else planned_w), 0.0
        else:
            sun = min(planned_w, max(expected_w or 0.0, 0.0))
            grid_part = planned_w - sun
            # Zero on the meter around the grid part: the real surplus on
            # top of it. No surplus left: the grid part alone, a fixed power
            # (steering towards it from the lagging reading would overshoot).
            ideal = nom_balance(flow, grid_part)
            if ideal <= grid_part:
                self._plan_pd.reset()
                self._plan_command = grid_part
                return self._unlimited(grid_part)
            stores_all = planned_w >= max(expected_w or 0.0, 0.0) - STORES_ALL_W
            low, high = grid_part, (math.inf if stores_all else planned_w)
        states = self._batteries.states
        actual = sum(states[c.id].power_w or 0.0 for c in self.virtual)
        interval = getattr(self._forecast, "react_interval", None)
        scale = hours * 3600 / interval.total_seconds() if interval else 1.0
        new = self._plan_pd.step(ideal, actual, self._plan_command, scale)
        new = min(max(new, low), high)
        self._plan_command = new
        return new

    def _unlimited(self, charge_w: float) -> float:
        """A planned grid charge as asked of the batteries: a battery that
        limits its charge power itself (``power_limits`` reason ``limited``,
        e.g. cold) was planned at that limit, but is asked in proportion up
        to its full power. The limit is for the plans (how long, how much);
        the battery takes what it can, so it shows when the limit is over
        (asked only the limit, it followed it and the limit stayed)."""
        if charge_w <= 0:
            return charge_w
        limits = getattr(self._forecast, "power_limits", None) or {}
        planned = full = 0.0
        for config in self.virtual:
            full += config.max_charge_w
            info = limits.get(config.id)
            if info and info.get("reason") == "limited":
                planned += min(float(info["charge_w"]), config.max_charge_w)
            else:
                planned += config.max_charge_w
        if planned <= 0 or planned >= full:
            return charge_w
        return min(charge_w * full / planned, full)

    @property
    def mode(self) -> str:
        """``nom`` or ``plan``: what the active planner module makes it do."""
        data = getattr(self._forecast, "data", None)
        return CONTROL_MODE_NOM if self._follows_nom(data) else CONTROL_MODE_PLAN

    def _response(self, battery_id: str) -> BatteryResponse:
        """No simulated reaction: what a battery does is measured."""
        if battery_id not in self._responses:
            self._responses[battery_id] = BatteryResponse(0.0, 0.0)
        return self._responses[battery_id]

    def _apply(
        self,
        now: datetime,
        elapsed: timedelta,
        hours: float,
        wanted: dict[str, float],
        socs: dict[str, float],
        full: dict[str, Any],
    ) -> tuple[dict[str, float], dict[str, float]]:
        """Send the powers (within each battery's limits); what they do is
        their measured power."""
        powers: dict[str, float] = {}
        commands: dict[str, float] = {}
        send: dict[str, tuple[float | None, str | None]] = {}
        self._watch_direction(now, sum(wanted.values()))
        for config in self.virtual:
            state = self._batteries.states[config.id]
            limits = replace(config, max_soc=100.0) if full[config.id] else config
            command, _soc = limit_power(
                limits, socs[config.id], wanted[config.id], hours
            )
            commands[config.id] = command
            powers[config.id] = state.power_w or 0.0
            hold = self._hold_reason(config.id, now)
            send[config.id] = (None if hold else command, hold)
        if not self._busy:
            self._busy = True
            self._send_task = self.hass.async_create_task(self._async_send(now, send))
        return powers, commands

    def _watch_direction(self, now: datetime, total_w: float) -> None:
        """The safety net: the total command turning direction too often
        (charge <-> discharge) pauses the control (released) for a while."""
        direction = (total_w > FLIP_W) - (total_w < -FLIP_W)
        if direction and self._direction and direction != self._direction:
            self._flips.append(now)
        if direction:
            self._direction = direction
        self._flips = [t for t in self._flips if now - t <= OSCILLATION_WINDOW]
        if len(self._flips) >= OSCILLATION_FLIPS and self._paused_until is None:
            self._paused_until = now + OSCILLATION_PAUSE
            self._flips.clear()
            self._pd.reset()
            self._commands = {}

    def _hold_reason(self, battery_id: str, now: datetime) -> str | None:
        """Why a battery is not commanded now (released), if so."""
        if self._paused_until is not None:
            if now < self._paused_until:
                return HOLD_OSCILLATING
            self._paused_until = None
            self._direction = 0
            self._pd.reset()
            self._commands = {}
        if self._testing(battery_id):
            return HOLD_TEST
        check = (
            self._monitor.checks.get(battery_id) if self._monitor is not None else None
        )
        if check is not None and check.problem:
            return HOLD_NOT_FOLLOWING
        if self._meter_lost:
            return HOLD_METER
        state = self._batteries.states[battery_id]
        if state.soc is None or state.power_w is None:
            return HOLD_UNKNOWN
        return None

    def _testing(self, battery_id: str) -> bool:
        """Whether a test has the battery (also while it is handed back)."""
        return any(
            battery_id in getattr(self._tests, name, {})
            for name in ("runs", "releasing")
        )

    async def _async_watch(self, now: datetime) -> None:
        """Every second, apart from the rounds: release a battery without a
        fresh command (the rounds stopped or fail) and try a failed release
        again, also while the battery is held."""
        for battery_id, controller in list(self.controllers.items()):
            if self._testing(battery_id) or self.holding.get(battery_id) == HOLD_TEST:
                continue
            await controller.async_watch(now)
            self._tell_stuck(battery_id, controller)

    def _tell_stuck(self, battery_id: str, controller: BatteryController) -> None:
        """Why: a battery that could not be handed back (once; not one that
        had no command, e.g. not reachable yet after a start)."""
        if not controller.state.release_pending:
            self._stuck.discard(battery_id)
        elif controller.commanded and battery_id not in self._stuck:
            self._stuck.add(battery_id)
            name = next(
                (c.name for c in self._batteries.configs if c.id == battery_id),
                battery_id,
            )
            self._decisions.async_log("battery", "control_release_failed", name=name)

    async def _async_send(
        self, now: datetime, send: dict[str, tuple[float | None, str | None]]
    ) -> None:
        try:
            for battery_id, (power, hold) in send.items():
                controller = self.controllers[battery_id]
                name = next(
                    c.name for c in self._batteries.configs if c.id == battery_id
                )
                was = self.holding.get(battery_id)
                if hold is not None:
                    if was != hold:
                        self.holding[battery_id] = hold
                        if hold == HOLD_TEST:  # not ours to release
                            controller.forget()
                        else:
                            await controller.async_release(hold)
                        self._decisions.async_log(
                            "battery",
                            "control_held",
                            name=name,
                            reason=f"@control_{hold}",
                        )
                    self.sent[battery_id] = None
                    continue
                if was is not None:
                    del self.holding[battery_id]
                    self._decisions.async_log("battery", "control_resumed", name=name)
                errors = controller.errors
                await controller.async_command(power, now)
                self.sent[battery_id] = power
                if controller.errors > errors and battery_id not in self._failed:
                    self._failed.add(battery_id)
                    self._decisions.async_log("battery", "control_failed", name=name)
                elif controller.errors == errors:
                    self._failed.discard(battery_id)
        except Exception:
            _LOGGER.exception("Control round failed")
        finally:
            self._busy = False

    # -- life cycle -------------------------------------------------------
    def async_start(self) -> None:
        """Start the rounds (only with a battery to control)."""
        if not self.controllers:
            return
        super().async_start()
        self._unsub_watch = async_track_time_interval(
            self.hass, self._async_watch, WATCH
        )
        self._decisions.async_log(
            "battery",
            "control_started",
            names=", ".join(f"{c.name} ({self.writers[c.id]})" for c in self.virtual),
            mode=f"@control_mode_{self.mode}",
        )

    async def async_stop_all(self, _event: Any = None) -> None:
        """Stop and hand every battery back to its own control. Its direct
        connection must still run then: stop this first."""
        super().async_stop()
        if self._unsub_watch is not None:
            self._unsub_watch()
            self._unsub_watch = None
        for controller in self.controllers.values():
            controller.stopped = True  # no new command
        if self._send_task is not None and not self._send_task.done():
            await asyncio.wait({self._send_task}, timeout=STOP_WAIT)
        for battery_id, controller in list(self.controllers.items()):
            if self.holding.get(battery_id) == HOLD_TEST:
                continue  # the test hands it back itself
            try:
                await controller.async_stop()
                for _ in range(STOP_RETRIES):
                    if (
                        not controller.state.release_pending
                        or controller.state.release_refused
                    ):
                        break
                    await asyncio.sleep(STOP_RETRY_DELAY)
                    await controller.async_release("retry")
                self._tell_stuck(battery_id, controller)
            except Exception:
                _LOGGER.exception("Releasing %s failed", battery_id)
        if self.controllers:
            self._decisions.async_log("battery", "control_stopped")
            self.controllers = {}

    def as_dict(self) -> dict[str, Any]:
        """For diagnostics and the dashboard."""
        return {
            "mode": self.mode,
            "batteries": {
                battery_id: {
                    "through": self.writers.get(battery_id),
                    "sent": self.sent.get(battery_id),
                    "held": self.holding.get(battery_id),
                    "active": controller.state.active,
                    "errors": controller.errors,
                }
                for battery_id, controller in self.controllers.items()
            },
        }
