"""plant_events: system changes such as "Shadow MPPT on" (Kindle Explore day view)

Revision ID: 0008
Revises: 0007
"""

import sqlalchemy as sa

from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "plant_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plant_id", sa.Integer(), sa.ForeignKey("plants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("happened_on", sa.Date(), nullable=False),
        sa.Column("text", sa.String(120), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_plant_events_plant_id", "plant_events", ["plant_id"])


def downgrade() -> None:
    op.drop_index("ix_plant_events_plant_id", table_name="plant_events")
    op.drop_table("plant_events")
