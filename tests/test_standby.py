"""A battery's own standby use: learned while idle, counted by the plans."""

from datetime import datetime, timedelta
from types import SimpleNamespace

from homeassistant.util import dt as dt_util

from custom_components.homebatteryassist.engine.explain.messages import render
from custom_components.homebatteryassist.engine.explain.plan_phases import (
    current_and_next,
)
from custom_components.homebatteryassist.engine.forecast.consumption_forecast import (
    ForecastSlot,
)
from custom_components.homebatteryassist.engine.measure import standby
from custom_components.homebatteryassist.engine.planning.battery_plan import (
    MODE_ARBITRAGE,
    MODE_NOM,
    plan_batteries,
)
from custom_components.homebatteryassist.engine.sources.prices.price_points import (
    PricePoint,
)

T0 = datetime(2026, 12, 11, 0, 0, tzinfo=dt_util.UTC)
H = timedelta(hours=1)
CAPACITY = 5.12  # kWh: 1 % = 51.2 Wh


def _battery(soc: float, standby_w: float = 0.0):
    config = SimpleNamespace(
        capacity_kwh=CAPACITY,
        min_soc=12.0,
        max_soc=100.0,
        max_charge_w=2500.0,
        max_discharge_w=2500.0,
        efficiency=0.81,
    )
    return SimpleNamespace(soc=soc, config=config, standby_w=standby_w)


def _slots(hours: int) -> list[ForecastSlot]:
    return [
        ForecastSlot(T0 + i * H, T0 + (i + 1) * H, 500.0, 500.0, "hour")
        for i in range(hours)
    ]


def _prices(values: list[float]) -> list[PricePoint]:
    return [PricePoint(T0 + i * H, T0 + (i + 1) * H, p) for i, p in enumerate(values)]


def test_learns_from_steps_while_idle() -> None:
    """From one step down to the next while idle; the first step after being
    active only starts it (the state of charge settles), a step up starts
    again."""
    state: dict = {}
    t = T0
    standby.learn(state, t, 13.0, 500.0, CAPACITY)  # charging
    standby.learn(state, t + timedelta(minutes=5), 13.0, 0.0, CAPACITY)
    # Settling right after charging: no start yet.
    standby.learn(state, t + timedelta(minutes=12), 12.0, 0.0, CAPACITY)
    assert "anchor" not in state
    standby.learn(state, t + 9 * H, 11.0, 0.0, CAPACITY)  # start
    standby.learn(state, t + 17 * H, 10.0, 0.0, CAPACITY)  # 1 % in 8 h
    assert standby.standby_w(state) is None  # one sample is not enough
    standby.learn(state, t + 25 * H, 9.0, 0.0, CAPACITY)  # again 8 h
    assert standby.standby_w(state) == 6.4  # 51.2 Wh / 8 h
    # A step up while idle (jitter) starts again: no sample from it.
    standby.learn(state, t + 26 * H, 10.0, 0.0, CAPACITY)
    standby.learn(state, t + 27 * H, 9.0, 0.0, CAPACITY)
    standby.learn(state, t + 28 * H, 8.0, 0.0, CAPACITY)  # 1 % in 1 h: 51 W
    assert len(state["samples"]) == 2  # more than MAX_W: not standby use


def test_modes_are_pooled_over_time() -> None:
    """The use comes in modes (live 2026-12-15: a battery keeping itself
    warm for an evening): the energy over the time of all samples, not the
    median, which landed between the modes (17 W for an average of 9 W).
    Samples stored before their energy was kept count as one step each."""
    live = [6.86, 6.83, 27.24, 27.2, 27.0, 27.0, 27.75, 3.11, 7.03, 7.03]
    state = {"samples": [[T0.isoformat(), w] for w in live]}
    assert standby.standby_w(state) == 9.2
    # With the energy kept: two steps over 16 h and one over 1 h.
    state = {"samples": [[T0.isoformat(), 6.4, 102.4], [T0.isoformat(), 51.2, 51.2]]}
    assert standby.standby_w(state) == round(153.6 / 17, 1)


def test_active_battery_teaches_nothing() -> None:
    state: dict = {}
    standby.learn(state, T0, 50.0, -800.0, CAPACITY)
    standby.learn(state, T0 + H, 40.0, -800.0, CAPACITY)
    standby.learn(state, T0 + 2 * H, 30.0, -800.0, CAPACITY)
    assert standby.standby_w(state) is None
    assert "samples" not in state


def test_nom_tops_up_before_the_guard() -> None:
    """Zero on the meter: the plan lets an idle battery at its minimum drift
    down by its standby use and tops it up (final check) before the live
    guard would (1 % under the minimum)."""
    plan = plan_batteries(
        [_battery(12.0, standby_w=6.0)],
        _slots(24),
        {},
        _prices([0.30] * 24),
        mode=MODE_NOM,
    )
    charged = [s for s in plan.slots if s.power_w > 0]
    assert charged
    assert min(s.soc for s in plan.slots) >= 12.0 - 0.75 - 0.01
    # Without standby use the plan keeps it where it is.
    still = plan_batteries(
        [_battery(12.0)], _slots(24), {}, _prices([0.30] * 24), mode=MODE_NOM
    )
    assert all(s.power_w == 0 for s in still.slots)
    assert still.slots[-1].soc == 12.0


def test_arbitrage_tops_up_at_the_cheapest_moment() -> None:
    """Arbitrage plans the top-up for the standby use at the cheapest hour
    before the battery drifts under its minimum, not when it gets there."""
    prices = [0.30] * 24
    prices[2] = 0.26  # cheapest; too dear for a cycle (0.26 / 0.81 > 0.30)
    plan = plan_batteries(
        [_battery(12.0, standby_w=6.0)],
        _slots(24),
        {},
        _prices(prices),
        mode=MODE_ARBITRAGE,
    )
    assert plan.slots[2].power_w > 0
    assert all(s.power_w >= 0 for s in plan.slots)  # no cycle
    assert min(s.soc for s in plan.slots) >= 12.0 - 0.75 - 0.01
    # Without standby use: nothing.
    still = plan_batteries(
        [_battery(12.0)], _slots(24), {}, _prices(prices), mode=MODE_ARBITRAGE
    )
    assert all(s.power_w == 0 for s in still.slots)


def test_top_up_is_explained() -> None:
    plan = plan_batteries(
        [_battery(12.0, standby_w=6.0)],
        [
            ForecastSlot(T0 + i * H / 4, T0 + (i + 1) * H / 4, 500.0, 500.0, "q")
            for i in range(96)
        ],
        {},
        [PricePoint(T0 + i * H / 4, T0 + (i + 1) * H / 4, 0.30) for i in range(96)],
        mode=MODE_NOM,
    )
    phase = next(
        p
        for p in current_and_next(plan.slots, "charge_grid", T0, MODE_NOM, 12.0, "nl")
        if p is not None
    )
    assert phase.reason.startswith("bijladen tot de minimale vulling")


def test_explanations_under_control() -> None:
    """A battery HomeBatteryAssist steers does not "follow its own control";
    a top-up to its minimum is told as such."""
    for lang in ("nl", "en"):
        text = render(
            lang,
            "battery_charging",
            {
                "name": "Venus",
                "since": "08:35",
                "extra": "@src_grid",
                "until": "@until_none",
                "time": "",
                "plan": "@plan_guard",
                "reason": "",
            },
        )
        assert "advi" not in text
        assert ("minimale vulling" if lang == "nl" else "minimum charge") in text
        text = render(
            lang,
            "battery_charging",
            {
                "name": "Venus",
                "since": "08:35",
                "extra": "@src_grid",
                "until": "@until_none",
                "time": "",
                "plan": "@cplan_idle",
                "reason": "",
            },
        )
        assert "advi" not in text and "HomeBatteryAssist" in text
