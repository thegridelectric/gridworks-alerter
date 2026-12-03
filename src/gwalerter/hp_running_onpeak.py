"""The heat pump drawing power inside an on-peak window, as an
`HpRunningOnpeak` alert.

The window comes from the tariff the house's layout states, so a holiday
is read as the tariff says (a weekday holiday has no on-peak) and no hour
list lives here. The heat pump's power is the latest reading of each of
its power channels named in the layout; a monobloc names the outdoor unit
alone. The alert raises when the latest reading inside the window, past
the grace at its start, is at or above the on threshold, and resolves when
the latest reading is below it or the window ends. One alert is open per
house at a time; a house whose layout states no tariff, or no heat pump
power channel, is left alone.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

from gwalerter import tou_schedule
from gwalerter.records import resolved_of
from gwalerter.sema.enums import (
    AlertCategory,
    AlertState,
    HouseAlertKind,
    SpaceheatTelemetryName,
    TouPeriod,
)
from gwalerter.sema.property_format import LeftRightDot, UTCMilliseconds
from gwalerter.sema.types import Alert, ChannelReadings, LayoutLite
from gwalerter.store import Reading, Store, parent_alias

# The heat pump's power channels, by the names every layout gives them.
HP_POWER_CHANNELS = ("hp-odu-pwr", "hp-idu-pwr")
SCADA_SUFFIX = ".scada"


def ms_of(at: datetime) -> UTCMilliseconds:
    return int(at.timestamp() * 1000)


class HpRunningOnpeakRule:
    def __init__(
        self, store: Store, *, src: LeftRightDot, hp_on_w: int, grace_ms: int
    ) -> None:
        self.store = store
        self.src = src
        self.hp_on_w = hp_on_w
        self.grace_ms = grace_ms

    def evaluate(self, now_ms: UTCMilliseconds) -> list[Alert]:
        """One tick over every tracked house."""
        records: list[Alert] = []
        for house in self.store.tracked_houses():
            records.extend(self.evaluate_house(house.alias, now_ms))
        return records

    def evaluate_house(
        self, house_alias: LeftRightDot, now_ms: UTCMilliseconds
    ) -> list[Alert]:
        scada_alias = parent_alias(house_alias) + SCADA_SUFFIX
        layout = self.store.layout(scada_alias)
        if not isinstance(layout, LayoutLite):
            return []
        channels = [
            c.name
            for c in layout.data_channels
            if c.name in HP_POWER_CHANNELS
            and c.telemetry_name is SpaceheatTelemetryName.PowerW
        ]
        if not channels:
            return []
        open_alert = self.open_hp_onpeak(house_alias)
        window = tou_schedule.window_at(
            layout.tariff, datetime.fromtimestamp(now_ms / 1000, UTC), TouPeriod.OnPeak
        )
        if window is None:
            if open_alert is None:
                return []
            return [
                self.resolve(
                    open_alert, now_ms, f"on-peak window ended ({house_alias})"
                )
            ]
        since_ms = ms_of(window.start) + self.grace_ms
        latest: list[Reading] = []
        for channel in channels:
            readings = self.store.readings_since(scada_alias, channel, since_ms)
            if readings:
                latest.append(readings[-1])
        if not latest:
            return []
        on = [r for r in latest if r.value >= self.hp_on_w]
        if on and open_alert is None:
            return [self.raise_alert(house_alias, layout, on, now_ms)]
        if not on and open_alert is not None:
            read_ms = max(r.read_ms for r in latest)
            return [
                self.resolve(
                    open_alert,
                    now_ms,
                    f"heat pump off at {self.local_hh_mm(layout, read_ms)} ({house_alias})",
                )
            ]
        return []

    def raise_alert(
        self,
        house_alias: LeftRightDot,
        layout: LayoutLite,
        on: list[Reading],
        now_ms: UTCMilliseconds,
    ) -> Alert:
        kw = sum(r.value for r in on) / 1000
        read_ms = max(r.read_ms for r in on)
        alert = Alert(
            src=self.src,
            category=AlertCategory.House,
            kind=HouseAlertKind.HpRunningOnpeak,
            state=AlertState.Firing,
            about_g_node_alias=house_alias,
            alert_id=str(uuid.uuid4()),
            raised_ms=now_ms,
            summary=(
                f"heat pump at {kw:.1f} kW on-peak at "
                f"{self.local_hh_mm(layout, read_ms)} ({house_alias})"
            ),
            evidence=[
                ChannelReadings(
                    channel_name=r.channel,
                    value_list=[r.value],
                    scada_read_time_unix_ms_list=[r.read_ms],
                )
                for r in on
            ],
        )
        self.store.raise_alert(alert)
        return alert

    def resolve(
        self, open_alert: Alert, now_ms: UTCMilliseconds, summary: str
    ) -> Alert:
        resolved = resolved_of(open_alert, resolved_ms=now_ms, summary=summary)
        self.store.clear_alert(resolved)
        return resolved

    @staticmethod
    def local_hh_mm(layout: LayoutLite, read_ms: UTCMilliseconds) -> str:
        at = datetime.fromtimestamp(read_ms / 1000, UTC)
        return tou_schedule.in_tariff_zone(layout.tariff, at).strftime("%H:%M")

    def open_hp_onpeak(self, house_alias: LeftRightDot) -> Alert | None:
        return self.store.open_alert(
            AlertCategory.House,
            HouseAlertKind.HpRunningOnpeak,
            about_g_node_alias=house_alias,
        )
