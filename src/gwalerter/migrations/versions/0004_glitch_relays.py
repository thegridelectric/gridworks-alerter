"""glitch_relays: each Critical glitch paged once, no open alert behind it.

Any CriticalGlitch alerts row still open is resolved at the migration's
time: nothing resolves one afterwards, and an open row would be created
in the alert manager again on every listing that lacked it.

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-17 03:00:00

"""

import json
import time
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "0004"
down_revision: Union[str, Sequence[str], None] = "0003"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Upgrade schema."""
    op.create_table(
        "glitch_relays",
        sa.Column("alert_id", sa.String(), nullable=False),
        sa.Column("about_g_node_alias", sa.String(), nullable=False),
        sa.Column("summary", sa.String(), nullable=False),
        sa.Column("relayed_ms", sa.BigInteger(), nullable=False),
        sa.Column("handled_ms", sa.BigInteger(), nullable=True),
        sa.PrimaryKeyConstraint("alert_id"),
    )
    op.create_index(
        "ix_glitch_relays_house_summary",
        "glitch_relays",
        ["about_g_node_alias", "summary"],
    )
    resolve_open_glitch_alerts()


def resolve_open_glitch_alerts() -> None:
    """Close out every open CriticalGlitch row with a Resolved record so
    the tap closes its alert manager alert on the next pass."""
    now_ms = int(time.time() * 1000)
    bind = op.get_bind()
    rows = bind.execute(
        sa.text(
            "SELECT alert_id, payload FROM alerts "
            "WHERE kind = 'CriticalGlitch' AND resolved_ms IS NULL"
        )
    ).fetchall()
    for alert_id, payload in rows:
        record = json.loads(payload) if isinstance(payload, str) else dict(payload)
        record["State"] = "Resolved"
        record["ResolvedMs"] = now_ms
        record["Summary"] = (
            f"a glitch is a notification: closed by the alerter "
            f"({record.get('AboutGNodeAlias')})"
        )
        bind.execute(
            sa.text(
                "UPDATE alerts SET resolved_ms = :ms, resolved_payload = :payload "
                "WHERE alert_id = :id"
            ),
            {"ms": now_ms, "payload": json.dumps(record), "id": alert_id},
        )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_index("ix_glitch_relays_house_summary", table_name="glitch_relays")
    op.drop_table("glitch_relays")
