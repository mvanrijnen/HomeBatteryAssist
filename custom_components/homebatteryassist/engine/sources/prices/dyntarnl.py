"""DynTarNL (HACS, mvanrijnen/ha-dyntarNL): Dutch supplier prices plus forecast.

Verified on a real installation. Per config entry the integration has, among
others (recognised by the end of their unique id):

- ``…_electricity_forecast_total_avg_24h``: attribute ``prices`` with
  ``[epoch ms, all-in price, "p"|"f"]`` (published, then forecast up to ~7 days)
  and ``forecast_market`` with the bare market price forecast;
- ``…_electricity_market_market_current``: attribute ``prices`` with the
  published bare market prices (yesterday, today, tomorrow).

- ``…_electricity_feedin_compensation_now`` (export price now, DynTarNL >= 1.2.0):
  attribute ``prices`` with the published export prices (market minus the
  supplier's purchase fee, may be negative); the forecast sensor then has
  ``forecast_export`` with the forecast export prices (only after the last
  published hour; only when DynTarNL's forecasts are on).

- ``…_electricity_sell_table`` (sell table, DynTarNL >= 1.3.0): attributes
  ``start`` (epoch seconds of the first row), ``resolution_min`` (15 or 60),
  ``fields`` (column names, e.g. ``price``, ``tax_ex``, ``src``) and ``rows``.
  Row *i* starts at ``start + i x resolution_min`` minutes (real seconds, so
  daylight saving time is no problem). ``price`` is what a kWh exported in that
  slot earns (may be negative, may be null: no price), ``src`` ``p:…``
  published, ``f:…`` forecast, ``c`` contract rate. From yesterday on, with
  the forecast when DynTarNL's forecasts are on.

Roles: ``import`` (all-in), ``market`` (bare, published + forecast) and
``export``: what exported energy earns on a dynamic contract.

Market: DynTarNL's market prices (``prices`` of the market sensor,
``forecast_market``) include VAT; the ``market`` role gives them without it
(divided by 1 + ``vat_percentage`` of the market sensor, 21 % when it is
missing), as every other price driver does, so a tariff that adds VAT does
not add it twice and the export price *bare market price* is bare.

Export: with net metering (in the Netherlands up to 31-12-2026) DynTarNL's
sell price equals the import price; such rows are recognised by
``tax_ex > 0``. HomeBatteryAssist never counts on net metering, so up to the
first sell table row without it the previous route is used: the export price
sensor and ``forecast_export`` when there (DynTarNL >= 1.2.0, recognised by the
attribute), otherwise the market price minus the ``purchase_fee`` of the market
sensor. Those are market incl. VAT minus the *purchase* fee, which no longer
holds from 2027 (bare market without VAT minus the *sales* fee): from that row
on only the sell table counts. A slot without a price there stays without one
(never filled in with the previous route). Without a sell table (DynTarNL <
1.3.0, or no row with a price) the previous route is used throughout, with a
warning once when it gives prices from 2027.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.const import ATTR_UNIT_OF_MEASUREMENT
from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from ...units import parse_float
from .base import (
    ROLE_EXPORT,
    ROLE_IMPORT,
    ROLE_MARKET,
    PriceData,
    PriceDriver,
    PriceSource,
)
from .price_points import (
    MARKET_ATTRIBUTES,
    PricePoint,
    merge_price_forecasts,
    parse_price_forecast,
)

DOMAIN = "dyntarnl"
FORECAST_SUFFIX = "_electricity_forecast_total_avg_24h"
MARKET_SUFFIX = "_electricity_market_market_current"
EXPORT_SUFFIX = "_electricity_feedin_compensation_now"
SELL_TABLE_SUFFIX = "_electricity_sell_table"
DEFAULT_VAT = 21.0  # % (the Netherlands), when the market sensor does not say
# Net metering ends in the Netherlands (used only when the table cannot tell).
NETTING_ENDS = datetime(2027, 1, 1, tzinfo=ZoneInfo("Europe/Amsterdam"))

_LOGGER = logging.getLogger(__name__)
_WARNED: set[str] = set()  # sources warned about the old export route


def _entity(hass: HomeAssistant, entry_id: str, suffix: str) -> str | None:
    registry = er.async_get(hass)
    return next(
        (
            e.entity_id
            for e in er.async_entries_for_config_entry(registry, entry_id)
            if e.domain == "sensor" and e.unique_id.endswith(suffix)
        ),
        None,
    )


class DynTarNLDriver(PriceDriver):
    """All-in and bare market prices of DynTarNL, with its multi-day forecast."""

    key = DOMAIN
    name = "DynTarNL"
    verified = True

    def find(self, hass: HomeAssistant) -> list[PriceSource]:
        """One source per DynTarNL entry that has the forecast sensor."""
        return [
            PriceSource(
                self.key,
                entry.entry_id,
                f"{self.name}: {entry.title}",
                frozenset({ROLE_IMPORT, ROLE_MARKET, ROLE_EXPORT}),
                7,
            )
            for entry in hass.config_entries.async_entries(DOMAIN)
            if _entity(hass, entry.entry_id, FORECAST_SUFFIX)
        ]

    async def async_read(
        self, hass: HomeAssistant, source: str, role: str
    ) -> PriceData:
        """All-in prices, bare market prices (published, then forecast) or
        export prices (the sell table after net metering, see the module)."""
        forecast = hass.states.get(_entity(hass, source, FORECAST_SUFFIX) or "")
        unit = forecast.attributes.get(ATTR_UNIT_OF_MEASUREMENT) if forecast else None
        if role in (ROLE_MARKET, ROLE_EXPORT):
            market = hass.states.get(_entity(hass, source, MARKET_SUFFIX) or "")
            points = merge_price_forecasts(
                [
                    parse_price_forecast(market),
                    parse_price_forecast(forecast, MARKET_ATTRIBUTES),
                ]
            )
            if role == ROLE_EXPORT:
                export = hass.states.get(_entity(hass, source, EXPORT_SUFFIX) or "")
                previous = export_prices(export, forecast)
                if previous is None:
                    previous = _minus_fee(points, purchase_fee(market))
                table_id = _entity(hass, source, SELL_TABLE_SUFFIX)
                table = hass.states.get(table_id or "")
                combined = with_sell_table(sell_table_rows(table), previous)
                if combined is None:
                    # Only an older DynTarNL lacks the table; while HA starts
                    # the table exists without a state yet (read again when it
                    # comes, see watch()).
                    if table_id is None:
                        self._warn_previous(source, previous)
                    return PriceData(previous, unit)
                if unit is None and table is not None:
                    unit = table.attributes.get("unit")
                return PriceData(combined, unit)
            return PriceData(_without_vat(points, vat_percentage(market)), unit)
        return PriceData(parse_price_forecast(forecast, ("prices",)), unit)

    def _warn_previous(self, source: str, points: list[PricePoint]) -> None:
        """Once per source: export prices from 2027 without a sell table."""
        if source in _WARNED or not any(p.end > NETTING_ENDS for p in points):
            return
        _WARNED.add(source)
        _LOGGER.warning(
            "DynTarNL has no sell table (update DynTarNL to 1.3.0 or later): "
            "export prices from 2027 are calculated the old way (market incl. "
            "VAT minus the purchase fee) and are too high without net metering"
        )

    def watch(self, hass: HomeAssistant, source: str) -> list[str]:
        """New prices arrive as attribute updates of these sensors."""
        return [
            e
            for e in (
                _entity(hass, source, FORECAST_SUFFIX),
                _entity(hass, source, MARKET_SUFFIX),
                _entity(hass, source, EXPORT_SUFFIX),
                _entity(hass, source, SELL_TABLE_SUFFIX),
            )
            if e
        ]


def purchase_fee(state) -> float:
    """The supplier's purchase fee per kWh (0 when unknown or nonsense)."""
    try:
        fee = float(state.attributes.get("purchase_fee")) if state else 0.0
    except (TypeError, ValueError):
        return 0.0
    return fee if 0.0 <= fee < 1.0 else 0.0


def vat_percentage(state) -> float:
    """The VAT DynTarNL adds to the market price (``DEFAULT_VAT`` when unknown
    or nonsense)."""
    try:
        vat = float(state.attributes.get("vat_percentage")) if state else None
    except (TypeError, ValueError):
        vat = None
    return vat if vat is not None and 0.0 <= vat < 100.0 else DEFAULT_VAT


def _without_vat(points: list[PricePoint], vat: float) -> list[PricePoint]:
    return [replace(p, price=round(p.price / (1 + vat / 100), 6)) for p in points]


def _minus_fee(points: list[PricePoint], fee: float) -> list[PricePoint]:
    return [replace(p, price=round(p.price - fee, 5)) for p in points]


def export_prices(export, forecast) -> list[PricePoint] | None:
    """The export prices of DynTarNL >= 1.2.0: the published ones (attribute
    ``prices`` of the export price sensor), then the forecast ones
    (``forecast_export``) after the last published hour. Negative prices are
    kept (exporting costs money then). ``None`` when the export sensor has no
    ``prices`` (an older DynTarNL, or no data yet): calculate it instead."""
    if export is None or not export.attributes.get("prices"):
        return None
    published = parse_price_forecast(export, ("prices",))
    if not published:
        return None
    last = published[-1].end
    predicted = [
        replace(p, estimated=True)
        for p in parse_price_forecast(forecast, ("forecast_export",))
        if p.start >= last
    ]
    return merge_price_forecasts([published, predicted])


@dataclass(frozen=True, slots=True)
class SellRow:
    """One row of DynTarNL's sell table."""

    start: datetime
    end: datetime
    price: float | None  # None: no price for this slot
    estimated: bool
    netting: bool  # sell price = import price (net metering)


def sell_table_rows(state) -> list[SellRow]:
    """The rows of DynTarNL's sell table (empty when it is missing or not
    understood). Columns are looked up by name in ``fields``."""
    if state is None:
        return []
    attrs = state.attributes
    fields, rows = attrs.get("fields"), attrs.get("rows")
    start = parse_float(attrs.get("start"))
    step = parse_float(attrs.get("resolution_min"))
    if (
        not isinstance(fields, list)
        or "price" not in fields
        or not isinstance(rows, list)
        or start is None
        or step is None
        or not 0 < step <= 24 * 60
    ):
        return []
    column = {name: i for i, name in enumerate(fields)}

    def cell(row: list, name: str):
        i = column.get(name)
        return row[i] if i is not None and i < len(row) else None

    try:
        first = dt_util.utc_from_timestamp(start)
    except (OverflowError, OSError, ValueError):
        return []
    length = timedelta(minutes=step)
    out = []
    for i, row in enumerate(rows):
        if not isinstance(row, list):
            continue
        begin = first + i * length
        price = parse_float(cell(row, "price"))
        tax = parse_float(cell(row, "tax_ex"))
        src = cell(row, "src")
        out.append(
            SellRow(
                begin,
                begin + length,
                price,
                isinstance(src, str) and src.startswith("f:"),
                # Without a tax column: by the date net metering ends.
                tax > 0 if tax is not None else begin < NETTING_ENDS,
            )
        )
    return out


def with_sell_table(
    rows: list[SellRow], previous: list[PricePoint]
) -> list[PricePoint] | None:
    """Export prices: ``previous`` (the route before the sell table) while
    net metering lasts, the sell table from its first row without it.

    Net metering ends at the first row with a price and no energy tax; when
    the table has no such row yet, at ``NETTING_ENDS``. Rows without a price
    after that stay gaps. ``None`` when the table has no row with a price:
    use ``previous`` as before.
    """
    if not any(r.price is not None for r in rows):
        return None
    ends = next(
        (r.start for r in rows if r.price is not None and not r.netting),
        NETTING_ENDS,
    )
    before = [replace(p, end=min(p.end, ends)) for p in previous if p.start < ends]
    after = [
        PricePoint(r.start, r.end, round(r.price, 5), r.estimated)
        for r in rows
        if r.start >= ends and r.price is not None and not r.netting
    ]
    return before + after
