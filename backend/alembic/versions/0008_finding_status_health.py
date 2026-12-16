"""findings.status and crawls.health_score

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-16

"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "0008"
down_revision: Union[str, Sequence[str], None] = "0007"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column("findings", sa.Column("status", sa.String(length=12), nullable=True))
    op.add_column("crawls", sa.Column("health_score", sa.Integer(), nullable=True))
    # The comparison reads one crawl's findings, often filtered by status.
    op.create_index("ix_findings_crawl_status", "findings", ["crawl_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_findings_crawl_status", table_name="findings")
    op.drop_column("crawls", "health_score")
    op.drop_column("findings", "status")
