"""A battery's own standby use, learned from its state of charge while idle.

An idle battery still slowly loses charge (its electronics, the BMS). It
is too little to see in its power reading, but its state of charge steps
down now and then: from one step down to the next while it stays idle all
the time, the energy of that step over the time between them is its
standby use (W). The first step after it was active counts only as the
start: the state of charge settles for a while after charging or
discharging. Once there are ``MIN_SAMPLES``, the last ``SAMPLES`` are
pooled: their energy together over their time together. Not their median:
the use comes in modes (live 2026-12-15: about 7 W most of the time, 27 W
for an evening while the battery kept itself at 17 degrees), and the
median of such a mix lands between them (17 W, where 9 W was the average
over time that a plan needs).

Pure: the state is a dict kept in the battery's counters (persisted).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from homeassistant.util import dt as dt_util

IDLE_W = 10.0  # at most this (either way) counts as idle
SETTLE = timedelta(minutes=30)  # after being active, before a step counts
MIN_STEP = 1.0  # % down between the two moments (an integer SoC: one step)
MIN_HOURS = 1.0  # shorter between two steps: a jitter, not standby use
MAX_W = 50.0  # more is no standby use (a reading error, a hidden load)
SAMPLES = 10
MIN_SAMPLES = 2
KEEP = timedelta(days=30)


def learn(
    state: dict[str, Any],
    when: datetime,
    soc: float | None,
    power_w: float | None,
    capacity_kwh: float,
) -> None:
    """Feed one reading of a real battery into ``state``."""
    if soc is None or power_w is None or capacity_kwh <= 0:
        state.pop("anchor", None)
        return
    if abs(power_w) > IDLE_W:
        state["active"] = when.isoformat()
        state.pop("anchor", None)
        state["soc"] = soc
        return
    last = state.get("soc")
    state["soc"] = soc
    if last is None or soc == last:
        return
    if soc > last:
        # A step up while idle: the reading jitters; start again.
        state.pop("anchor", None)
        return
    active = state.get("active")
    since = dt_util.parse_datetime(active) if active else None
    if since is not None and when - since < SETTLE:
        state.pop("anchor", None)
        return
    anchor = state.get("anchor")
    if anchor is None:
        state["anchor"] = [when.isoformat(), soc]
        return
    began = dt_util.parse_datetime(anchor[0])
    drop = anchor[1] - soc
    if began is None:
        state["anchor"] = [when.isoformat(), soc]
        return
    hours = (when - began).total_seconds() / 3600
    if drop < MIN_STEP - 1e-9:
        return  # a finer state of charge: wait for a whole step
    if hours >= MIN_HOURS:
        watts = drop / 100 * capacity_kwh * 1000 / hours
        if watts <= MAX_W:
            samples = [
                s
                for s in state.get("samples", [])
                if (t := dt_util.parse_datetime(s[0])) is not None and when - t < KEEP
            ]
            wh = drop / 100 * capacity_kwh * 1000
            samples.append([when.isoformat(), round(watts, 2), round(wh, 1)])
            state["samples"] = samples[-SAMPLES:]
    state["anchor"] = [when.isoformat(), soc]


def standby_w(state: dict[str, Any] | None) -> float | None:
    """The learned standby use (W), None until there are enough samples:
    the energy of the samples over their time (each one step when stored
    before the energy was kept: equal weights)."""
    samples = [
        (s[1], s[2] if len(s) > 2 else 1.0)
        for s in (state or {}).get("samples", [])
        if s[1] > 0
    ]
    if len(samples) < MIN_SAMPLES:
        return None
    hours = sum(wh / watts for watts, wh in samples)
    return round(sum(wh for _, wh in samples) / hours, 1)
