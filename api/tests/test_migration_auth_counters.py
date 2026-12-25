"""d8e0f2a4b6c9 backfills the counters from the child rows it finds."""

from __future__ import annotations

from typing import Any

from sqlalchemy import text

from tests.test_migration_ssh_profiles import _engine, _migrate, scratch_db

__all__ = ["scratch_db"]

BEFORE = "a3c5e7f9b1d4"
AFTER = "d8e0f2a4b6c9"


def test_backfill_counts_every_session(scratch_db: str) -> None:
    _migrate(BEFORE)
    engine: Any = _engine(scratch_db)
    with engine.begin() as conn:
        conn.execute(
            text("""
            INSERT INTO sessions (id, src_ip, src_port, dst_port, protocol, started_at)
            SELECT id, '10.0.0.1', 1, 22, 'ssh', now() - n * interval '1 day'
            FROM unnest(ARRAY['both', 'login', 'client', 'probe'])
                 WITH ORDINALITY AS x (id, n)
        """)
        )
        conn.execute(
            text("""
            INSERT INTO auth_attempts
                (session_id, username, password, success, timestamp)
            VALUES ('both', 'a', 'b', false, now()),
                   ('both', 'a', 'c', true, now() + interval '1 second'),
                   ('login', 'a', 'b', false, now())
        """)
        )
        conn.execute(
            text("""
            INSERT INTO ssh_clients (session_id, client_version)
            VALUES ('both', 'SSH-2.0-Go'), ('client', 'SSH-2.0-X')
        """)
        )

    _migrate(AFTER)
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, n_auth_attempts, n_auth_success, client_version"
                " FROM sessions ORDER BY id"
            )
        ).all()
    engine.dispose()
    assert [tuple(r) for r in rows] == [
        ("both", 2, 1, "SSH-2.0-Go"),
        ("client", 0, 0, "SSH-2.0-X"),
        ("login", 1, 0, None),
        ("probe", 0, 0, None),
    ]
