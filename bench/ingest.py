"""Write sessions through a worktree's own EventWriter until stopped, for stress.sh.

Five sessions a second, about ten times prod's busiest day. Exits 1 when a write failed.
Everything is written with sensor 'bench', so it can be told apart and deleted.
"""

from __future__ import annotations

import os
import signal
import sys
import time
import uuid
from datetime import datetime, timezone

from src import events
from src.writer import EventWriter

PER_SECOND = 5


def main() -> int:
    env = os.environ
    conninfo = (
        f"host={env['POSTGRES_HOST']} port={env['POSTGRES_PORT']}"
        f" dbname={env['POSTGRES_DB']} user=honeywatch_ingestor password=bench"
    )
    stopped = False

    def stop(*_: object) -> None:
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)

    slowest, failed, written = 0.0, 0, 0
    with EventWriter(conninfo) as writer:
        while not stopped:
            sid, now = f"bench-{uuid.uuid4().hex[:12]}", datetime.now(timezone.utc)
            login = {"session_id": sid, "username": "root", "timestamp": now}
            for event in (
                events.SessionConnect(
                    session_id=sid,
                    src_ip=f"203.0.113.{written % 250 + 1}",
                    src_port=1024,
                    dst_ip="10.0.0.1",
                    dst_port=22,
                    protocol="ssh",
                    sensor="bench",
                    timestamp=now,
                ),
                events.ClientVersion(
                    session_id=sid, version="SSH-2.0-Go", timestamp=now
                ),
                events.LoginSuccess(password="bench", **login),
                events.CommandInput(session_id=sid, input="uname -a", timestamp=now),
                events.SessionClosed(session_id=sid, timestamp=now),
            ):
                started = time.perf_counter()
                try:
                    writer.write_event(event)
                except Exception as exc:
                    failed += 1
                    print(f"write failed: {exc}", file=sys.stderr)

                slowest = max(slowest, time.perf_counter() - started)

            written += 1
            time.sleep(1 / PER_SECOND)

    print(
        f"sessions written: {written}, failed writes: {failed}, slowest {slowest:.2f} s"
    )
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
