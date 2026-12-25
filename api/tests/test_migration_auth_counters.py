"""d8e0f2a4b6c9 backfills the counters from the child rows it finds."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

from sqlalchemy import text

from tests.test_migration_ssh_profiles import _engine, _migrate, scratch_db

__all__ = ["scratch_db"]

BEFORE = "a3c5e7f9b1d4"
COLUMNS = "c7d9e1f3a5b8"
AFTER = "d8e0f2a4b6c9"
EXPECTED = [
    ("both", 2, 1, "SSH-2.0-Go"),
    ("client", 0, 0, "SSH-2.0-X"),
    ("login", 1, 0, None),
    ("probe", 0, 0, None),
]


def _counters(engine: Any) -> list[tuple[Any, ...]]:
    with engine.connect() as conn:
        rows = conn.execute(
            text(
                "SELECT id, n_auth_attempts, n_auth_success, client_version"
                " FROM sessions ORDER BY id"
            )
        ).all()

    return [tuple(r) for r in rows]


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
    assert _counters(engine) == EXPECTED

    # Interrupted half-way: the revision is not recorded and some rows are not done.
    _migrate(COLUMNS, down=True)
    with engine.begin() as conn:
        conn.execute(
            text(
                "UPDATE sessions SET n_auth_attempts = 0, client_version = NULL"
                " WHERE id IN ('both', 'login')"
            )
        )

    _migrate(AFTER)
    assert _counters(engine) == EXPECTED
    engine.dispose()


def test_a_slice_reads_only_its_own_sessions(scratch_db: str) -> None:
    """A second scan of `sessions` walks the whole table once per slice."""
    _migrate(COLUMNS)
    [path] = Path("alembic/versions").glob(f"{AFTER}_*.py")
    spec = importlib.util.spec_from_file_location(AFTER, path)
    assert spec is not None and spec.loader is not None
    migration = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(migration)

    engine: Any = _engine(scratch_db)
    with engine.begin() as conn:
        conn.execute(
            text("""
            INSERT INTO sessions (id, src_ip, src_port, dst_port, protocol, started_at)
            SELECT 's' || n, '10.0.0.1', 1, 22, 'ssh',
                   timestamptz '2026-01-01' + n * interval '1 hour'
            FROM generate_series(1, 5000) AS n
        """)
        )
        conn.execute(text("ANALYZE sessions"))

        plan = conn.execute(
            text("EXPLAIN " + migration.BACKFILL_SLICE),
            {"start": "2026-01-01", "end": "2026-01-08"},
        ).scalars()
        scans = [line for line in plan if "Scan" in line and "on sessions" in line]
    engine.dispose()

    assert len(scans) == 1
    assert "ix_sessions_started_at" in scans[0]
