"""What a battery can do at its temperature: observations to learn from.

A battery's own management (BMS) lowers the charge power when it is cold
(lithium iron phosphate must not charge near 0 °C) and both powers when it is
hot. The specifications rarely say how much, and a battery in a garage or a
shed has its own climate. So per real battery this records, every look of
the command check (``CommandMonitor``, every 15 s):

- **Power per temperature band** (``BAND_C`` wide), apart for charging and
  discharging: how often the battery was asked for a power it could have
  given (asked at least ``MIN_ASK_W``, the same command as the look before so
  ramping does not count, not near full (``TAPER_FROM``) or empty,
  charging/discharging
  allowed, no hysteresis) and how often it gave clearly less
  (``LIMITED_SHARE``), with what it gave then.
- **Hours**: per hour the battery's mean temperature, the outdoor temperature
  and the energy through the battery — to learn later how the battery's
  temperature follows the outdoor temperature (at rest) and how much it warms
  up while in use.

- **The charge limit now**: what a battery charged at while it was limited
  (as above): the median of the limited looks of the last ``LIMIT_WINDOW``,
  once there are ``LIMIT_LOOKS`` of them (a single dip of the battery's power
  is no limit: one look of 168 W set it for a night before), kept
  ``LIMIT_KEEP``; forgotten once it charges at a command above it. The plans
  count on no more than that (``ForecastCoordinator._derated``): on a cold
  night a Venus E v3 charged at about 800 W instead of 2500 W, and a plan
  counting on 2500 W filled it too late. The control loop still asks it the
  full power for a planned grid charge (``ControlLoop._unlimited``): the
  limit is for the plans, the battery takes what it can, and so it shows
  when the limit is over. The battery's own temperature reading does not
  tell it well (it charged at 1600 W and at 800 W at the same reading), so
  the plans use what it did, not the bands.

The bands and hours are recorded for diagnostics (backlog: plan per slot
with the power that fits the expected battery temperature).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from ...const import DOMAIN
from ..db_store import SaveThrottle
from ..devices.batteries import BatteryCommand
from ..measure.battery_monitor import BatteryConfig
from .command_check import reason_for

STORAGE_VERSION = 1
BAND_C = 2.0  # width of a temperature band (°C)
MIN_ASK_W = 100.0  # smaller commands say nothing about a limit
LIMITED_SHARE = 0.9  # gives less than this share of what it is asked: limited
SAME_COMMAND = 0.05  # the command changed less than this share: the same
NEAR_LIMIT = 5.0  # % from the minimum / maximum: the BMS tapers there anyway
# Charging slows down further from full: a warm Venus E v3 went from 2190 W
# to 1087 W at 92 % (live 2026-12-04), and that set the plans' limit for a
# day. Charge looks above the maximum minus this teach nothing.
TAPER_FROM = 15.0
MAX_GAP = timedelta(seconds=60)  # a longer gap between looks counts as this
KEEP = timedelta(days=60)  # hours kept
SAVE_DELAY = 600  # seconds
LIMIT_KEEP = timedelta(hours=24)  # a charge limit seen is used this long
LIMIT_WINDOW = timedelta(minutes=5)  # the limited looks a limit is the median of
LIMIT_LOOKS = 8  # at least this many (2 minutes of looks): no single dip


def band_of(celsius: float) -> int:
    """The temperature band (its lower bound, °C) holding ``celsius``."""
    return int(math.floor(celsius / BAND_C) * BAND_C)


@dataclass
class _Hour:
    start: datetime
    temp_cs: float = 0.0  # °C x seconds
    temp_s: float = 0.0
    outdoor_cs: float = 0.0
    outdoor_s: float = 0.0
    wh: float = 0.0  # energy through the battery (charged + discharged)


@dataclass
class BatteryTemperature:
    """The observations of one battery."""

    # direction ("charge" / "discharge") -> band (str °C) ->
    # {"n", "limited", "given_w" (sum while limited), "max_w" (most given)}
    bands: dict[str, dict[str, dict[str, float]]] = field(
        default_factory=lambda: {"charge": {}, "discharge": {}}
    )
    # {"start", "temp_c", "outdoor_c", "kwh"} per finished hour
    hours: list[dict[str, Any]] = field(default_factory=list)
    # The charge power while limited (W) and when last seen limited.
    limit_w: float | None = None
    limit_at: datetime | None = None
    _limited: list[tuple[datetime, float]] = field(default_factory=list)
    _hour: _Hour | None = None
    _last: datetime | None = None
    _last_command: float | None = None

    def observe(
        self,
        when: datetime,
        config: BatteryConfig,
        command: BatteryCommand | None,
        soc: float | None,
        power_w: float | None,
        temperature_c: float | None,
        outdoor_c: float | None = None,
    ) -> None:
        """One look at the battery."""
        seconds = 0.0
        if self._last is not None and when > self._last:
            seconds = min(when - self._last, MAX_GAP).total_seconds()
        self._last = when
        self._add_hour(when, seconds, power_w, temperature_c, outdoor_c)
        asked_w = command.power_w if command is not None else None
        same = (
            asked_w is not None
            and self._last_command is not None
            and abs(asked_w - self._last_command)
            <= SAME_COMMAND * max(abs(asked_w), abs(self._last_command))
        )
        self._last_command = asked_w
        if (
            command is None
            or asked_w is None
            or not same
            or power_w is None
            or temperature_c is None
            or abs(asked_w) < MIN_ASK_W
        ):
            return
        # Full, empty, switched off, hysteresis: not the temperature.
        if reason_for(command, soc, config) is not None:
            return
        charging = asked_w > 0
        if soc is not None and (
            soc <= config.min_soc + NEAR_LIMIT
            if not charging
            else soc >= min(config.max_soc, 100.0) - TAPER_FROM
        ):
            return
        most = config.max_charge_w if charging else config.max_discharge_w
        asked = min(abs(asked_w), most) if most > 0 else abs(asked_w)
        given = max(power_w if charging else -power_w, 0.0)
        direction = "charge" if charging else "discharge"
        band = self.bands[direction].setdefault(
            str(band_of(temperature_c)),
            {"n": 0, "limited": 0, "given_w": 0.0, "max_w": 0.0},
        )
        band["n"] += 1
        band["max_w"] = round(max(band["max_w"], given), 1)
        limited = given < LIMITED_SHARE * asked
        if limited:
            band["limited"] += 1
            band["given_w"] = round(band["given_w"] + given, 1)
        if charging:
            self._charge_limit(when, given, asked, limited)

    def _charge_limit(
        self, when: datetime, given: float, asked: float, limited: bool
    ) -> None:
        """Remember the charge power while limited: the median of the
        limited looks of the last ``LIMIT_WINDOW`` (at least ``LIMIT_LOOKS``),
        for ``LIMIT_KEEP``; forget it once it charges at a command above it."""
        if limited and given >= MIN_ASK_W:
            self._limited = [
                (at, w) for at, w in self._limited if when - at <= LIMIT_WINDOW
            ]
            self._limited.append((when, given))
            if len(self._limited) >= LIMIT_LOOKS:
                powers = sorted(w for _, w in self._limited)
                middle = len(powers) // 2
                median = (
                    powers[middle]
                    if len(powers) % 2
                    else (powers[middle - 1] + powers[middle]) / 2
                )
                self.limit_w = round(median, 1)
                self.limit_at = when
        elif not limited:
            self._limited = []
            if self.limit_w is not None and asked > self.limit_w:
                self.limit_w = self.limit_at = None

    def charge_limit_w(self, now: datetime) -> float | None:
        """The charge power it was limited to lately (None: not limited)."""
        if self.limit_w is None or self.limit_at is None:
            return None
        if now - self.limit_at > LIMIT_KEEP:
            return None
        return self.limit_w

    def _add_hour(
        self,
        when: datetime,
        seconds: float,
        power_w: float | None,
        temperature_c: float | None,
        outdoor_c: float | None,
    ) -> None:
        start = when.replace(minute=0, second=0, microsecond=0)
        hour = self._hour
        if hour is not None and hour.start != start:
            self._close(hour)
            hour = None
        if hour is None:
            hour = self._hour = _Hour(start)
            return  # the first look of an hour only starts it
        if seconds <= 0:
            return
        if temperature_c is not None:
            hour.temp_cs += temperature_c * seconds
            hour.temp_s += seconds
        if outdoor_c is not None:
            hour.outdoor_cs += outdoor_c * seconds
            hour.outdoor_s += seconds
        if power_w is not None:
            hour.wh += abs(power_w) * seconds / 3600

    def _close(self, hour: _Hour) -> None:
        if hour.temp_s <= 0:
            return
        self.hours.append(
            {
                "start": hour.start.isoformat(),
                "temp_c": round(hour.temp_cs / hour.temp_s, 1),
                "outdoor_c": round(hour.outdoor_cs / hour.outdoor_s, 1)
                if hour.outdoor_s > 0
                else None,
                "kwh": round(hour.wh / 1000, 3),
            }
        )
        cutoff = (hour.start - KEEP).isoformat()
        self.hours = [h for h in self.hours if h["start"] >= cutoff]

    def summary(self) -> dict[str, Any]:
        """Per direction and band (coldest first): looks, share limited and
        what it gave on average while limited; and the temperature range."""
        out: dict[str, Any] = {}
        for direction, bands in self.bands.items():
            rows = []
            for key in sorted(bands, key=float):
                b = bands[key]
                rows.append(
                    {
                        "from_c": float(key),
                        "to_c": float(key) + BAND_C,
                        "looks": int(b["n"]),
                        "limited_pct": round(100 * b["limited"] / b["n"])
                        if b["n"]
                        else None,
                        "limited_w": round(b["given_w"] / b["limited"])
                        if b["limited"]
                        else None,
                        "max_w": b["max_w"],
                    }
                )
            out[direction] = rows
        temps = [h["temp_c"] for h in self.hours]
        out["charge_limit_w"] = self.limit_w
        out["charge_limit_at"] = self.limit_at.isoformat() if self.limit_at else None
        out["hours"] = len(self.hours)
        out["temp_min_c"] = min(temps, default=None)
        out["temp_max_c"] = max(temps, default=None)
        return out

    def as_dict(self) -> dict[str, Any]:
        """For the store."""
        data: dict[str, Any] = {"bands": self.bands, "hours": self.hours}
        if self.limit_w is not None and self.limit_at is not None:
            data["limit"] = {"w": self.limit_w, "at": self.limit_at.isoformat()}
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> BatteryTemperature:
        """From the store (invalid parts dropped)."""
        result = cls()
        bands = data.get("bands") or {}
        for direction in ("charge", "discharge"):
            for key, b in (bands.get(direction) or {}).items():
                try:
                    float(key)
                    result.bands[direction][key] = {
                        "n": int(b["n"]),
                        "limited": int(b["limited"]),
                        "given_w": float(b["given_w"]),
                        "max_w": float(b["max_w"]),
                    }
                except (KeyError, TypeError, ValueError):
                    continue
        result.hours = [
            h
            for h in data.get("hours") or []
            if isinstance(h, dict) and isinstance(h.get("start"), str)
        ]
        limit = data.get("limit")
        if isinstance(limit, dict):
            try:
                at = dt_util.parse_datetime(str(limit["at"]))
                if at is not None:
                    result.limit_w, result.limit_at = float(limit["w"]), at
            except (KeyError, TypeError, ValueError):
                pass
        return result


class TemperatureLearning:
    """The observations of every real battery, kept in a store."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry_id: str,
        outdoor: Callable[[], float | None] | None = None,
    ) -> None:
        """Initialize."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, f"{DOMAIN}.{entry_id}.battery_temperature"
        )
        self._save = SaveThrottle(hass, self._store, self._data, SAVE_DELAY)
        self._outdoor = outdoor
        self.batteries: dict[str, BatteryTemperature] = {}

    async def async_load(self) -> None:
        """Load the stored observations."""
        data = await self._store.async_load() or {}
        self.batteries = {
            battery_id: BatteryTemperature.from_dict(value)
            for battery_id, value in (data.get("batteries") or {}).items()
            if isinstance(value, dict)
        }

    async def async_save(self) -> None:
        """Write to disk now."""
        await self._store.async_save(self._data())

    def _data(self) -> dict[str, Any]:
        return {
            "batteries": {
                battery_id: value.as_dict()
                for battery_id, value in self.batteries.items()
            }
        }

    def observe(
        self,
        when: datetime,
        config: BatteryConfig,
        command: BatteryCommand | None,
        soc: float | None,
        power_w: float | None,
        temperature_c: float | None,
    ) -> None:
        """One look at a real battery (from the command check)."""
        outdoor = None
        if self._outdoor is not None:
            try:
                outdoor = self._outdoor()
            except Exception:  # an outdoor source must not stop the recording
                outdoor = None
        battery = self.batteries.setdefault(config.id, BatteryTemperature())
        battery.observe(
            dt_util.as_utc(when),
            config,
            command,
            soc,
            power_w,
            temperature_c,
            outdoor,
        )
        self._save()

    def charge_limit_w(self, battery_id: str) -> float | None:
        """The charge power a battery was limited to lately (None: not)."""
        battery = self.batteries.get(battery_id)
        return battery.charge_limit_w(dt_util.utcnow()) if battery else None

    def summary(self) -> dict[str, Any]:
        """Per battery id what was observed (diagnostics)."""
        return {
            battery_id: value.summary() for battery_id, value in self.batteries.items()
        }
