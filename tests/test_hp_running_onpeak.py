"""The heat-pump-on-peak rule reads the tariff the layout states: power
inside an on-peak window raises once and resolves when the power drops or
the window ends; the grace at the window's start holds; a weekend, a
weekday holiday (Thanksgiving 2026, the hour OPS-726 reported) and a house
whose layout states no tariff or no heat pump power channel never fire; a
monobloc reads the outdoor unit alone."""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from gwalerter import tou_schedule
from gwalerter.hp_running_onpeak import HpRunningOnpeakRule
from gwalerter.sema.codec import default_codec
from gwalerter.sema.enums import AlertCategory, AlertState, HouseAlertKind, TouPeriod
from gwalerter.sema.types import Alert, GNodeForest, LayoutLite, ResidentialTouTariff
from gwalerter.sema.types.old_versions.layout_lite_014 import LayoutLite014
from gwalerter.store import Store
from tests.conftest import (
    FLEET_ROOT,
    forest,
    house_nodes,
    layout_sample,
    report_event,
    sample,
)

HOUSE = f"{FLEET_ROOT}.elm"
TA = f"{HOUSE}.ta"
SCADA = f"{HOUSE}.scada"
BOOT_MS = 1_700_000_000_000
ET = ZoneInfo("America/New_York")
HP_ON_W = 1000
GRACE_MS = 120_000


def et(text: str) -> int:
    """A wall-clock moment in Keene Road's zone, as epoch milliseconds."""
    return int(datetime.fromisoformat(text).replace(tzinfo=ET).timestamp() * 1000)


def node(name: str, actor_class: str, **extra: object) -> dict:
    return {
        "Name": name,
        "ActorClass": actor_class,
        "ShNodeId": str(uuid.uuid4()),
        "TypeName": "spaceheat.node.gt",
        "Version": "303",
        **extra,
    }


def power_channel(name: str, about: str) -> dict:
    return {
        "Name": name,
        "DisplayName": name,
        "AboutNodeName": about,
        "CapturedByNodeName": "power-meter",
        "TelemetryName": "PowerW",
        "Quantity": "Power",
        "TerminalAssetAlias": TA,
        "Id": str(uuid.uuid4()),
        "TypeName": "data.channel.gt",
        "Version": "004",
    }


def elm_layout(*channels: str) -> LayoutLite:
    """The snapshot's 015 sample as elm's layout, with the named heat pump
    power channels."""
    base = layout_sample()
    nodes = [
        *base["ShNodes"],
        node("power-meter", "PowerMeter", ActorHierarchyName="s.power-meter"),
    ]
    nodes += [node(c.removesuffix("-pwr"), "NoActor") for c in channels]
    return default_codec.from_dict(
        {
            **base,
            "FromGNodeAlias": SCADA,
            "ShNodes": nodes,
            "DataChannels": [
                power_channel(c, c.removesuffix("-pwr")) for c in channels
            ],
        },
        expect=LayoutLite,
    )


def tracked_elm(store: Store, *channels: str) -> None:
    store.upsert_forest(
        default_codec.from_dict(
            forest(house_nodes(HOUSE), [FLEET_ROOT], BOOT_MS), expect=GNodeForest
        )
    )
    store.record_layout(elm_layout(*channels), received_ms=BOOT_MS)


def read(store: Store, channel: str, watts: int, read_ms: int) -> None:
    event = report_event(SCADA, HOUSE, read_ms=read_ms)
    readings = event.report.channel_reading_list[0]
    event.report.channel_reading_list[0] = readings.model_copy(
        update={"channel_name": channel, "value_list": [watts]}
    )
    store.record_report(event, received_ms=read_ms)


def rule(store: Store) -> HpRunningOnpeakRule:
    return HpRunningOnpeakRule(
        store, src="d1.alerts", hp_on_w=HP_ON_W, grace_ms=GRACE_MS
    )


def open_alert(store: Store) -> Alert | None:
    return store.open_alert(
        AlertCategory.House, HouseAlertKind.HpRunningOnpeak, about_g_node_alias=TA
    )


WEEKDAY_PEAK = "2026-12-01T08:30:00"  # a Tuesday
THANKSGIVING_PEAK = "2026-11-26T08:30:00"  # the hour OPS-726 reported
SATURDAY_PEAK = "2026-11-28T08:30:00"


def test_power_in_a_weekday_window_raises_once_with_the_readings(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr", "hp-idu-pwr")
    read(store, "hp-odu-pwr", 3200, et(WEEKDAY_PEAK))
    read(store, "hp-idu-pwr", 400, et(WEEKDAY_PEAK))
    r = rule(store)
    (alert,) = r.evaluate(et(WEEKDAY_PEAK) + 1_000)
    assert alert.kind is HouseAlertKind.HpRunningOnpeak
    assert alert.state is AlertState.Firing
    assert alert.about_g_node_alias == TA
    assert alert.summary == f"heat pump at 3.2 kW on-peak at 08:30 ({TA})"
    assert alert.evidence is not None
    assert [e.channel_name for e in alert.evidence] == ["hp-odu-pwr"]
    assert open_alert(store) == alert
    assert r.evaluate(et(WEEKDAY_PEAK) + 60_000) == []


def test_power_dropping_resolves(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    read(store, "hp-odu-pwr", 3200, et(WEEKDAY_PEAK))
    r = rule(store)
    (alert,) = r.evaluate(et(WEEKDAY_PEAK) + 1_000)
    read(store, "hp-odu-pwr", 0, et("2026-12-01T08:45:00"))
    (resolved,) = r.evaluate(et("2026-12-01T08:45:00") + 1_000)
    assert resolved.state is AlertState.Resolved
    assert resolved.alert_id == alert.alert_id
    assert resolved.summary == f"heat pump off at 08:45 ({TA})"
    assert open_alert(store) is None


def test_the_window_ending_resolves(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    read(store, "hp-odu-pwr", 3200, et("2026-12-01T11:50:00"))
    r = rule(store)
    (alert,) = r.evaluate(et("2026-12-01T11:50:00") + 1_000)
    assert r.evaluate(et("2026-12-01T11:59:59")) == []
    (resolved,) = r.evaluate(et("2026-12-01T12:00:00"))
    assert resolved.alert_id == alert.alert_id
    assert resolved.summary == f"on-peak window ended ({TA})"


def test_the_grace_at_the_window_start_holds(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    read(store, "hp-odu-pwr", 3200, et("2026-12-01T07:01:00"))
    r = rule(store)
    assert r.evaluate(et("2026-12-01T07:01:30")) == []
    read(store, "hp-odu-pwr", 3200, et("2026-12-01T07:02:00"))
    (alert,) = r.evaluate(et("2026-12-01T07:02:30"))
    assert alert.summary.startswith("heat pump at 3.2 kW on-peak at 07:02")


def test_thanksgiving_at_keene_road_never_fires(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    layout = store.layout(SCADA)
    assert isinstance(layout, LayoutLite)
    at = datetime.fromtimestamp(et(THANKSGIVING_PEAK) / 1000, ET)
    # Read as a Sunday, the hour is Shoulder on this tariff; what matters
    # here is that it is not OnPeak.
    assert tou_schedule.period_at(layout.tariff, at) is not TouPeriod.OnPeak
    read(store, "hp-odu-pwr", 3200, et(THANKSGIVING_PEAK))
    assert rule(store).evaluate(et(THANKSGIVING_PEAK) + 1_000) == []
    assert open_alert(store) is None


def test_a_saturday_never_fires(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    read(store, "hp-odu-pwr", 3200, et(SATURDAY_PEAK))
    assert rule(store).evaluate(et(SATURDAY_PEAK) + 1_000) == []


def test_a_weekday_holiday_on_a_weekend_follows_the_observance(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    layout = store.layout(SCADA)
    assert isinstance(layout, LayoutLite)
    # New Year's Day 2028 is a Saturday: unshifted it is already a weekend;
    # read as a holiday it still has no on-peak. Shifted to Friday under
    # SaturdayToFridaySundayToMonday, Friday 2027-12-31 loses its on-peak.
    friday = datetime.fromisoformat("2027-12-31T08:30:00").replace(tzinfo=ET)
    assert tou_schedule.period_at(layout.tariff, friday) is TouPeriod.OnPeak
    shifted = default_codec.from_dict(
        {
            **layout.tariff.to_dict(),
            "HolidayObservance": "SaturdayToFridaySundayToMonday",
        },
        expect=ResidentialTouTariff,
    )
    assert tou_schedule.period_at(shifted, friday) is not TouPeriod.OnPeak


def test_a_monobloc_reads_the_outdoor_unit_alone(store: Store) -> None:
    tracked_elm(store, "hp-odu-pwr")
    read(store, "hp-odu-pwr", 300, et(WEEKDAY_PEAK))
    read(
        store, "hp-idu-pwr", 3200, et(WEEKDAY_PEAK)
    )  # a channel the layout does not name
    assert rule(store).evaluate(et(WEEKDAY_PEAK) + 1_000) == []


def test_a_house_with_no_heat_pump_power_channel_is_left_alone(store: Store) -> None:
    tracked_elm(store)
    read(store, "hp-odu-pwr", 3200, et(WEEKDAY_PEAK))
    assert rule(store).evaluate(et(WEEKDAY_PEAK) + 1_000) == []


def test_a_014_layout_states_no_tariff_and_is_left_alone(store: Store) -> None:
    store.upsert_forest(
        default_codec.from_dict(
            forest(house_nodes(HOUSE), [FLEET_ROOT], BOOT_MS), expect=GNodeForest
        )
    )
    old = default_codec.from_dict(
        {**sample("layout.lite.014.json"), "FromGNodeAlias": SCADA},
        auto_upgrade=False,
        expect=LayoutLite014,
    )
    store.record_layout(old, received_ms=BOOT_MS)
    assert isinstance(store.layout(SCADA), LayoutLite014)
    read(store, "hp-odu-pwr", 3200, et(WEEKDAY_PEAK))
    assert rule(store).evaluate(et(WEEKDAY_PEAK) + 1_000) == []


def test_holiday_rules_resolve_fixed_and_ordinal_dates() -> None:
    tariff = default_codec.from_dict(layout_sample(), expect=LayoutLite).tariff
    by_name = {h.name: h for h in tariff.holidays}
    assert (
        tou_schedule.holiday_date(by_name["Thanksgiving Day"], 2026).isoformat()
        == "2026-11-26"
    )
    assert (
        tou_schedule.holiday_date(by_name["Memorial Day"], 2026).isoformat()
        == "2026-05-25"
    )
    assert (
        tou_schedule.holiday_date(by_name["Christmas Day"], 2026).isoformat()
        == "2026-12-25"
    )
