"""Does a battery follow its command?

Whoever controls a battery (in this phase its own integration, e.g.
Omnibattery; later HomeBatteryAssist's control loop) tells it to charge or
discharge at a power. The battery's driver reads that command
(``BatteryReader.command``); this check compares it with the power the
battery really has.

Not following: a command of at least ``threshold_w`` while the battery moves
less than half of it (``FOLLOW_SHARE``, of the command or of its maximum power
when that is lower) in that direction, or goes the other way. Told once it
lasts ``start_after`` (starting up and ramping take seconds, so a short lag is
no message), over after ``END_AFTER`` of following again (or without a
command).

When it is explainable — full (charging), at its minimum (discharging),
charging/discharging switched off on the battery, the battery's hysteresis
after a full charge, or it moves a steady part of it in the right direction
(its own management limits the power, e.g. when it is cold: a Venus E v3
charged at about 1600 W and 800 W instead of 2500 W on cold nights) — *Why*
says so with the reason, and it is not a problem: no alarm, no notification,
and the control loop keeps the battery (it does not hand it back to its own
control, which discharged it meanwhile). When the explanation goes away it is
a problem only once it lasts ``start_after`` without one; a command the other
way ends an explained event (the battery needs time to turn around). Otherwise
it is a problem: *Why*
``battery_not_following`` (notification kind ``battery_command``), the
battery's problem sensor on, and ``_ended`` once it follows again.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import CALLBACK_TYPE, HomeAssistant, callback
from homeassistant.helpers.event import async_track_time_interval

from ..devices.batteries import BatteryCommand, command_readable
from ..devices.batteries import command as read_command
from ..devices.batteries import telemetry as battery_telemetry
from ..explain import DecisionLog
from ..measure.battery_monitor import BatteryConfig, BatteryInput
from ..units import state_to_celsius

_LOGGER = logging.getLogger(__name__)

FOLLOW_SHARE = 0.5
START_AFTER = timedelta(minutes=2)
END_AFTER = timedelta(minutes=1)
INTERVAL = timedelta(seconds=15)
SOC_MARGIN = 1.0  # % from the limit that counts as full / empty
# Near full a battery's BMS lowers the charge power itself (CV phase, LFP from
# about 95 %), and below about 5 °C it limits the charge current: no problem.
TAPER_MARGIN = 5.0
COLD_C = 5.0
# A battery that moves at least this share of what it is told (and at least
# LIMITED_MIN_W), in the right direction, limits its power itself (its BMS:
# cold, warm, cell voltages): explainable, not a problem.
LIMITED_SHARE = 0.2
LIMITED_MIN_W = 100.0


def follows(command_w: float, actual_w: float, max_w: float = 0.0) -> bool:
    """Whether the battery moves at least half of what it is told to (or of
    its maximum power, when that is lower), in the commanded direction."""
    target = abs(command_w)
    if max_w > 0:
        target = min(target, max_w)
    moved = actual_w if command_w > 0 else -actual_w
    return moved >= FOLLOW_SHARE * target


def limits_itself(
    command_w: float, actual_w: float | None, config: BatteryConfig
) -> bool:
    """Whether the battery moves a part of its command (``LIMITED_SHARE`` of
    it, or of its maximum power when that is lower) in the right direction:
    it limits the power itself."""
    if actual_w is None or command_w == 0:
        return False
    most = config.max_charge_w if command_w > 0 else config.max_discharge_w
    target = min(abs(command_w), most) if most > 0 else abs(command_w)
    moved = actual_w if command_w > 0 else -actual_w
    return moved >= max(LIMITED_MIN_W, LIMITED_SHARE * target)


def reason_for(
    command: BatteryCommand,
    soc: float | None,
    config: BatteryConfig,
    temperature_c: float | None = None,
    actual_w: float | None = None,
) -> str | None:
    """Why a battery cannot follow its command, if that is explainable
    (``actual_w``: its power now, to see whether it limits it itself)."""
    if command.power_w > 0:
        if not command.charge_allowed:
            return "charge_off"
        if command.hysteresis:
            return "hysteresis"
        if soc is not None and soc >= min(config.max_soc, 100.0) - SOC_MARGIN:
            return "full"
        if soc is not None and soc >= min(config.max_soc, 100.0) - TAPER_MARGIN:
            return "tapering"
        if temperature_c is not None and temperature_c < COLD_C:
            return "cold"
        if limits_itself(command.power_w, actual_w, config):
            return "limited"
    elif command.power_w < 0:
        if not command.discharge_allowed:
            return "discharge_off"
        if soc is not None and soc <= config.min_soc + SOC_MARGIN:
            return "empty"
        if limits_itself(command.power_w, actual_w, config):
            return "limited"
    return None


@dataclass
class _Event:
    start: datetime
    seen: datetime
    reason: str | None  # explainable now (None = a problem)
    problem: bool  # was a problem (told so: ended is told too)
    charging: bool  # the direction of the command


class CommandCheck:
    """Follows one battery's command against its power."""

    def __init__(
        self,
        threshold_w: float = 100.0,
        start_after: timedelta = START_AFTER,
    ) -> None:
        """Initialize."""
        self.threshold_w = threshold_w
        self.start_after = start_after
        self.event: _Event | None = None
        self.command: BatteryCommand | None = None
        self.actual_w: float | None = None
        self._since: datetime | None = None  # not following since (before start)
        self._unexplained: datetime | None = None  # ... without an explanation
        self._quiet: datetime | None = None  # following again since (in event)

    def restart(self) -> None:
        """Start over for a new command (e.g. a new test): an earlier
        command that was not followed says nothing about this one."""
        self.event = None
        self._since = self._unexplained = None
        self._quiet = None

    @property
    def problem(self) -> bool:
        """Not following, and not explainable."""
        return self.event is not None and self.event.reason is None

    def as_dict(self) -> dict[str, Any]:
        """For the dashboard and the problem sensor."""
        event = self.event
        return {
            "command_w": self.command.power_w if self.command else None,
            "actual_w": self.actual_w,
            "not_following": event is not None,
            "problem": self.problem,
            "reason": event.reason if event else None,
            "since": event.start.isoformat() if event else None,
        }

    def update(
        self,
        when: datetime,
        command: BatteryCommand | None,
        soc: float | None,
        actual_w: float | None,
        config: BatteryConfig,
        temperature_c: float | None = None,
        command_unknown: bool = False,
    ) -> tuple[str, dict[str, Any]] | None:
        """One look; returns a message to log, if any. ``command_unknown``:
        the command cannot be read now (not: the battery controls itself)."""
        self.command, self.actual_w = command, actual_w
        if command_unknown or (command is not None and actual_w is None):
            # The command or the battery's power is unknown now: nothing
            # tells it follows (again), so a problem stays as it is and a
            # count towards one waits (a sensor dropping out for one poll
            # does not start it over).
            if self.event is not None:
                self.event.seen = when
            self._quiet = None
            return None
        max_w = 0.0
        if command is not None:
            max_w = (
                config.max_charge_w if command.power_w > 0 else config.max_discharge_w
            )
        failing = (
            command is not None
            and actual_w is not None
            and abs(command.power_w) >= self.threshold_w
            and not follows(command.power_w, actual_w, max_w)
        )
        if not failing:
            self._since = self._unexplained = None
            return self._maybe_end(when)
        assert command is not None and actual_w is not None
        reason = reason_for(command, soc, config, temperature_c, actual_w)
        self._quiet = None
        if reason is not None:
            self._unexplained = None
        elif self._unexplained is None:
            self._unexplained = when
        # Without an explanation for long enough: only then a problem.
        lasting = (
            self._unexplained is not None
            and when - self._unexplained >= self.start_after
        )
        charging = command.power_w > 0
        if (
            self.event is not None
            and not self.event.problem
            and self.event.charging != charging
        ):
            # The command turned around: what explained the other direction
            # (full, cold, ...) says nothing about this one.
            self.event = None
            self._since = when
        if self.event is not None:
            self.event.seen = when
            self.event.charging = charging
            if reason is not None:
                self.event.reason = reason
            elif self.event.reason is not None and lasting:
                # It was explainable, now it is not.
                self.event.reason = None
                if not self.event.problem:
                    self.event.problem = True
                    self.event.start = self._unexplained or when
                    return self._told(
                        "battery_not_following", command, actual_w, config
                    )
            return None
        if self._since is None:
            self._since = when
        if when - self._since < self.start_after or (reason is None and not lasting):
            return None
        start = self._since if reason is not None else self._unexplained or when
        self.event = _Event(start, when, reason, reason is None, charging)
        self._since = None
        if reason is None:
            return self._told("battery_not_following", command, actual_w, config)
        return self._told(
            "battery_not_following_explained", command, actual_w, config, reason
        )

    def _told(
        self,
        key: str,
        command: BatteryCommand,
        actual_w: float,
        config: BatteryConfig,
        reason: str | None = None,
    ) -> tuple[str, dict[str, Any]]:
        assert self.event is not None
        params: dict[str, Any] = {
            "name": config.name,
            "direction": "@dir_charge" if command.power_w > 0 else "@dir_discharge",
            "command": f"{abs(command.power_w):.0f} W",
            "actual": f"{actual_w:.0f} W",
            "since": self.event.start,
        }
        if reason is not None:
            params["reason"] = f"@reason_{reason}"
        return key, params

    def _maybe_end(self, when: datetime) -> tuple[str, dict[str, Any]] | None:
        event = self.event
        if event is None:
            return None
        if self._quiet is None:
            self._quiet = when
        if when - self._quiet < END_AFTER:
            return None
        self.event = None
        self._quiet = None
        if not event.problem:
            return None
        return (
            "battery_not_following_ended",
            {"name": "", "start": event.start, "end": event.seen},
        )


# The steps of a look, as named in the log when one fails.
READ_COMMAND = "Command check: reading the command"
READ_STATE = "Command check: reading the state"
CHECK = "Command check"


class CommandMonitor:
    """Runs a ``CommandCheck`` per real battery every ``INTERVAL`` (also when
    the battery's power does not change, e.g. stuck at 0 W)."""

    def __init__(
        self,
        hass: HomeAssistant,
        batteries: BatteryInput,
        decisions: DecisionLog,
        threshold_w: float = 100.0,
        start_after: timedelta = START_AFTER,
        read: Callable[
            [HomeAssistant, BatteryConfig], BatteryCommand | None
        ] = read_command,
        readable: Callable[[HomeAssistant, BatteryConfig], bool] = command_readable,
        observer: Any = None,
    ) -> None:
        """Initialize. ``observer`` (``TemperatureLearning``) gets every look
        at a battery: command, state of charge, power and temperature."""
        self.hass = hass
        self._observer = observer
        self._batteries = batteries
        self._decisions = decisions
        self._read = read
        self._readable = readable
        self.checks: dict[str, CommandCheck] = {
            c.id: CommandCheck(threshold_w, start_after)
            for c in batteries.configs
            if not c.virtual
        }
        self._listeners: list[Callable[[], None]] = []
        self._unsub: CALLBACK_TYPE | None = None
        # What goes wrong now per battery and step (logged once).
        self._failing: set[tuple[str, str]] = set()

    def _failed(self, config: BatteryConfig, step: str) -> None:
        """Log an error (call it in ``except``): in full the first time, not
        again every look for as long as it lasts."""
        if (config.id, step) in self._failing:
            _LOGGER.debug("%s of %s still fails", step, config.name, exc_info=True)
            return
        self._failing.add((config.id, step))
        _LOGGER.exception(
            "%s of %s failed; not logged again until it works", step, config.name
        )

    def _worked(self, config: BatteryConfig, step: str) -> None:
        """The step works (again): a next error is logged."""
        self._failing.discard((config.id, step))

    @callback
    def async_start(self) -> None:
        """Start looking."""
        if self.checks:
            self._unsub = async_track_time_interval(
                self.hass, self.async_check, INTERVAL
            )

    @callback
    def async_stop(self) -> None:
        """Stop looking."""
        if self._unsub is not None:
            self._unsub()
            self._unsub = None

    @callback
    def async_add_listener(self, listener: Callable[[], None]) -> CALLBACK_TYPE:
        """Call ``listener`` after every look."""
        self._listeners.append(listener)
        return lambda: self._listeners.remove(listener)

    def state(self, battery_id: str) -> dict[str, Any] | None:
        """The check of a battery, for the dashboard (None: not checked)."""
        check = self.checks.get(battery_id)
        return check.as_dict() if check else None

    def _temperature(self, config: BatteryConfig) -> float | None:
        """The battery's temperature: its sensor, else what its driver reads."""
        if config.temperature_sensor:
            celsius = state_to_celsius(self.hass.states.get(config.temperature_sensor))
            if celsius is not None:
                return celsius
        try:
            return battery_telemetry(self.hass, config).temperature_c
        except Exception:  # a reader must not stop the check
            return None

    def _read_safely(self, config: BatteryConfig) -> tuple[BatteryCommand | None, bool]:
        """The command of one battery now and whether it cannot be read: a
        reader that raises counts as unreadable, never as no command."""
        try:
            command = self._read(self.hass, config)
        except Exception:  # one battery's error must not stop the others
            self._failed(config, READ_COMMAND)
            return None, True
        self._worked(config, READ_COMMAND)
        if command is not None:
            return command, False
        try:
            readable = self._readable(self.hass, config)
        except Exception:  # one battery's error must not stop the others
            self._failed(config, READ_STATE)
            return None, True
        self._worked(config, READ_STATE)
        return None, not readable

    @callback
    def async_check(self, now: datetime) -> None:
        """Look at every real battery once."""
        for config in self._batteries.configs:
            check = self.checks.get(config.id)
            if check is None:
                continue
            try:
                self._check_battery(now, config, check)
            except Exception:  # one battery's error must not stop the others
                self._failed(config, CHECK)
            else:
                self._worked(config, CHECK)
        for listener in list(self._listeners):
            listener()

    def _check_battery(
        self, now: datetime, config: BatteryConfig, check: CommandCheck
    ) -> None:
        """One look at one battery; tells it in *Why* when something changed."""
        state = self._batteries.states[config.id]
        command, command_unknown = self._read_safely(config)
        celsius = self._temperature(config)
        result = check.update(
            now,
            command,
            state.soc,
            state.power_w,
            config,
            celsius,
            command_unknown,
        )
        if self._observer is not None:
            self._observer.observe(
                now, config, command, state.soc, state.power_w, celsius
            )
        if result is not None:
            key, params = result
            params["name"] = config.name
            self._decisions.async_log("battery", key, **params)
