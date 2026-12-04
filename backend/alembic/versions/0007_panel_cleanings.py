"""panel_cleanings: days the panels were cleaned (Kindle health page baseline)

Revision ID: 0007
Revises: 0006
"""

import sqlalchemy as sa

from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "panel_cleanings",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("plant_id", sa.Integer(), sa.ForeignKey("plants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("cleaned_on", sa.Date(), nullable=False),
        sa.Column("note", sa.String(200)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("plant_id", "cleaned_on", name="uq_panel_cleaning_day"),
    )
    op.create_index("ix_panel_cleanings_plant_id", "panel_cleanings", ["plant_id"])


def downgrade() -> None:
    op.drop_index("ix_panel_cleanings_plant_id", table_name="panel_cleanings")
    op.drop_table("panel_cleanings")
