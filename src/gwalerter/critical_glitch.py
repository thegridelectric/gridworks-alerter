"""The scada's own Critical glitch, relayed to a person once.

A glitch is a notification, not a condition: it has no end a person can
wait for, so it opens no alert, is broadcast as no `gw.alert`, and the
person who reads the page closes it in the alert manager. A Critical
glitch from a tracked house's scada is recorded as a relay the tap pages
once; a second Critical with the same house and summary inside the
dedupe window records nothing. Warning glitches do not page.
"""

from __future__ import annotations

import uuid

from gwalerter.sema.enums import LogLevel
from gwalerter.sema.property_format import LeftRightDot, UTCMilliseconds
from gwalerter.sema.types import Glitch
from gwalerter.store import GlitchRelay, Store


class CriticalGlitchRule:
    def __init__(self, store: Store, *, dedupe_ms: int) -> None:
        self.store = store
        self.dedupe_ms = dedupe_ms

    def on_glitch(
        self, glitch: Glitch, *, received_ms: UTCMilliseconds
    ) -> GlitchRelay | None:
        """One glitch as it arrives. Returns the relay recorded, or None
        for a glitch below Critical, from an untracked scada, or repeating
        a relay recorded inside the dedupe window."""
        if glitch.type is not LogLevel.Critical:
            return None
        house = self.store.tracked_house_of(glitch.from_g_node_alias)
        if house is None:
            return None
        summary = self.summary(glitch, house.alias)
        latest_ms = self.store.latest_relay_ms(house.alias, summary)
        if latest_ms is not None and received_ms - latest_ms < self.dedupe_ms:
            return None
        relay = GlitchRelay(
            alert_id=str(uuid.uuid4()),
            about_g_node_alias=house.alias,
            summary=summary,
            relayed_ms=received_ms,
            handled_ms=None,
        )
        self.store.record_relay(relay, dedupe_ms=self.dedupe_ms)
        return relay

    @staticmethod
    def summary(glitch: Glitch, house_alias: LeftRightDot) -> str:
        return f"{glitch.summary} [{glitch.node}] ({house_alias})"
