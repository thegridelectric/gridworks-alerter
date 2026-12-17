"""The alerter's store, one sqlite file: what the rules read (the
registry's forest, each scada's latest layout, a window of readings,
when each sender was last heard) and the alert state the rules and the
tap share. Every row in and out is a typed record, a sema instance
through the codec or one of the interior records below.
"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import NamedTuple

from alembic import command
from alembic.config import Config
from pydantic import TypeAdapter
from sqlalchemy import Engine, create_engine, delete, func, select
from sqlalchemy.orm import Session, sessionmaker

from gwalerter.db_models import (
    AlertSql,
    ArrivalSql,
    GlitchRelaySql,
    GNodeSql,
    LayoutSql,
    ReadingSql,
    SilenceSql,
)
from gwalerter.sema.codec import default_codec
from gwalerter.sema.enums import (
    AlertCategory,
    AlertState,
    FleetAlertKind,
    GNodeStatus,
    HouseAlertKind,
    PlatformAlertKind,
)
from gwalerter.sema.property_format import (
    LeftRightDot,
    SpaceheatName,
    UTCMilliseconds,
)
from gwalerter.sema.types import (
    Alert,
    ChannelReadings,
    GNodeForest,
    GNodeGt,
    HackAlertSilences,
    LayoutLite,
    ReportEvent,
)
from gwalerter.sema.types.old_versions.layout_lite_014 import LayoutLite014
from gwalerter.sema.types.old_versions.report_event_002 import ReportEvent002
from gwalerter.sema.types.old_versions.report_event_003 import ReportEvent003

MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"
TERMINAL_ASSET_CLASS = "TerminalAsset"
# The registry statuses of a house that pages; Suspended and
# PermanentlyDeactivated houses do not.
# A house pages from the day it reports, before the registry settles its
# position; a Suspended house is out of service on purpose and does not.
TRACKED_STATUSES = (GNodeStatus.Pending, GNodeStatus.Active)
TERMINAL_ASSET_SUFFIX = ".ta"

LRD = TypeAdapter(LeftRightDot)
SH_NAME = TypeAdapter(SpaceheatName)
UTC_MS = TypeAdapter(UTCMilliseconds)


class Reading(NamedTuple):
    """One reading of one channel: the raw integer value the scada sent
    (its unit and exponent come from the house layout) and when the scada
    read it."""

    channel: SpaceheatName
    value: int
    read_ms: UTCMilliseconds


class GlitchRelay(NamedTuple):
    """One Critical glitch relayed to a person: the tap pages it once
    under `alert_id` and never closes it. `handled_ms` is None until the
    tap has paged it or passed it over for a silenced house. Interior
    record: no sema word says "this glitch was paged"; the word that
    retires it is a glitch-relay record."""

    alert_id: str
    about_g_node_alias: LeftRightDot
    summary: str
    relayed_ms: UTCMilliseconds
    handled_ms: UTCMilliseconds | None


class HouseRecord(NamedTuple):
    """One scada the store has readings from and when its latest report
    arrived. The interim for a sema liveness record word; when that word
    is published the store holds instances of it and this record goes."""

    alias: LeftRightDot
    last_heard_ms: UTCMilliseconds


def migrate(url: str) -> None:
    """Bring the database at `url` to the head of the migration chain."""
    config = Config()
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", url)
    command.upgrade(config, "head")


def parent_alias(alias: LeftRightDot) -> str:
    return alias.rsplit(".", 1)[0]


class Store:
    """sqlite behind a lock: the actor's consumer thread writes, detectors
    read. Open with `Store.open`, which applies the migration chain;
    `close` when the actor stops."""

    def __init__(
        self,
        engine: Engine,
        *,
        readings_window_s: int,
        fleet_roots: list[LeftRightDot],
    ) -> None:
        self.engine = engine
        self.readings_window_s = readings_window_s
        self.fleet_roots = fleet_roots
        self.sessions = sessionmaker(engine, expire_on_commit=False)
        self.lock = threading.Lock()

    @classmethod
    def open(
        cls, url: str, *, readings_window_s: int, fleet_roots: list[LeftRightDot]
    ) -> Store:
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(
                parents=True, exist_ok=True
            )
        migrate(url)
        engine = create_engine(url, connect_args={"check_same_thread": False})
        return cls(engine, readings_window_s=readings_window_s, fleet_roots=fleet_roots)

    def close(self) -> None:
        with self.lock:
            self.engine.dispose()

    def session(self) -> Session:
        return self.sessions()

    # -- registry projection --------------------------------------------

    def upsert_forest(self, forest: GNodeForest) -> None:
        """Upsert every node by its immutable id; a forest older than the
        one that last wrote a row leaves that row alone."""
        with self.lock, self.session() as s:
            for node in forest.nodes:
                row = s.get(GNodeSql, node.g_node_id)
                if (
                    row is not None
                    and row.send_time_ms is not None
                    and forest.send_time_ms is not None
                    and forest.send_time_ms < row.send_time_ms
                ):
                    continue
                if row is None:
                    row = GNodeSql(g_node_id=node.g_node_id)
                    s.add(row)
                row.alias = node.alias
                row.g_node_class = node.g_node_class
                row.status = node.status.value
                row.send_time_ms = forest.send_time_ms
                row.payload = node.to_dict()
            s.commit()

    def g_node(self, alias: LeftRightDot) -> GNodeGt | None:
        with self.lock, self.session() as s:
            row = s.scalar(select(GNodeSql).where(GNodeSql.alias == alias))
        return None if row is None else self.g_node_of(row)

    def tracked_houses(self) -> list[GNodeGt]:
        """Every Pending or Active TerminalAsset under the fleet roots, by alias."""
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(GNodeSql)
                .where(GNodeSql.g_node_class == TERMINAL_ASSET_CLASS)
                .where(GNodeSql.status.in_([t.value for t in TRACKED_STATUSES]))
                .order_by(GNodeSql.alias)
            ).all()
        return [self.g_node_of(r) for r in rows if self.under_roots(r.alias)]

    def tracked_house_of(self, scada_alias: LeftRightDot) -> GNodeGt | None:
        """The tracked terminal asset a scada reports for: the sibling
        `.ta` under the scada's parent alias, if it is tracked."""
        house = self.g_node(parent_alias(scada_alias) + TERMINAL_ASSET_SUFFIX)
        if (
            house is None
            or house.g_node_class != TERMINAL_ASSET_CLASS
            or house.status not in TRACKED_STATUSES
            or not self.under_roots(house.alias)
        ):
            return None
        return house

    def under_roots(self, alias: str) -> bool:
        return any(
            alias == root or alias.startswith(root + ".") for root in self.fleet_roots
        )

    def g_node_of(self, row: GNodeSql) -> GNodeGt:
        return default_codec.from_dict(row.payload, expect=GNodeGt)

    # -- writes ----------------------------------------------------------

    def record_layout(
        self, layout: LayoutLite | LayoutLite014, *, received_ms: UTCMilliseconds
    ) -> None:
        """Keep the latest layout per scada; its arrival is a sign of life."""
        with self.lock, self.session() as s:
            row = s.get(LayoutSql, layout.from_g_node_alias)
            if row is None:
                row = LayoutSql(scada_alias=layout.from_g_node_alias)
                s.add(row)
            row.type_name = layout.type_name
            row.version = layout.version
            row.received_ms = received_ms
            row.payload = layout.to_dict()
            s.commit()

    def record_report(
        self,
        event: ReportEvent | ReportEvent002 | ReportEvent003,
        *,
        received_ms: UTCMilliseconds,
    ) -> None:
        """Append every reading in the report, at the version it was sent;
        readings that arrived before the window leave in the same
        transaction."""
        rows = [
            ReadingSql(
                scada_alias=event.src,
                channel=readings.channel_name,
                value=value,
                read_ms=read_ms,
                received_ms=received_ms,
            )
            for readings in event.report.channel_reading_list
            for value, read_ms in zip(
                readings.value_list, readings.scada_read_time_unix_ms_list, strict=True
            )
        ]
        with self.lock, self.session() as s:
            s.add_all(rows)
            s.execute(
                delete(ReadingSql).where(
                    ReadingSql.received_ms < received_ms - self.readings_window_s * 1000
                )
            )
            s.commit()

    def record_arrival(
        self, alias: LeftRightDot, *, received_ms: UTCMilliseconds
    ) -> None:
        """The latest arrival from `alias`, any type, off the routing
        envelope: one row per alias, overwritten on each arrival."""
        with self.lock, self.session() as s:
            row = s.get(ArrivalSql, alias)
            if row is None:
                s.add(ArrivalSql(alias=alias, received_ms=received_ms))
            else:
                row.received_ms = received_ms
            s.commit()

    # -- reads -----------------------------------------------------------

    def last_arrival(self, alias: LeftRightDot) -> UTCMilliseconds | None:
        """When anything last arrived from `alias`; None if never."""
        with self.lock, self.session() as s:
            row = s.get(ArrivalSql, alias)
        return None if row is None else UTC_MS.validate_python(row.received_ms)

    def latest_arrival(self) -> UTCMilliseconds | None:
        """When anything last arrived from any alias; None if never."""
        with self.lock, self.session() as s:
            ms = s.execute(select(func.max(ArrivalSql.received_ms))).scalar()
        return None if ms is None else UTC_MS.validate_python(ms)

    def houses(self) -> list[HouseRecord]:
        """Every scada with readings in the window and the arrival time of
        its latest report, as a query over the readings."""
        with self.lock, self.session() as s:
            rows = s.execute(
                select(ReadingSql.scada_alias, func.max(ReadingSql.received_ms))
                .group_by(ReadingSql.scada_alias)
                .order_by(ReadingSql.scada_alias)
            ).all()
        return [
            HouseRecord(
                alias=LRD.validate_python(alias),
                last_heard_ms=UTC_MS.validate_python(ms),
            )
            for alias, ms in rows
        ]

    def report_readings(
        self, scada_alias: LeftRightDot, *, received_ms: UTCMilliseconds
    ) -> list[ChannelReadings]:
        """The readings that arrived from `scada_alias` at `received_ms`,
        one `ChannelReadings` per channel in read order; empty when nothing
        arrived then."""
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(ReadingSql)
                .where(
                    ReadingSql.scada_alias == scada_alias,
                    ReadingSql.received_ms == received_ms,
                )
                .order_by(ReadingSql.channel, ReadingSql.read_ms)
            ).all()
        by_channel: dict[str, list[Reading]] = {}
        for row in rows:
            by_channel.setdefault(row.channel, []).append(self.reading(row))
        return [
            ChannelReadings(
                channel_name=SH_NAME.validate_python(channel),
                value_list=[r.value for r in readings],
                scada_read_time_unix_ms_list=[r.read_ms for r in readings],
            )
            for channel, readings in by_channel.items()
        ]

    def layout(self, scada_alias: LeftRightDot) -> LayoutLite | LayoutLite014 | None:
        """The scada's latest layout, at the version it sent."""
        with self.lock, self.session() as s:
            row = s.get(LayoutSql, scada_alias)
        if row is None:
            return None
        layout = default_codec.from_dict(row.payload, auto_upgrade=False)
        assert isinstance(layout, (LayoutLite, LayoutLite014))
        return layout

    def readings_since(
        self,
        scada_alias: LeftRightDot,
        channel: SpaceheatName,
        since_ms: UTCMilliseconds,
    ) -> list[Reading]:
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(ReadingSql)
                .where(
                    ReadingSql.scada_alias == scada_alias,
                    ReadingSql.channel == channel,
                    ReadingSql.read_ms >= since_ms,
                )
                .order_by(ReadingSql.read_ms)
            ).all()
        return [self.reading(row) for row in rows]

    # -- alert state ------------------------------------------------------

    def open_alert(
        self,
        category: AlertCategory,
        kind: HouseAlertKind | FleetAlertKind | PlatformAlertKind,
        *,
        about_g_node_alias: LeftRightDot | None = None,
        subject: str | None = None,
    ) -> Alert | None:
        """The `Firing` record of the alert of this kind currently open on
        this subject, if any: the row with no `Resolved` record. The
        subject is the house alias for a House alert, else `subject`. At
        most one is open per subject and kind."""
        query = (
            select(AlertSql)
            .where(AlertSql.category == category.value)
            .where(AlertSql.kind == kind.value)
            .where(AlertSql.resolved_ms.is_(None))
        )
        if about_g_node_alias is None:
            query = query.where(AlertSql.about_g_node_alias.is_(None))
        else:
            query = query.where(AlertSql.about_g_node_alias == about_g_node_alias)
        if subject is None:
            query = query.where(AlertSql.subject.is_(None))
        else:
            query = query.where(AlertSql.subject == subject)
        with self.lock, self.session() as s:
            row = s.scalar(query.order_by(AlertSql.raised_ms.desc()))
        if row is None:
            return None
        return default_codec.from_dict(row.payload, expect=Alert)

    def raise_alert(self, alert: Alert) -> None:
        """Record a `Firing` record, which opens the alert. Recorded before
        it is broadcast, so a restart between the two neither re-raises nor
        forgets it."""
        if alert.state is not AlertState.Firing:
            raise ValueError(
                f"raise_alert takes a Firing record; got {alert.state.value}"
            )
        with self.lock, self.session() as s:
            s.add(
                AlertSql(
                    alert_id=alert.alert_id,
                    category=alert.category.value,
                    about_g_node_alias=alert.about_g_node_alias,
                    subject=alert.subject,
                    kind=alert.kind.value,
                    raised_ms=alert.raised_ms,
                    payload=alert.to_dict(),
                )
            )
            s.commit()

    def update_alert(self, firing: Alert) -> None:
        """Replace the `Firing` record of the open alert with `firing`'s
        `AlertId`. KeyError when no alert with that id is open."""
        if firing.state is not AlertState.Firing:
            raise ValueError(
                f"update_alert takes a Firing record; got {firing.state.value}"
            )
        with self.lock, self.session() as s:
            row = s.get(AlertSql, firing.alert_id)
            if row is None or row.resolved_ms is not None:
                raise KeyError(f"no open alert {firing.alert_id} to update")
            row.kind = firing.kind.value
            row.payload = firing.to_dict()
            s.commit()

    def clear_alert(self, resolved: Alert) -> None:
        """Record a `Resolved` record against the alert with its `AlertId`,
        which closes it."""
        if resolved.state is not AlertState.Resolved:
            raise ValueError(
                f"clear_alert takes a Resolved record; got {resolved.state.value}"
            )
        with self.lock, self.session() as s:
            row = s.get(AlertSql, resolved.alert_id)
            if row is None:
                raise KeyError(f"no alert {resolved.alert_id} to resolve")
            row.resolved_ms = resolved.resolved_ms
            row.resolved_payload = resolved.to_dict()
            s.commit()

    # -- glitch relays ---------------------------------------------------

    def record_relay(self, relay: GlitchRelay, *, dedupe_ms: int) -> None:
        """Record one relay and drop every relay recorded more than
        `dedupe_ms` before it. No alerts row is written: a relay is a
        notification, not an open alert."""
        with self.lock, self.session() as s:
            s.execute(
                delete(GlitchRelaySql).where(
                    GlitchRelaySql.relayed_ms < relay.relayed_ms - dedupe_ms
                )
            )
            s.add(
                GlitchRelaySql(
                    alert_id=relay.alert_id,
                    about_g_node_alias=relay.about_g_node_alias,
                    summary=relay.summary,
                    relayed_ms=relay.relayed_ms,
                    handled_ms=relay.handled_ms,
                )
            )
            s.commit()

    def latest_relay_ms(
        self, about_g_node_alias: LeftRightDot, summary: str
    ) -> UTCMilliseconds | None:
        """When a relay with this house and summary was last recorded, or
        None when none is in the store."""
        with self.lock, self.session() as s:
            latest = s.scalar(
                select(func.max(GlitchRelaySql.relayed_ms))
                .where(GlitchRelaySql.about_g_node_alias == about_g_node_alias)
                .where(GlitchRelaySql.summary == summary)
            )
        return None if latest is None else UTC_MS.validate_python(latest)

    def unhandled_relays(self) -> list[GlitchRelay]:
        """Every relay the tap has not finished with, oldest first."""
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(GlitchRelaySql)
                .where(GlitchRelaySql.handled_ms.is_(None))
                .order_by(GlitchRelaySql.relayed_ms)
            ).all()
        return [self.relay(r) for r in rows]

    def relays(self) -> list[GlitchRelay]:
        """Every relay in the store, oldest first."""
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(GlitchRelaySql).order_by(GlitchRelaySql.relayed_ms)
            ).all()
        return [self.relay(r) for r in rows]

    def mark_relay_handled(self, alert_id: str, handled_ms: UTCMilliseconds) -> None:
        """The tap has paged this relay, or passed it over for a silenced
        house. KeyError when no relay has the id."""
        with self.lock, self.session() as s:
            row = s.get(GlitchRelaySql, alert_id)
            if row is None:
                raise KeyError(f"no relay {alert_id} to mark handled")
            row.handled_ms = handled_ms
            s.commit()

    @staticmethod
    def relay(row: GlitchRelaySql) -> GlitchRelay:
        return GlitchRelay(
            alert_id=row.alert_id,
            about_g_node_alias=LRD.validate_python(row.about_g_node_alias),
            summary=row.summary,
            relayed_ms=UTC_MS.validate_python(row.relayed_ms),
            handled_ms=(
                None
                if row.handled_ms is None
                else UTC_MS.validate_python(row.handled_ms)
            ),
        )

    # -- silences --------------------------------------------------------

    def replace_silences(self, word: HackAlertSilences) -> bool:
        """Make the table the snapshot's list; True when that changed it."""
        wanted = set(word.silenced_g_node_aliases)
        with self.lock, self.session() as s:
            current = set(s.scalars(select(SilenceSql.alias)).all())
            if current == wanted:
                return False
            s.execute(delete(SilenceSql))
            for alias in sorted(wanted):
                s.add(SilenceSql(alias=alias))
            s.commit()
        return True

    def silenced_aliases(self) -> list[LeftRightDot]:
        """The terminal assets whose open alerts the tap does not page."""
        with self.lock, self.session() as s:
            rows = s.scalars(select(SilenceSql.alias).order_by(SilenceSql.alias)).all()
        return [LRD.validate_python(r) for r in rows]

    def open_alerts(self) -> list[Alert]:
        """The `Firing` record of every alert currently open, oldest first:
        what a restarted consumer of the alert words has to be told again."""
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(AlertSql)
                .where(AlertSql.resolved_ms.is_(None))
                .order_by(AlertSql.raised_ms)
            ).all()
        return [default_codec.from_dict(r.payload, expect=Alert) for r in rows]

    def resolved_record(self, alert_id: str) -> Alert | None:
        """The `Resolved` record of a closed alert, or None while it is
        open or unknown."""
        with self.lock, self.session() as s:
            row = s.get(AlertSql, alert_id)
        if row is None or row.resolved_payload is None:
            return None
        return default_codec.from_dict(row.resolved_payload, expect=Alert)

    def alerts(self, about_g_node_alias: LeftRightDot) -> list[Alert]:
        """The `Firing` record of every alert ever raised on a house, oldest
        first."""
        with self.lock, self.session() as s:
            rows = s.scalars(
                select(AlertSql)
                .where(AlertSql.about_g_node_alias == about_g_node_alias)
                .order_by(AlertSql.raised_ms)
            ).all()
        return [default_codec.from_dict(r.payload, expect=Alert) for r in rows]

    def reading(self, row: ReadingSql) -> Reading:
        return Reading(
            channel=SH_NAME.validate_python(row.channel),
            value=row.value,
            read_ms=UTC_MS.validate_python(row.read_ms),
        )
