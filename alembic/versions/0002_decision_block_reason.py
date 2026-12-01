"""decisions: block_reason and matched_pattern_ids

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-01

"""
from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0002"
down_revision: str | Sequence[str] | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("decisions", sa.Column("block_reason", sa.String(), nullable=True))
    op.add_column(
        "decisions",
        sa.Column("matched_pattern_ids", sa.ARRAY(sa.Text()), nullable=False, server_default="{}"),
    )


def downgrade() -> None:
    op.drop_column("decisions", "matched_pattern_ids")
    op.drop_column("decisions", "block_reason")
