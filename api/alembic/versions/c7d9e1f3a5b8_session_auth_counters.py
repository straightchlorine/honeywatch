"""auth counters and client version on sessions: the columns

Revision ID: c7d9e1f3a5b8
Revises: a3c5e7f9b1d4
Create Date: 2026-12-22 12:00:00.000000

The folded Sessions list and the per-country stats joined auth_attempts and
ssh_clients to every session on each request. The three values they needed now
sit on the session row, kept by the ingestor like the other counters. The next
revision fills them in.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "c7d9e1f3a5b8"
down_revision: Union[str, Sequence[str], None] = "a3c5e7f9b1d4"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "sessions",
        sa.Column("n_auth_attempts", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column(
        "sessions",
        sa.Column("n_auth_success", sa.Integer, nullable=False, server_default="0"),
    )
    op.add_column("sessions", sa.Column("client_version", sa.String(256)))


def downgrade() -> None:
    op.drop_column("sessions", "client_version")
    op.drop_column("sessions", "n_auth_success")
    op.drop_column("sessions", "n_auth_attempts")
