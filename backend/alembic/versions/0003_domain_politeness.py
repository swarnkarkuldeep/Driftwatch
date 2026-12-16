"""domains: robots.txt cache and response-time baseline

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-16

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: Union[str, Sequence[str], None] = "0002"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("domains", sa.Column("robots_txt", sa.Text(), nullable=True))
    op.add_column("domains", sa.Column("robots_fetched_at", sa.DateTime(timezone=True), nullable=True))
    op.add_column("domains", sa.Column("robots_status", sa.Integer(), nullable=True))
    op.add_column(
        "domains", sa.Column("robots_failures", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )
    op.add_column("domains", sa.Column("avg_response_ms", sa.Float(), nullable=True))
    op.add_column(
        "domains", sa.Column("response_samples", sa.Integer(), server_default=sa.text("0"), nullable=False)
    )


def downgrade() -> None:
    for column in (
        "response_samples",
        "avg_response_ms",
        "robots_failures",
        "robots_status",
        "robots_fetched_at",
        "robots_txt",
    ):
        op.drop_column("domains", column)
