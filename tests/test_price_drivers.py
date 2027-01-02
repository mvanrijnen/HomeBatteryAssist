"""Tests for the price drivers."""

import logging
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.homebatteryassist.engine.sources.prices import (
    DRIVERS,
    ROLE_EXPORT,
    ROLE_IMPORT,
    ROLE_MARKET,
    find_sources,
    split_key,
)
from custom_components.homebatteryassist.engine.sources.prices import (
    dyntarnl as dyntarnl_module,
)
from custom_components.homebatteryassist.engine.sources.prices.ha_price_actions import (
    EnergyZeroDriver,
    points_from,
)
from custom_components.homebatteryassist.engine.sources.prices.template import (
    TemplatePriceDriver,
)


def test_template_is_not_offered() -> None:
    """The template is a code example only."""
    assert not any(isinstance(d, TemplatePriceDriver) for d in DRIVERS)
    assert len({d.key for d in DRIVERS}) == len(DRIVERS)


def test_points_from() -> None:
    hour = dt_util.utcnow().replace(minute=0, second=0, microsecond=0)
    points = points_from(
        [
            ((hour + timedelta(hours=1)).isoformat(), None, 200.0),
            (hour.isoformat(), None, 100.0),
        ],
        1 / 1000,
    )
    assert [(p.start, p.end, p.price) for p in points] == [
        (hour, hour + timedelta(hours=1), 0.1),
        (hour + timedelta(hours=1), hour + timedelta(hours=2), 0.2),
    ]


async def test_dyntarnl_driver(hass: HomeAssistant) -> None:
    """All-in, bare market (published + forecast) and export prices."""
    entry = MockConfigEntry(domain="dyntarnl", title="Essent")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    ms = int(dt_util.start_of_local_day().timestamp() * 1000)
    hour = 3600_000
    for suffix, object_id, attrs in (
        (
            "_electricity_forecast_total_avg_24h",
            "forecast",
            {
                "prices": [[ms + i * hour, 0.30 + i / 100, "p"] for i in range(48)]
                + [[ms + 48 * hour, 0.40, "f"]],
                "forecast_market": [[ms + 48 * hour, 0.20]],
            },
        ),
        (
            "_electricity_market_market_current",
            "market",
            {
                "prices": [[ms + i * hour, 0.10] for i in range(48)],
                "purchase_fee": 0.025,
                "vat_percentage": 25,
            },
        ),
    ):
        registry.async_get_or_create(
            "sensor",
            "dyntarnl",
            f"x{suffix}",
            config_entry=entry,
            suggested_object_id=object_id,
        )
        hass.states.async_set(
            f"sensor.{object_id}", "0.3", {"unit_of_measurement": "€/kWh", **attrs}
        )
    (source,) = [s for s in find_sources(hass) if s.driver == "dyntarnl"]
    assert source.roles == {ROLE_IMPORT, ROLE_MARKET, ROLE_EXPORT}
    driver, source_id = split_key(source.key)
    data = await driver.async_read(hass, source_id, ROLE_IMPORT)
    assert len(data.points) == 49 and data.points[-1].estimated
    assert data.unit == "€/kWh"
    # Market: without DynTarNL's VAT (25 % here), as the other drivers give it.
    market = await driver.async_read(hass, source_id, ROLE_MARKET)
    assert [p.price for p in market.points[-2:]] == [0.08, 0.16]
    assert dyntarnl_module.vat_percentage(None) == 21.0
    # Export (previous route): the market price incl. VAT minus the purchase fee.
    export = await driver.async_read(hass, source_id, ROLE_EXPORT)
    assert [p.price for p in export.points[-2:]] == [0.075, 0.175]
    assert set(driver.watch(hass, source_id)) == {"sensor.forecast", "sensor.market"}


async def test_dyntarnl_export_series(hass: HomeAssistant) -> None:
    """DynTarNL >= 1.2.0: published export prices, then forecast_export after
    the last published hour; negative prices kept; older versions (no
    ``prices`` on the export sensor) fall back to market minus the fee."""
    entry = MockConfigEntry(domain="dyntarnl", title="Essent")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    ms = int(dt_util.start_of_local_day().timestamp() * 1000)
    hour = 3600_000
    states = {
        "_electricity_forecast_total_avg_24h": (
            "forecast",
            {
                "prices": [[ms + i * hour, 0.30, "p"] for i in range(4)],
                # overlaps the last published hour, then a gap, then more
                "forecast_export": [
                    [ms + 3 * hour, 0.99],
                    [ms + 4 * hour, 0.05],
                    [ms + 6 * hour, 0.07],
                ],
            },
        ),
        "_electricity_market_market_current": (
            "market",
            {
                "prices": [[ms + i * hour, 0.10] for i in range(4)],
                "purchase_fee": 0.025,
            },
        ),
        "_electricity_feedin_compensation_now": (
            "export",
            {
                "prices": [
                    [ms, 0.075],
                    [ms + hour, -0.04],
                    [ms + 2 * hour, 0.075],
                    [ms + 3 * hour, 0.075],
                ]
            },
        ),
    }
    for suffix, (object_id, attrs) in states.items():
        registry.async_get_or_create(
            "sensor",
            "dyntarnl",
            f"x{suffix}",
            config_entry=entry,
            suggested_object_id=object_id,
        )
        hass.states.async_set(
            f"sensor.{object_id}", "0.1", {"unit_of_measurement": "€/kWh", **attrs}
        )
    (source,) = [s for s in find_sources(hass) if s.driver == "dyntarnl"]
    driver, source_id = split_key(source.key)
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [p.price for p in export] == [0.075, -0.04, 0.075, 0.075, 0.05, 0.07]
    assert [p.estimated for p in export] == [False] * 4 + [True] * 2
    assert "sensor.export" in driver.watch(hass, source_id)

    # Empty forecast_export: only the published series.
    attrs = dict(hass.states.get("sensor.forecast").attributes, forecast_export=[])
    hass.states.async_set("sensor.forecast", "0.1", attrs)
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [p.price for p in export] == [0.075, -0.04, 0.075, 0.075]

    # Older DynTarNL / no data: no prices on the export sensor -> calculated.
    for state in ("0.1", "unknown"):
        hass.states.async_set("sensor.export", state, {})
        export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
        assert [p.price for p in export] == [0.075] * 4


AMSTERDAM = ZoneInfo("Europe/Amsterdam")
SELL_FIELDS = [
    "price",
    "market_ex",
    "energy_ex",
    "fee_ex",
    "costs_ex",
    "tax_ex",
    "vat",
    "spread",
    "src",
]


def _sell_row(price, tax_ex: float, src: str) -> list:
    return [price, None, None, None, None, tax_ex, None, None, src]


def _dyntarnl_states(hass: HomeAssistant, states: dict) -> tuple:
    """DynTarNL entities by unique id suffix -> (object id, attributes)."""
    entry = MockConfigEntry(domain="dyntarnl", title="Supplier")
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    for suffix, (object_id, attrs) in states.items():
        registry.async_get_or_create(
            "sensor",
            "dyntarnl",
            f"x{suffix}",
            config_entry=entry,
            suggested_object_id=object_id,
        )
        hass.states.async_set(
            f"sensor.{object_id}", "0.1", {"unit_of_measurement": "€/kWh", **attrs}
        )
    (source,) = [s for s in find_sources(hass) if s.driver == "dyntarnl"]
    return split_key(source.key)


def _hourly(start: datetime, prices: list[float]) -> list:
    ms = int(start.timestamp() * 1000)
    return [[ms + i * 3600_000, price] for i, price in enumerate(prices)]


async def test_dyntarnl_sell_table_over_new_year(hass: HomeAssistant) -> None:
    """Net metering rows (tax_ex > 0) keep the previous route; from the first
    row without it only the sell table counts: published and forecast,
    negative kept, a slot without a price stays a gap (not the old price)."""
    first = datetime(2026, 12, 31, 22, tzinfo=AMSTERDAM)
    new_year = datetime(2027, 1, 1, tzinfo=AMSTERDAM)
    # Previous route: market incl. VAT minus the purchase fee, 6 hours.
    previous = [0.1061, 0.0093, 0.1061, 0.0093, 0.20, 0.20]
    # Sales fee 0.02165: bare market 0.10 -> 0.07835, 0.02 -> -0.00165.
    rows = [
        _sell_row(0.30, 0.1, "p:supplier"),  # net metering: = import price
        _sell_row(0.25, 0.1, "p:supplier"),
        _sell_row(0.07835, 0.0, "p:supplier"),
        _sell_row(-0.00165, 0.0, "p:supplier"),
        _sell_row(None, None, None),  # no price
        _sell_row(0.05, 0.0, "f:epex+model"),
    ]
    driver, source_id = _dyntarnl_states(
        hass,
        {
            "_electricity_forecast_total_avg_24h": ("forecast", {"prices": []}),
            "_electricity_market_market_current": ("market", {"prices": []}),
            "_electricity_feedin_compensation_now": (
                "export",
                {"prices": _hourly(first, previous)},
            ),
            "_electricity_sell_table": (
                "sell_table",
                {
                    "unit": "€/kWh",
                    "resolution_min": 60,
                    "start": int(first.timestamp()),
                    "fields": SELL_FIELDS,
                    "rows": rows,
                },
            ),
        },
    )
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [(p.start.astimezone(AMSTERDAM).hour, p.price) for p in export] == [
        (22, 0.1061),
        (23, 0.0093),
        (0, 0.07835),
        (1, -0.00165),
        (3, 0.05),
    ]
    assert export[2].start == new_year
    assert export[1].end == new_year
    assert [p.estimated for p in export] == [False] * 4 + [True]
    assert "sensor.sell_table" in driver.watch(hass, source_id)

    # Only net metering rows yet (before the new year's prices are known):
    # the previous route up to the end of net metering, nothing after it.
    hass.states.async_set(
        "sensor.sell_table",
        "0.1",
        {
            "resolution_min": 60,
            "start": int(first.timestamp()),
            "fields": SELL_FIELDS,
            "rows": rows[:2],
        },
    )
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [p.price for p in export] == [0.1061, 0.0093]

    # A table without any price: the previous route, as without a table.
    hass.states.async_set(
        "sensor.sell_table",
        "unknown",
        {
            "resolution_min": 60,
            "start": int(first.timestamp()),
            "fields": SELL_FIELDS,
            "rows": [_sell_row(None, None, None)] * 3,
        },
    )
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [p.price for p in export] == previous


async def test_dyntarnl_sell_table_quarters(hass: HomeAssistant) -> None:
    """15-minute rows in UTC over the switch to summer time, columns by name
    (another order), no net metering at all: the table only."""
    first = datetime(2027, 3, 28, 1, tzinfo=AMSTERDAM)  # 02:00 does not exist
    fields = ["src", "tax_ex", "price", "market_ex"]
    rows = [["p:x", 0.0, round(0.01 * i, 2), 0.1] for i in range(8)]
    rows[5] = ["f:x", 0.0, -0.03, None]
    driver, source_id = _dyntarnl_states(
        hass,
        {
            "_electricity_forecast_total_avg_24h": ("forecast", {"prices": []}),
            "_electricity_market_market_current": ("market", {"prices": []}),
            "_electricity_sell_table": (
                "sell_table",
                {
                    "resolution_min": 15,
                    "start": int(first.timestamp()),
                    "fields": fields,
                    "rows": rows,
                },
            ),
        },
    )
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert len(export) == 8
    assert all(p.end - p.start == timedelta(minutes=15) for p in export)
    assert [p.start.astimezone(AMSTERDAM).strftime("%H:%M") for p in export] == [
        "01:00",
        "01:15",
        "01:30",
        "01:45",
        "03:00",
        "03:15",
        "03:30",
        "03:45",
    ]
    assert export[5].price == -0.03 and export[5].estimated
    assert sum(p.estimated for p in export) == 1


async def test_dyntarnl_without_sell_table(hass: HomeAssistant, caplog) -> None:
    """An older DynTarNL (no sell table): the previous route as before, with
    one warning when it gives prices from 2027."""
    dyntarnl_module._WARNED.clear()
    first = datetime(2026, 12, 31, 23, tzinfo=AMSTERDAM)
    driver, source_id = _dyntarnl_states(
        hass,
        {
            "_electricity_forecast_total_avg_24h": ("forecast", {"prices": []}),
            "_electricity_market_market_current": ("market", {"prices": []}),
            "_electricity_feedin_compensation_now": (
                "export",
                {"prices": _hourly(first, [0.1061, 0.0093])},
            ),
        },
    )
    with caplog.at_level(logging.WARNING):
        for _ in range(2):
            export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
            assert [p.price for p in export] == [0.1061, 0.0093]
    assert caplog.text.count("no sell table") == 1


async def test_dyntarnl_sell_table_not_there_yet(hass: HomeAssistant, caplog) -> None:
    """While HA starts the sell table exists without a state yet: the previous
    route for now, no warning, and the table as soon as it has rows."""
    dyntarnl_module._WARNED.clear()
    first = datetime(2027, 1, 1, tzinfo=AMSTERDAM)
    driver, source_id = _dyntarnl_states(
        hass,
        {
            "_electricity_forecast_total_avg_24h": ("forecast", {"prices": []}),
            "_electricity_market_market_current": ("market", {"prices": []}),
            "_electricity_feedin_compensation_now": (
                "export",
                {"prices": _hourly(first, [0.1061])},
            ),
            dyntarnl_module.SELL_TABLE_SUFFIX: ("sell_table", {}),
        },
    )
    hass.states.async_remove("sensor.sell_table")
    with caplog.at_level(logging.WARNING):
        export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [p.price for p in export] == [0.1061]
    assert "no sell table" not in caplog.text
    hass.states.async_set(
        "sensor.sell_table",
        "0.05",
        {
            "unit": "€/kWh",
            "resolution_min": 60,
            "start": int(first.timestamp()),
            "fields": SELL_FIELDS,
            "rows": [_sell_row(0.05, 0.0, "p:x")],
        },
    )
    export = (await driver.async_read(hass, source_id, ROLE_EXPORT)).points
    assert [p.price for p in export] == [0.05]


async def test_action_driver(hass: HomeAssistant) -> None:
    """Prices from a core integration's action response (EnergyZero)."""
    entry = MockConfigEntry(domain="energyzero", title="EnergyZero")
    entry.add_to_hass(hass)
    start = dt_util.start_of_local_day()

    async def get_prices(call: ServiceCall):
        assert call.data["config_entry"] == entry.entry_id
        return {
            "prices": [
                {"timestamp": (start + timedelta(hours=i)).isoformat(), "price": 0.2}
                for i in range(48)
            ]
        }

    hass.services.async_register(
        "energyzero",
        "get_energy_prices",
        get_prices,
        supports_response=SupportsResponse.ONLY,
    )
    data = await EnergyZeroDriver().async_read(hass, entry.entry_id, ROLE_IMPORT)
    assert len(data.points) == 48 and data.points[0].price == 0.2


def test_calibrate_forecast_to_real_prices() -> None:
    """A bare forecast is lifted to the level of the real (all-in) prices."""
    from custom_components.homebatteryassist.engine.sources.prices.price_points import (
        PricePoint,
        calibrate,
    )

    start = dt_util.start_of_local_day()
    h = timedelta(hours=1)
    bare = [
        PricePoint(start + i * h, start + (i + 1) * h, 0.05 + i / 100)
        for i in range(30)
    ]
    real = [  # all-in = 1.21 x bare + 0.13 for the first 24 hours
        PricePoint(p.start, p.end, round(1.21 * p.price + 0.13, 5)) for p in bare[:24]
    ]
    result = calibrate(bare, real)
    assert result[29].estimated
    assert abs(result[29].price - (1.21 * bare[29].price + 0.13)) < 0.001


async def test_forecast_only_sources(hass: HomeAssistant) -> None:
    """EpexPredictor is offered for NL, as forecast only."""
    await hass.config.async_update(country="NL")
    sources = [s for s in find_sources(hass) if s.driver == "epexpredictor"]
    assert len(sources) == 1 and sources[0].forecast_only
    await hass.config.async_update(country="FR")
    assert not [s for s in find_sources(hass) if s.driver == "epexpredictor"]


def test_epexpredictor_parse() -> None:
    from custom_components.homebatteryassist.engine.sources.prices.price_forecasts import (
        EpexPredictorDriver,
    )

    data = EpexPredictorDriver().parse(
        {
            "prices": [
                {"startsAt": "2026-11-16T01:15:00+01:00", "total": 0.1218},
                {"startsAt": "2026-11-16T01:30:00+01:00", "total": 0.1189},
            ],
            "knownUntil": "2026-11-17T00:00:00+01:00",
        }
    )
    assert [p.price for p in data.points] == [0.1218, 0.1189]
    assert data.points[0].end == data.points[1].start


async def test_pvpc_and_amber_formats(hass: HomeAssistant) -> None:
    """PVPC hourly attributes and Amber's forecasts list."""
    from homeassistant.core import State

    from custom_components.homebatteryassist.engine.sources.prices.price_points import (
        parse_price_forecast,
    )
    from custom_components.homebatteryassist.engine.sources.prices.regional import (
        pvpc_points,
    )

    points = pvpc_points(
        {"price_00h": 0.10, "price_01h": 0.12, "price_next_day_00h": 0.09, "x": 1}
    )
    assert [p.price for p in points] == [0.10, 0.12, 0.09]
    assert points[2].start - points[0].start == timedelta(days=1)
    start = dt_util.start_of_local_day()
    amber = State(
        "sensor.amber_general_price",
        "0.3",
        {
            "forecasts": [
                {
                    "start_time": start.isoformat(),
                    "end_time": (start + timedelta(minutes=30)).isoformat(),
                    "per_kwh": 0.31,
                }
            ]
        },
    )
    (point,) = parse_price_forecast(amber)
    assert point.price == 0.31 and point.end - point.start == timedelta(minutes=30)
