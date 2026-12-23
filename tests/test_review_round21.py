"""Review round 21: Look back with missing slots and quick clicks, and texts
that know whether HomeBatteryAssist controls the battery."""

from __future__ import annotations

import json
import shutil
import subprocess
from datetime import date, timedelta
from pathlib import Path

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr

import custom_components.homebatteryassist as package
from custom_components.homebatteryassist.const import DOMAIN
from custom_components.homebatteryassist.output.day_review import (
    day_bounds,
    day_review,
    slot_minutes,
)

from .test_direct_link import FakeVenus
from .test_direct_link import venus as venus_fixture
from .test_review_round17 import _entry

venus = venus_fixture  # the fixture, by its name for the tests below

DAY = date(2026, 11, 23)
PANEL = Path(package.__file__).parent / "frontend" / "panel.js"


def _records(steps: list[tuple[int, int]]) -> list[dict]:
    """History records of 1000 W from (minute of the day, length)."""
    start, _ = day_bounds(DAY)
    return [
        {
            "start": (start + timedelta(minutes=at)).isoformat(),
            "minutes": length,
            "coverage": 1.0,
            "avg_w": 1000.0,
        }
        for at, length in steps
    ]


def _review(records: list[dict], history: list[dict] | None = None) -> dict:
    results = {
        "consumption": [
            {"start": r["start"], "actual": 1000.0, "pred": {"6-24h": 1000.0}}
            for r in records
        ]
    }
    return day_review(
        records if history is None else history, results, [], "pv@x", DAY, "ahead"
    )


def test_missing_first_slots_do_not_stretch_the_day(hass: HomeAssistant) -> None:
    """Without the slots of 00:15 and 00:30: 23.5 kWh, not 70.5."""
    quarter = _records([(m, 15) for m in range(0, 1440, 15) if m not in (15, 30)])
    assert _review(quarter)["house_vs"] == (23.5, 23.5)
    # The same without history records: from the shortest step.
    assert _review(quarter, [])["house_vs"] == (23.5, 23.5)


def test_every_slot_has_its_own_length(hass: HomeAssistant) -> None:
    """The interval was changed that day: 12 h of 15 min, 12 h of 5 min."""
    records = _records(
        [(m, 15) for m in range(0, 720, 15)] + [(m, 5) for m in range(720, 1440, 5)]
    )
    review = _review(records)
    assert review["house_vs"] == (24.0, 24.0)
    assert review["measured"][0][6] == 15 and review["measured"][-1][6] == 5
    assert review["house_forecast"][0][3] == 15
    assert review["house_forecast"][-1][3] == 5


def test_slot_length_of_a_few_rows() -> None:
    assert slot_minutes([], [[0, 1.0, 1.0]]) == [15.0]
    # Two slots far apart: never longer than an hour.
    assert slot_minutes([], [[0], [3 * 3600_000]]) == [60.0, 60.0]


def test_solar_is_per_hour_also_with_a_gap(hass: HomeAssistant) -> None:
    hours = _records([(600, 60), (780, 60)])
    results = {
        "pv": [
            {"start": r["start"], "actual": 900.0, "pred": {"6-24h": 1000.0}}
            for r in hours
        ]
    }
    review = day_review([], results, [], "pv@x", DAY, "ahead")
    assert review["pv_vs"] == (2.0, 1.8)


@pytest.mark.parametrize(
    ("controlled", "language", "model"),
    [
        (True, "en", "controlled by HomeBatteryAssist"),
        (True, "nl", "aangestuurd door HomeBatteryAssist"),
        (False, "en", "read-only"),
        (False, "nl", "alleen lezen"),
    ],
)
async def test_device_says_who_controls_the_battery(
    hass: HomeAssistant, venus: FakeVenus, controlled: bool, language: str, model: str
) -> None:
    hass.config.language = language
    entry = await _entry(hass, "l1")
    if not controlled:
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "control_enabled": False}
        )
        await hass.async_block_till_done()
    (battery_id,) = entry.subentries
    device = next(
        d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, battery_id) in d.identifiers
    )
    assert f"({model})" in (device.model or "")


# The panel's own code, run by Node with a minimal browser around it.
PANEL_TEST = """
globalThis.HTMLElement = class {};
let Panel;
globalThis.customElements = { get: () => undefined, define: (_n, c) => { Panel = c; } };
globalThis.window = globalThis;
const source = require("fs").readFileSync(process.argv[2], "utf8");
(0, eval)(source.replaceAll("import.meta.url", '"http://localhost/panel.js"'));
const panel = () => Object.create(Panel.prototype);
(async () => {
  const out = {};
  // Two quick clicks; the answer of the first day comes last.
  const p = panel();
  const waiting = {};
  p._render = () => {};
  p._hass = { callWS: (m) => new Promise((ok) => { waiting[m.day + m.lead] = () => ok({ day: m.day, lead: m.lead }); }) };
  p._review = { day: "2026-11-23", lead: "ahead" };
  const first = p._loadReview();
  p._review.day = "2026-11-22";
  const second = p._loadReview();
  p._review.lead = "late";
  const third = p._loadReview();
  out.asked = Object.keys(waiting);
  waiting["2026-11-22late"]();
  await third;
  waiting["2026-11-22ahead"]();
  waiting["2026-11-23ahead"]();
  await Promise.all([first, second]);
  out.shown = p._review.data;
  // The note beside the plan.
  const t = { batteryNote: "advice", batteryNoteControl: "controls {names}" };
  const note = (control) => { const q = panel(); q._status = { control }; return q._batteryNote(t); };
  out.notes = [
    note(null),
    note({ batteries: [{ name: "A$&", held: null }, { name: "B", held: "test" }] }),
    note({ batteries: [{ name: "B", held: "meter" }] }),
  ];
  console.log(JSON.stringify(out));
})();
"""


@pytest.mark.skipif(shutil.which("node") is None, reason="needs Node.js")
def test_panel_quick_clicks_and_control_note(tmp_path: Path) -> None:
    script = tmp_path / "panel_test.cjs"
    script.write_text(PANEL_TEST, encoding="utf-8")
    done = subprocess.run(
        ["node", str(script), str(PANEL)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    out = json.loads(done.stdout)
    assert out["asked"] == ["2026-11-23ahead", "2026-11-22ahead", "2026-11-22late"]
    assert out["shown"] == {"day": "2026-11-22", "lead": "late"}
    assert out["notes"] == ["advice", "controls A$&", "advice"]
