"""crawls.capped: the crawl hit max_pages

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-16

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: Union[str, Sequence[str], None] = "0001"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # A constant server default: Postgres 11+ adds this column without rewriting the table.
    op.add_column(
        "crawls",
        sa.Column("capped", sa.Boolean(), server_default=sa.text("false"), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("crawls", "capped")
