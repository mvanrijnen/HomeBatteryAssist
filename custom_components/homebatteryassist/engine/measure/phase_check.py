"""A repair issue for a battery on one phase whose phase is not set.

A one-phase battery (e.g. a Marstek Venus) set to *all phases* counts for only
a third of its power on the phase it is really on, so the phase protection
allows too much. The form asks for the phase; this finds the batteries that
were linked before it did.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import TYPE_CHECKING

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from ...const import DOMAIN, PHASE_IDS

if TYPE_CHECKING:
    from .battery_monitor import BatteryConfig

ISSUE_PHASE = "battery_phase_unknown"


@callback
def check_battery_phases(
    hass: HomeAssistant, configs: Iterable[BatteryConfig], phases: int
) -> None:
    """Create (or clear) the issue naming the batteries without a phase."""
    from ..devices.batteries import single_phase_driver  # devices: a lower layer

    names = [
        c.name
        for c in configs
        if phases == 3
        and not c.virtual
        and c.phase not in PHASE_IDS
        and single_phase_driver(c.direct_driver)
    ]
    if not names:
        ir.async_delete_issue(hass, DOMAIN, ISSUE_PHASE)
        return
    ir.async_create_issue(
        hass,
        DOMAIN,
        ISSUE_PHASE,
        is_fixable=False,
        severity=ir.IssueSeverity.WARNING,
        translation_key=ISSUE_PHASE,
        translation_placeholders={"batteries": ", ".join(names)},
    )
