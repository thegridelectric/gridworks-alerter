"""The critical-glitch rule: a Critical glitch from a tracked scada is
recorded as one relay with the glitch's summary, a Warning and an
untracked scada record nothing, a repeat inside the dedupe window records
nothing, relays past the window leave, and no alert opens and nothing is
broadcast for a relay. The actor relays a glitch heard on the broker
through the same rule."""

from __future__ import annotations

from gwalerter.critical_glitch import CriticalGlitchRule
from gwalerter.sema.codec import default_codec
from gwalerter.sema.types import Glitch, GNodeForest
from gwalerter.store import Store
from tests.conftest import FLEET_ROOT, forest, house_nodes
from tests.test_actor import actor, wrapped

HOUSE = f"{FLEET_ROOT}.spruce"
TA = f"{HOUSE}.ta"
SCADA = f"{HOUSE}.scada"
BOOT_MS = 1_800_000_000_000
DEDUPE_MS = 7_200_000
T0 = BOOT_MS


def tracked_spruce(store: Store) -> None:
    store.upsert_forest(
        default_codec.from_dict(
            forest(house_nodes(HOUSE), [FLEET_ROOT], BOOT_MS), expect=GNodeForest
        )
    )


def glitch_dict(
    summary: str = "Store Pump Failed!!",
    *,
    level: str = "Critical",
    src: str = SCADA,
    created_ms: int = T0,
) -> dict:
    return {
        "FromGNodeAlias": src,
        "Node": "la",
        "Type": level,
        "Summary": summary,
        "Details": "Store Pump doctor tried 3 times; manual intervention required",
        "CreatedMs": created_ms,
        "TypeName": "glitch",
        "Version": "000",
    }


def glitch(**kwargs: object) -> Glitch:
    return default_codec.from_dict(glitch_dict(**kwargs), expect=Glitch)  # type: ignore[arg-type]


def rule(store: Store) -> CriticalGlitchRule:
    return CriticalGlitchRule(store, dedupe_ms=DEDUPE_MS)


def test_a_critical_glitch_is_recorded_as_a_relay(store: Store) -> None:
    tracked_spruce(store)
    relay = rule(store).on_glitch(glitch(), received_ms=T0)
    assert relay is not None
    assert relay.about_g_node_alias == TA
    assert relay.relayed_ms == T0
    assert relay.handled_ms is None
    assert relay.summary == f"Store Pump Failed!! [la] ({TA})"
    assert store.relays() == [relay]
    assert store.unhandled_relays() == [relay]


def test_a_warning_records_nothing(store: Store) -> None:
    tracked_spruce(store)
    assert rule(store).on_glitch(glitch(level="Warning"), received_ms=T0) is None
    assert store.relays() == []


def test_an_untracked_scada_is_ignored(store: Store) -> None:
    tracked_spruce(store)
    stranger = f"{FLEET_ROOT}.elsewhere.scada"
    assert rule(store).on_glitch(glitch(src=stranger), received_ms=T0) is None
    assert store.relays() == []


def test_a_relay_opens_no_alert_and_broadcasts_nothing(settings, store: Store) -> None:
    tracked_spruce(store)
    a = actor(settings, store)
    sent = []
    a.emit = sent.append  # type: ignore[method-assign]
    envelope, body = wrapped("glitch", glitch_dict())
    a.dispatch_message(envelope=envelope, body=body)
    assert len(store.relays()) == 1
    assert store.open_alerts() == []
    assert sent == []


def test_a_repeat_inside_the_dedupe_window_records_nothing(store: Store) -> None:
    tracked_spruce(store)
    r = rule(store)
    first = r.on_glitch(glitch(), received_ms=T0)
    assert first is not None
    assert r.on_glitch(glitch(), received_ms=T0 + DEDUPE_MS - 1) is None
    # A different summary on the same house is its own relay.
    other = r.on_glitch(glitch(summary="zone-freezing"), received_ms=T0 + 60_000)
    assert other is not None
    assert other.summary == f"zone-freezing [la] ({TA})"
    # The same summary once the window has passed is a new relay.
    again = r.on_glitch(glitch(), received_ms=T0 + DEDUPE_MS)
    assert again is not None
    assert again.alert_id != first.alert_id


def test_relays_past_the_window_leave_the_store(store: Store) -> None:
    tracked_spruce(store)
    r = rule(store)
    first = r.on_glitch(glitch(), received_ms=T0)
    assert first is not None
    store.mark_relay_handled(first.alert_id, T0 + 1_000)
    later = r.on_glitch(glitch(), received_ms=T0 + DEDUPE_MS + 1)
    assert later is not None
    assert [x.alert_id for x in store.relays()] == [later.alert_id]


def test_the_actor_relays_a_glitch_from_the_broker(settings, store: Store) -> None:
    tracked_spruce(store)
    a = actor(settings, store)
    envelope, body = wrapped("glitch", glitch_dict())
    a.dispatch_message(envelope=envelope, body=body)
    (relay,) = store.relays()
    assert relay.summary == f"Store Pump Failed!! [la] ({TA})"
    envelope, body = wrapped("glitch", glitch_dict(level="Warning"))
    a.dispatch_message(envelope=envelope, body=body)
    assert [x.alert_id for x in store.relays()] == [relay.alert_id]
