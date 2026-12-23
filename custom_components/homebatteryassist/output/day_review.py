"""Looking back at one earlier day: what happened against what was forecast.

Websocket ``homebatteryassist/day_review`` for the dashboard's flow chart:
per local day (up to 28 days back, as long as the history and the forecast
results are kept) the measured flows (house, PV, battery, excluded devices,
grid, per history interval), the forecast that was made for it (house and PV,
from the forecast accuracy results, at the chosen lead time), the prices
(published and as estimated then) and the battery plan against what the
batteries did (the plan check). Totals per day for the summary.

Lead time ``ahead``: the forecast made well before (6-24 h, else further
ahead, else nearer), the one the plan was mostly built on; ``late``: the last
one, shortly before (0-1 h, else the nearest there is).
"""

from __future__ import annotations

from bisect import bisect_right
from collections import Counter
from collections.abc import Callable
from datetime import date, datetime, timedelta
from itertools import pairwise
from typing import Any

import voluptuous as vol
from homeassistant.components import websocket_api
from homeassistant.core import HomeAssistant, callback
from homeassistant.util import dt as dt_util

from ..const import DOMAIN, NAME
from ..engine.evaluation.forecast_accuracy import BUCKET_KEYS, PV_CORRECTOR_KIND
from ..engine.evaluation.plan_check import followed_pct

# Lead times to take a forecast from, in order of preference.
LEADS: dict[str, tuple[str, ...]] = {
    "ahead": ("6-24h", "1-2d", "2-3d", "3-5d", "5d+", "1-6h", "0-1h"),
    "late": BUCKET_KEYS,
}


def _ms(when: datetime) -> int:
    return int(when.timestamp() * 1000)


def pick(pred: dict[str, float], lead: str) -> float | None:
    """The prediction at the preferred lead time that exists."""
    return next((pred[b] for b in LEADS[lead] if b in pred), None)


def day_bounds(day: date) -> tuple[datetime, datetime]:
    """Start and end (UTC) of a local day."""
    start = dt_util.start_of_local_day(day)
    end = dt_util.start_of_local_day(start + timedelta(hours=26))
    return dt_util.as_utc(start), dt_util.as_utc(end)


def slot_minutes(records: list[dict[str, Any]], rows: list[list[Any]]) -> list[float]:
    """The length of the forecast slot of each row (``[time ms, ...]``).

    That of the history record it was compared with; without one the usual
    length of the day's records, else the shortest step between the rows
    (never the first: slots can be missing), at most an hour.
    """
    lengths: dict[int, float] = {}
    for r in records:
        when = dt_util.parse_datetime(r["start"])
        if when is not None and r.get("minutes"):
            lengths[_ms(when)] = float(r["minutes"])
    if lengths:
        usual = Counter(lengths.values()).most_common(1)[0][0]
    else:
        gaps = [(b[0] - a[0]) / 60000 for a, b in pairwise(rows) if b[0] > a[0]]
        usual = min([*gaps, 60.0]) if gaps else 15.0
    return [lengths.get(row[0], usual) for row in rows]


def day_review(
    records: list[dict[str, Any]],
    results: dict[str, list[dict[str, Any]]],
    plan_records: list[dict[str, Any]],
    pv_kind: str,
    day: date,
    lead: str,
) -> dict[str, Any]:
    """Everything the dashboard shows for one earlier day."""
    start, end = day_bounds(day)
    lo, hi = start.isoformat(), end.isoformat()

    def within(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [r for r in items if lo <= r["start"] < hi]

    measured = []
    totals = {"house": 0.0, "pv": 0.0, "imported": 0.0, "exported": 0.0}
    totals |= {"charged": 0.0, "discharged": 0.0, "excluded": 0.0}
    for r in within(records):
        when = dt_util.parse_datetime(r["start"])
        if when is None:
            continue
        house = float(r.get("avg_w") or 0.0)
        pv = float(r.get("pv_w") or 0.0)
        battery = float(r.get("battery_w") or 0.0)
        excluded = float(r.get("excluded_w") or 0.0)
        # house = grid + pv - excluded - battery
        grid = house - pv + excluded + battery
        hours = float(r.get("minutes") or 0) / 60 * float(r.get("coverage") or 1.0)
        measured.append(
            [
                _ms(when),
                round(house),
                round(pv),
                round(battery),
                round(excluded),
                round(grid),
                float(r.get("minutes") or 15),
            ]
        )
        totals["house"] += house * hours / 1000
        totals["pv"] += pv * hours / 1000
        totals["excluded"] += excluded * hours / 1000
        totals["imported"] += max(grid, 0.0) * hours / 1000
        totals["exported"] += max(-grid, 0.0) * hours / 1000
        totals["charged"] += max(battery, 0.0) * hours / 1000
        totals["discharged"] += max(-battery, 0.0) * hours / 1000

    def forecast(kind: str) -> list[list[Any]]:
        out = []
        for r in within(results.get(kind, [])):
            when = dt_util.parse_datetime(r["start"])
            value = pick(r.get("pred") or {}, lead)
            if when is not None and value is not None:
                out.append([_ms(when), round(value, 4), r.get("actual")])
        return out

    house_fc = forecast("consumption")
    house_minutes = slot_minutes(within(records), house_fc)
    pv_fc = forecast(pv_kind if results.get(pv_kind) else "pv")
    prices = forecast("price")

    def energy(
        rows: list[list[Any]], minutes: list[float]
    ) -> tuple[float, float] | None:
        """(forecast, measured) kWh over the slots that have both."""
        both = [
            (f * length / 60000, a * length / 60000)
            for (_, f, a), length in zip(rows, minutes, strict=True)
            if f is not None and a is not None
        ]
        if not both:
            return None
        return (
            round(sum(f for f, _ in both), 2),
            round(sum(a for _, a in both), 2),
        )

    priced = [(f, a) for _, f, a in prices if f is not None and a is not None]
    plan = within(plan_records)
    return {
        "day": day.isoformat(),
        "start": _ms(start),
        "end": _ms(end),
        "lead": lead,
        # [time ms, house, PV, battery (+ charging), excluded, grid] W, minutes
        "measured": measured,
        # [time ms, forecast W, measured W, minutes] per forecast slot
        "house_forecast": [
            [*row, length] for row, length in zip(house_fc, house_minutes, strict=True)
        ],
        # [time ms, forecast W (Wh per hour), measured W] per hour
        "pv_forecast": pv_fc,
        # [time ms, estimated price, published price] per price slot
        "prices": prices,
        # [time ms, planned W, actual W] of the batteries
        "battery_plan": [
            [_ms(t), r.get("plan_w"), r.get("actual_w")]
            for r in plan
            if (t := dt_util.parse_datetime(r["start"])) is not None
        ],
        "totals": {k: round(v, 2) for k, v in totals.items()},
        "house_vs": energy(house_fc, house_minutes),
        "pv_vs": energy(pv_fc, [60.0] * len(pv_fc)),  # per hour
        "price_vs": (
            round(sum(f for f, _ in priced) / len(priced), 4),
            round(sum(a for _, a in priced) / len(priced), 4),
        )
        if priced
        else None,
        "followed": {
            "real": followed_pct(plan, "real"),
            "virtual": followed_pct(plan, "virtual"),
        },
    }


def forecast_points(
    results: dict[str, list[dict[str, Any]]],
    kind: str,
    since: datetime,
    lead: str,
) -> list[list[Any]]:
    """[time ms, forecast] of one kind from ``since`` at the lead time."""
    lo = since.isoformat()
    out = []
    for r in results.get(kind, []):
        if r["start"] < lo:
            continue
        when = dt_util.parse_datetime(r["start"])
        value = pick(r.get("pred") or {}, lead)
        if when is not None and value is not None:
            out.append([_ms(when), round(value, 4)])
    return out


def _slot_lookup(
    rows: list[list[Any]], minutes: float
) -> Callable[[int], list[Any] | None]:
    """The row whose slot (start .. next start, at most ``minutes``) holds a time."""
    starts = [row[0] for row in rows]
    limit = minutes * 60000

    def find(when: int) -> list[Any] | None:
        i = bisect_right(starts, when) - 1
        if i < 0:
            return None
        end = starts[i + 1] if i + 1 < len(starts) else starts[i] + limit
        return rows[i] if when < min(end, starts[i] + limit) else None

    return find


# Columns of the export, in order (the dashboard translates them).
EXPORT_COLUMNS = (
    "start",
    "minutes",
    "house_w",
    "house_forecast_w",
    "pv_w",
    "pv_forecast_w",
    "battery_w",
    "battery_planned_w",
    "excluded_w",
    "grid_w",
    "price",
    "price_estimated",
)


def export_rows(
    records: list[dict[str, Any]],
    results: dict[str, list[dict[str, Any]]],
    plan_records: list[dict[str, Any]],
    pv_kind: str,
    since: datetime,
    lead: str,
) -> list[list[Any]]:
    """Measured against forecast per history interval since ``since``.

    One row per history record, columns ``EXPORT_COLUMNS`` (time in ms; W as
    the interval's average; ``None`` where nothing is known). A forecast or
    plan slot is matched to the interval that starts in it.
    """

    def kind_rows(kind: str) -> list[list[Any]]:
        rows = []
        for r in results.get(kind, []):
            if (when := dt_util.parse_datetime(r["start"])) is not None:
                rows.append(
                    [_ms(when), pick(r.get("pred") or {}, lead), r.get("actual")]
                )
        return sorted(rows, key=lambda row: row[0])

    house = _slot_lookup(kind_rows("consumption"), 60)
    pv = _slot_lookup(kind_rows(pv_kind if results.get(pv_kind) else "pv"), 60)
    price = _slot_lookup(kind_rows("price"), 60)
    plan = _slot_lookup(
        sorted(
            [_ms(t), r.get("plan_w")]
            for r in plan_records
            if (t := dt_util.parse_datetime(r["start"])) is not None
        ),
        60,
    )
    lo = since.isoformat()
    out = []
    for r in records:
        if r["start"] < lo or (when := dt_util.parse_datetime(r["start"])) is None:
            continue
        ms = _ms(when)
        h = float(r.get("avg_w") or 0.0)
        p = float(r.get("pv_w") or 0.0)
        b = float(r.get("battery_w") or 0.0)
        e = float(r.get("excluded_w") or 0.0)
        fh, fp, fr, pl = house(ms), pv(ms), price(ms), plan(ms)
        out.append(
            [
                ms,
                r.get("minutes"),
                round(h),
                None if fh is None or fh[1] is None else round(fh[1]),
                round(p),
                None if fp is None or fp[1] is None else round(fp[1]),
                round(b),
                None if pl is None or pl[1] is None else round(pl[1]),
                round(e),
                round(h - p + e + b),
                None if fr is None else fr[2],
                None if fr is None else fr[1],
            ]
        )
    return out


def first_day(records: list[dict[str, Any]]) -> str | None:
    """The oldest local day with history."""
    if not records:
        return None
    when = dt_util.parse_datetime(records[0]["start"])
    return dt_util.as_local(when).date().isoformat() if when else None


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/day_review",
        vol.Required("day"): str,
        vol.Optional("lead", default="ahead"): vol.In(tuple(LEADS)),
    }
)
@callback
def websocket_day_review(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """One earlier day: measured against forecast (dashboard flow chart)."""
    from .panel import _loaded_entry

    if (entry := _loaded_entry(hass)) is None:
        connection.send_error(msg["id"], "not_loaded", f"{NAME} is not loaded")
        return
    try:
        day = date.fromisoformat(msg["day"])
    except ValueError:
        connection.send_error(msg["id"], "invalid_day", "day must be YYYY-MM-DD")
        return
    data = entry.runtime_data
    forecast = data.forecast
    review = day_review(
        data.history.records,
        forecast.accuracy.results,
        data.plan_check.records,
        f"{PV_CORRECTOR_KIND}{forecast.pv_corrector_key}",
        day,
        msg["lead"],
    )
    review["first_day"] = first_day(data.history.records)
    review["price_unit"] = getattr(forecast, "price_unit", None)
    connection.send_result(msg["id"], review)


@websocket_api.websocket_command(
    {
        vol.Required("type"): f"{DOMAIN}/export",
        vol.Optional("days", default=7): vol.All(int, vol.Range(min=1, max=28)),
        vol.Optional("lead", default="ahead"): vol.In(tuple(LEADS)),
    }
)
@callback
def websocket_export(
    hass: HomeAssistant, connection: websocket_api.ActiveConnection, msg: dict[str, Any]
) -> None:
    """Measured against forecast per interval, for the dashboard's export."""
    from .panel import _loaded_entry

    if (entry := _loaded_entry(hass)) is None:
        connection.send_error(msg["id"], "not_loaded", f"{NAME} is not loaded")
        return
    data = entry.runtime_data
    forecast = data.forecast
    since = dt_util.start_of_local_day() - timedelta(days=msg["days"] - 1)
    connection.send_result(
        msg["id"],
        {
            "columns": EXPORT_COLUMNS,
            "rows": export_rows(
                data.history.records,
                forecast.accuracy.results,
                data.plan_check.records,
                f"{PV_CORRECTOR_KIND}{forecast.pv_corrector_key}",
                dt_util.as_utc(since),
                msg["lead"],
            ),
            "lead": msg["lead"],
            "price_unit": getattr(forecast, "price_unit", None),
        },
    )
