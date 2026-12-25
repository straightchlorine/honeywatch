"""auth counters and client version on sessions: backfill and indexes

Revision ID: d8e0f2a4b6c9
Revises: c7d9e1f3a5b8
Create Date: 2026-12-22 12:05:00.000000

Runs outside the migration transaction and in slices, each its own transaction, so
the site and the ingestor carry on: a write waits for one slice at most. Vacuuming
after each slice lets the next one reuse the space of the dead rows; one UPDATE of
the whole table would double its size.

It can run again if it is interrupted. Sessions written by the old ingestor after
their slice are recounted by the new ingestor when it starts.
"""

from itertools import pairwise
from typing import Sequence, Union

from sqlalchemy import text

from alembic import op

revision: str = "d8e0f2a4b6c9"
down_revision: Union[str, Sequence[str], None] = "c7d9e1f3a5b8"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_SLICES = 10


def upgrade() -> None:
    with op.get_context().autocommit_block():
        conn = op.get_bind()
        edges = conn.execute(
            text(
                "SELECT percentile_disc(CAST(:at AS float[]))"
                " WITHIN GROUP (ORDER BY started_at) FROM sessions"
            ),
            {"at": [i / _SLICES for i in range(1, _SLICES)]},
        ).scalar()
        for start, end in pairwise(["-infinity", *(edges or []), "infinity"]):
            conn.execute(
                text("""
                    UPDATE sessions s
                    SET n_auth_attempts = x.n, n_auth_success = x.ok,
                        client_version = x.version
                    FROM (
                        SELECT r.id, COUNT(a.session_id) AS n,
                               COUNT(*) FILTER (WHERE a.success) AS ok,
                               MAX(c.client_version) AS version
                        FROM sessions r
                        LEFT JOIN auth_attempts a ON a.session_id = r.id
                        LEFT JOIN ssh_clients c ON c.session_id = r.id
                        WHERE r.started_at >= CAST(:start AS timestamptz)
                          AND r.started_at < CAST(:end AS timestamptz)
                        GROUP BY r.id
                    ) x
                    WHERE x.id = s.id
                """),
                {"start": start, "end": end},
            )
            op.execute("VACUUM sessions")

        # The slices leave the indexes at twice their size, which slows every pass over
        # them. CONCURRENTLY, so writes carry on. Interrupted here, it leaves an invalid
        # *_ccnew index behind to drop by hand.
        op.execute("REINDEX TABLE CONCURRENTLY sessions")

        # The orders of sort=active and sort=duration, as ix_sessions_interest is for
        # sort=interest. The expression must match filters.ordered_ids.
        op.execute("""
            CREATE INDEX IF NOT EXISTS ix_sessions_n_commands
            ON sessions (n_commands DESC, started_at DESC)
        """)
        op.execute("""
            CREATE INDEX IF NOT EXISTS ix_sessions_duration ON sessions (
                (EXTRACT(epoch FROM COALESCE(ended_at, started_at) - started_at))
                    DESC NULLS LAST,
                started_at DESC
            )
        """)
        op.execute("VACUUM ANALYZE sessions")


def downgrade() -> None:
    op.execute("DROP INDEX IF EXISTS ix_sessions_duration")
    op.execute("DROP INDEX IF EXISTS ix_sessions_n_commands")
