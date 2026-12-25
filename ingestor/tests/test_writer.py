from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, LiteralString, cast
from unittest.mock import patch

import pytest
from prometheus_client import REGISTRY

from src import writer as writer_module
from src.events import (
    ClientFingerprint,
    ClientKex,
    ClientSize,
    ClientVersion,
    CommandInput,
    CowrieEvent,
    DirectTcpipRequest,
    FileDownload,
    FileDownloadFailed,
    LoginFailed,
    LoginSuccess,
    SessionClosed,
    SessionConnect,
)
from src.geoip import GeoData
from src.writer import EventWriter
from tests.conftest import DbConn

# Shared event timestamp for the client/kex/fingerprint/direct-tcpip tests below.
_TS = datetime(2024, 1, 15, 10, 30, 1, tzinfo=timezone.utc)


def _connect_event(session_id: str = "sess-001") -> SessionConnect:
    return SessionConnect(
        session_id=session_id,
        src_ip="192.168.1.100",
        src_port=54321,
        dst_ip="10.0.0.1",
        dst_port=2222,
        protocol="ssh",
        timestamp=datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc),
        sensor="honeypot-01",
    )


def test_write_session_connect(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    event = _connect_event()
    writer.write_event(event)

    row = db_connection.execute(
        "SELECT id, src_ip, src_port, dst_ip, dst_port,"
        " protocol, sensor FROM sessions WHERE id = %s",
        (event.session_id,),
    ).fetchone()

    assert row is not None
    assert row[0] == "sess-001"
    assert str(row[1]) == "192.168.1.100"
    assert row[2] == 54321
    assert str(row[3]) == "10.0.0.1"
    assert row[4] == 2222
    assert row[5] == "ssh"
    assert row[6] == "honeypot-01"


def test_write_login_attempt(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())

    event = LoginFailed(
        session_id="sess-001",
        username="root",
        password="password123",
        timestamp=datetime(2024, 1, 15, 10, 30, 5, tzinfo=timezone.utc),
    )
    writer.write_event(event)

    row = db_connection.execute(
        "SELECT session_id, username, password, success"
        " FROM auth_attempts WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert row is not None
    assert row[0] == "sess-001"
    assert row[1] == "root"
    assert row[2] == "password123"
    assert row[3] is False


def test_write_command(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())

    event = CommandInput(
        session_id="sess-001",
        input="cat /etc/passwd",
        timestamp=datetime(2024, 1, 15, 10, 30, 15, tzinfo=timezone.utc),
    )
    writer.write_event(event)

    row = db_connection.execute(
        "SELECT session_id, input, success FROM commands WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert row is not None
    assert row[0] == "sess-001"
    assert row[1] == "cat /etc/passwd"
    assert row[2] is True


def test_write_command_strips_ansi_so_embedded_ip_stays_redactable(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """An SGR color code immediately before an IP must not survive as literal
    text: its trailing letter (e.g. the "m" in "\\x1b[31m") would sit directly
    in front of the IP with no separator, defeating redact_ips's
    alnum-adjacency guard downstream in the API. Proves the fix end-to-end
    through the real write path, not just truncate() in isolation
    (see test_sanitize.py::test_ansi_color_sequence_fully_stripped)."""
    writer.write_event(_connect_event())
    event = CommandInput(
        session_id="sess-001",
        input="\x1b[31mssh 192.168.1.1\x1b[0m",
        timestamp=datetime(2024, 1, 15, 10, 30, 15, tzinfo=timezone.utc),
    )
    writer.write_event(event)

    row = db_connection.execute(
        "SELECT input FROM commands WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert row is not None
    assert row[0] == "ssh 192.168.1.1"


def test_write_download(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())

    event = FileDownload(
        session_id="sess-001",
        url="http://evil.com/malware.sh",
        outfile="/tmp/malware.sh",
        sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        timestamp=datetime(2024, 1, 15, 10, 30, 20, tzinfo=timezone.utc),
    )
    writer.write_event(event)

    row = db_connection.execute(
        "SELECT session_id, url, outfile, sha256 FROM downloads WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert row is not None
    assert row[0] == "sess-001"
    assert row[1] == "http://evil.com/malware.sh"
    assert row[2] == "/tmp/malware.sh"
    assert row[3] == "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"


def test_write_download_failed_keeps_url_but_no_specimen(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Failed fetch stores URL only (NULL sha256 excludes it from specimen queries)."""
    writer.write_event(_connect_event())

    writer.write_event(
        FileDownloadFailed(
            session_id="sess-001",
            url="http://evil.com/dropper.sh",
            timestamp=datetime(2024, 1, 15, 10, 30, 25, tzinfo=timezone.utc),
        )
    )

    row = db_connection.execute(
        "SELECT url, outfile, sha256 FROM downloads WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()

    assert row is not None
    assert row[0] == "http://evil.com/dropper.sh"
    assert row[1] is None
    assert row[2] is None

    n_downloads = _session_counters(db_connection, "sess-001")[1]
    assert n_downloads == 0


def _session_counters(db_connection: DbConn, session_id: str) -> Any:
    row = db_connection.execute(
        "SELECT n_commands, n_downloads, n_tcpip, auth_success, interest"
        " FROM sessions WHERE id = %s",
        (session_id,),
    ).fetchone()
    assert row is not None
    return row


def test_write_command_increments_session_counter(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Session counters are maintained instead of aggregating child tables per
    request."""
    writer.write_event(_connect_event())
    for i in range(3):
        writer.write_event(
            CommandInput(
                session_id="sess-001",
                input=f"cmd-{i}",
                timestamp=datetime(2024, 1, 15, 10, 30, 15 + i, tzinfo=timezone.utc),
            )
        )
    n_commands, n_downloads, n_tcpip, auth_success, interest = _session_counters(
        db_connection, "sess-001"
    )
    assert n_commands == 3
    assert n_downloads == 0
    assert n_tcpip == 0
    assert auth_success is False
    assert interest == 2 * 3  # 2 per command, nothing else


def test_write_download_increments_session_counter(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    writer.write_event(
        FileDownload(
            session_id="sess-001",
            url="http://evil.com/malware.sh",
            outfile="/tmp/malware.sh",
            sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
            timestamp=datetime(2024, 1, 15, 10, 30, 20, tzinfo=timezone.utc),
        )
    )
    n_commands, n_downloads, n_tcpip, _auth_success, interest = _session_counters(
        db_connection, "sess-001"
    )
    assert n_downloads == 1
    assert interest == 5  # 5 per download


def test_write_direct_tcpip_increments_session_counter(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    writer.write_event(
        DirectTcpipRequest(
            session_id="sess-001",
            dst_ip="10.0.0.99",
            dst_port=3306,
            src_ip=None,
            src_port=None,
            timestamp=datetime(2024, 1, 15, 10, 30, 25, tzinfo=timezone.utc),
        )
    )
    _n_commands, _n_downloads, n_tcpip, _auth_success, interest = _session_counters(
        db_connection, "sess-001"
    )
    assert n_tcpip == 1
    assert interest == 2  # 2 per direct-tcpip request


def test_login_success_sets_auth_success_flag(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    writer.write_event(
        LoginFailed(
            session_id="sess-001",
            username="root",
            password="wrong",
            timestamp=datetime(2024, 1, 15, 10, 30, 5, tzinfo=timezone.utc),
        )
    )
    *_, auth_success_after_fail, interest_after_fail = _session_counters(
        db_connection, "sess-001"
    )
    assert auth_success_after_fail is False
    assert interest_after_fail == 0

    writer.write_event(
        LoginSuccess(
            session_id="sess-001",
            username="root",
            password="toor",
            timestamp=datetime(2024, 1, 15, 10, 30, 6, tzinfo=timezone.utc),
        )
    )
    *_, auth_success_after_success, interest_after_success = _session_counters(
        db_connection, "sess-001"
    )
    assert auth_success_after_success is True
    assert interest_after_success == 3  # 3 for auth_success, once set never re-added

    attempts = db_connection.execute(
        "SELECT n_auth_attempts, n_auth_success FROM sessions WHERE id = 'sess-001'"
    ).fetchone()
    assert attempts == (2, 1)


def test_recount_repairs_sessions_written_by_an_older_release(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """The release being replaced writes logins without touching the new counters."""
    writer.write_event(_connect_event())
    db_connection.execute(
        "UPDATE sessions SET started_at = now() - interval '1 hour';"
        "INSERT INTO auth_attempts (session_id, username, password, success, timestamp)"
        " VALUES ('sess-001', 'a', 'b', false, now()),"
        " ('sess-001', 'a', 'c', true, now() + interval '1 second');"
        "INSERT INTO ssh_clients (session_id, client_version)"
        " VALUES ('sess-001', 'SSH-2.0-Go')"
    )
    db_connection.commit()

    writer.recount_recent()

    row = db_connection.execute(
        "SELECT n_auth_attempts, n_auth_success, client_version FROM sessions"
    ).fetchone()
    assert row == (2, 1, "SSH-2.0-Go")


def test_client_version_is_copied_to_the_session(
    writer: EventWriter, db_connection: DbConn
) -> None:
    writer.write_event(_connect_event())
    writer.write_event(
        ClientVersion(session_id="sess-001", version="SSH-2.0-Go", timestamp=_TS)
    )
    row = db_connection.execute(
        "SELECT client_version FROM sessions WHERE id = 'sess-001'"
    ).fetchone()
    assert row == ("SSH-2.0-Go",)


def test_write_session_closed(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())

    closed = SessionClosed(
        session_id="sess-001",
        timestamp=datetime(2024, 1, 15, 10, 31, 0, tzinfo=timezone.utc),
    )
    writer.write_event(closed)

    row = db_connection.execute(
        "SELECT ended_at FROM sessions WHERE id = %s",
        ("sess-001",),
    ).fetchone()

    assert row is not None
    assert row[0] == datetime(2024, 1, 15, 10, 31, 0, tzinfo=timezone.utc)


def test_write_client_version_then_kex_upserts_one_row(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """version + kex are separate events; each upserts ssh_clients in place."""
    writer.write_event(_connect_event())
    writer.write_event(
        ClientVersion(
            session_id="sess-001",
            version="SSH-2.0-libssh2_1.9.0",
            timestamp=datetime(2024, 1, 15, 10, 30, 1, tzinfo=timezone.utc),
        )
    )
    writer.write_event(
        ClientKex(
            session_id="sess-001",
            hassh="eeca2460550b9ded084ecf2f70a75356",
            hasshAlgorithms="curve25519-sha256;aes128-ctr;hmac-sha2-256;none",
            kexAlgs=["curve25519-sha256", "ecdh-sha2-nistp256"],
            keyAlgs=["ssh-ed25519"],
            encCS=["aes128-ctr", "aes256-ctr"],
            macCS=["hmac-sha2-256"],
            compCS=["none"],
            timestamp=datetime(2024, 1, 15, 10, 30, 1, tzinfo=timezone.utc),
        )
    )

    row = db_connection.execute(
        "SELECT c.client_version, p.hassh, p.kex_algorithms, p.encryption_algorithms "
        "FROM ssh_clients c LEFT JOIN ssh_client_profiles p ON p.id = c.profile_id "
        "WHERE c.session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] == "SSH-2.0-libssh2_1.9.0"  # preserved from the version event
    assert row[1] == "eeca2460550b9ded084ecf2f70a75356"  # set by the kex event
    assert row[2] == "curve25519-sha256,ecdh-sha2-nistp256"
    assert row[3] == "aes128-ctr,aes256-ctr"

    count = db_connection.execute(
        "SELECT count(*) FROM ssh_clients WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert count is not None
    assert count[0] == 1  # upsert merged, did not create a second row


def test_write_client_fingerprint(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    writer.write_event(
        ClientFingerprint(
            session_id="sess-001",
            username="root",
            fingerprint="SHA256:n0tArealKeyFingerprintAAAAAAAAAAAAAAAAAAAAAA",
            type="ssh-ed25519",
            timestamp=datetime(2024, 1, 15, 10, 30, 3, tzinfo=timezone.utc),
        )
    )

    row = db_connection.execute(
        "SELECT username, fingerprint, fingerprint_type"
        " FROM client_fingerprints WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] == "root"
    assert row[1] == "SHA256:n0tArealKeyFingerprintAAAAAAAAAAAAAAAAAAAAAA"
    assert row[2] == "ssh-ed25519"


def test_write_direct_tcpip_request(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    writer.write_event(
        DirectTcpipRequest(
            session_id="sess-001",
            dst_ip="smtp.example.com",
            dst_port=25,
            src_ip="127.0.0.1",
            src_port=40000,
            timestamp=datetime(2024, 1, 15, 10, 30, 4, tzinfo=timezone.utc),
        )
    )

    row = db_connection.execute(
        "SELECT dst_ip, dst_port, src_ip, src_port"
        " FROM direct_tcpip_requests WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] == "smtp.example.com"
    assert row[1] == 25
    assert row[2] == "127.0.0.1"
    assert row[3] == 40000


@pytest.mark.parametrize(
    ("drop_loopback", "expected"),
    [(True, 0), (False, 1)],
)
def test_loopback_session_gated_by_flag(
    db_url: str,
    db_connection: DbConn,
    drop_loopback: bool,
    expected: int,
) -> None:
    """drop_loopback controls whether 127.0.0.1 connections are stored."""
    event = SessionConnect(
        session_id=f"sess-loopback-{drop_loopback}",
        src_ip="127.0.0.1",
        src_port=54321,
        dst_ip="127.0.0.1",
        dst_port=2222,
        protocol="ssh",
        timestamp=datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc),
        sensor="honeypot-01",
    )
    with EventWriter(db_url, drop_loopback=drop_loopback) as w:
        w.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM sessions WHERE id = %s",
        (event.session_id,),
    ).fetchone()

    assert count is not None
    assert count[0] == expected


def test_duplicate_session_ignored(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    event = _connect_event()
    writer.write_event(event)
    writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM sessions WHERE id = %s",
        (event.session_id,),
    ).fetchone()

    assert count is not None
    assert count[0] == 1


# --- Idempotency: same event written twice. See migration
# b8f3e6a1d942_dedupe_child_event_writes.py for the full writeup (why
# this can happen, why (session_id, timestamp) is the fix, and the
# residual-risk analysis). Tested through the real path by
# test_reliability.py::test_retry_replay_is_deduped_by_write_event. ---


def test_duplicate_auth_attempt_is_deduped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    event = LoginFailed(
        session_id="sess-001",
        username="root",
        password="password123",
        timestamp=datetime(2024, 1, 15, 10, 30, 5, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM auth_attempts WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert count is not None
    assert count[0] == 1


def _deduped(kind: str) -> float:
    return (
        REGISTRY.get_sample_value("ingestor_deduped_write_total", {"kind": kind}) or 0.0
    )


def test_duplicate_command_is_deduped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Also proves the dedup is observable, not just silent: a no-op'd
    write increments ingestor_deduped_write_total (writer.py's _execute)."""
    before = _deduped("cmd")
    writer.write_event(_connect_event())
    event = CommandInput(
        session_id="sess-001",
        input="cat /etc/passwd",
        timestamp=datetime(2024, 1, 15, 10, 30, 15, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    writer.write_event(event)

    assert _deduped("cmd") == before + 1

    count = db_connection.execute(
        "SELECT count(*) FROM commands WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert count is not None
    assert count[0] == 1


def test_duplicate_download_is_deduped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    event = FileDownload(
        session_id="sess-001",
        url="http://evil.com/malware.sh",
        outfile="/tmp/malware.sh",
        sha256="e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855",
        timestamp=datetime(2024, 1, 15, 10, 30, 20, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM downloads WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert count is not None
    assert count[0] == 1


def test_duplicate_client_fingerprint_is_deduped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    writer.write_event(_connect_event())
    event = ClientFingerprint(
        session_id="sess-001",
        username="root",
        fingerprint="SHA256:n0tArealKeyFingerprintAAAAAAAAAAAAAAAAAAAAAA",
        type="ssh-ed25519",
        timestamp=datetime(2024, 1, 15, 10, 30, 3, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM client_fingerprints WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()

    assert count is not None
    assert count[0] == 1


def test_duplicate_direct_tcpip_is_deduped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Also proves sessions.n_tcpip does not double-increment: the counter
    update is skipped when the insert's ON CONFLICT no-ops (writer.py's
    `_execute`), not just the row itself."""
    writer.write_event(_connect_event())
    event = DirectTcpipRequest(
        session_id="sess-001",
        dst_ip="smtp.example.com",
        dst_port=25,
        src_ip="127.0.0.1",
        src_port=40000,
        timestamp=datetime(2024, 1, 15, 10, 30, 4, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM direct_tcpip_requests WHERE session_id = %s",
        (event.session_id,),
    ).fetchone()
    assert count is not None
    assert count[0] == 1

    n_tcpip = _session_counters(db_connection, "sess-001")[2]
    assert n_tcpip == 1


def test_two_distinct_commands_same_timestamp_second_is_dropped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Names the accepted tradeoff: this index can't tell a Retry replay
    from two real commands sharing a session and microsecond (e.g. a
    pasted multi-line block) - unlike test_duplicate_*_is_deduped, these
    two events differ in `input`, so dedup here means a real command was
    lost, not that a replay was ignored. Changing this assertion is a
    deliberate dedup-key decision, not a regression fix."""
    writer.write_event(_connect_event())
    ts = datetime(2024, 1, 15, 10, 30, 15, tzinfo=timezone.utc)
    writer.write_event(
        CommandInput(session_id="sess-001", input="whoami", timestamp=ts)
    )
    writer.write_event(CommandInput(session_id="sess-001", input="id", timestamp=ts))

    rows = db_connection.execute(
        "SELECT input FROM commands WHERE session_id = %s",
        ("sess-001",),
    ).fetchall()

    assert [r[0] for r in rows] == ["whoami"]


def test_geo_enrichment_populates_geo_locations(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    # Skip when mmdb files are not present (CI without secrets, fresh clone).
    from src.geoip import _ASN_PATH, _CITY_PATH

    if not _CITY_PATH.exists() or not _ASN_PATH.exists():
        pytest.skip("GeoLite2 mmdb files not available locally")

    event = SessionConnect(
        session_id="sess-geo-001",
        src_ip="8.8.8.8",  # Google DNS, stable: US + ASN 15169
        src_port=54321,
        dst_ip="10.0.0.1",
        dst_port=2222,
        protocol="ssh",
        timestamp=datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc),
        sensor="honeypot-01",
    )
    writer.write_event(event)

    row = db_connection.execute(
        "SELECT country_code, asn, as_org FROM geo_locations WHERE ip = %s",
        (event.src_ip,),
    ).fetchone()

    assert row is not None
    assert row[0] == "US"
    assert row[1] == 15169
    as_org = row[2]
    assert isinstance(as_org, str)
    assert "Google" in as_org


def test_session_closed_orphan_logs_and_skips(
    writer: EventWriter,
    db_connection: DbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """SessionClosed with no prior connect must be a silent no-op + log."""
    closed = SessionClosed(
        session_id="sess-orphan",
        timestamp=datetime(2024, 1, 15, 10, 31, 0, tzinfo=timezone.utc),
    )
    with caplog.at_level("INFO", logger="src.writer"):
        writer.write_event(closed)

    count = db_connection.execute(
        "SELECT count(*) FROM sessions WHERE id = %s",
        ("sess-orphan",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any("orphan session_closed event" in r.message for r in caplog.records)


def test_login_attempt_orphan_caught(
    writer: EventWriter,
    db_connection: DbConn,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """LoginFailed for an unknown session must catch FK violation, not raise.

    Happens at startup mid-stream: tail seeks to EOF, missing the connect.
    Without the FK catch this would crash the retry loop.
    """
    event = LoginFailed(
        session_id="sess-orphan-auth",
        username="root",
        password="x",
        timestamp=datetime(2024, 1, 15, 10, 30, 5, tzinfo=timezone.utc),
    )
    with caplog.at_level("INFO", logger="src.writer"):
        writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM auth_attempts WHERE session_id = %s",
        ("sess-orphan-auth",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any("orphan auth event" in r.message for r in caplog.records)


def test_login_success_orphan_caught(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """LoginSuccess orphan path uses the same catch."""
    event = LoginSuccess(
        session_id="sess-orphan-auth-2",
        username="root",
        password="x",
        timestamp=datetime(2024, 1, 15, 10, 30, 5, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    count = db_connection.execute(
        "SELECT count(*) FROM auth_attempts WHERE session_id = %s",
        ("sess-orphan-auth-2",),
    ).fetchone()
    assert count is not None and count[0] == 0


def test_command_orphan_caught(writer: EventWriter, db_connection: DbConn) -> None:
    event = CommandInput(
        session_id="sess-orphan-cmd",
        input="id",
        timestamp=datetime(2024, 1, 15, 10, 30, 15, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    count = db_connection.execute(
        "SELECT count(*) FROM commands WHERE session_id = %s",
        ("sess-orphan-cmd",),
    ).fetchone()
    assert count is not None and count[0] == 0


def test_download_orphan_caught(writer: EventWriter, db_connection: DbConn) -> None:
    event = FileDownload(
        session_id="sess-orphan-dl",
        url="http://x",
        outfile="/tmp/x",
        sha256="0" * 64,
        timestamp=datetime(2024, 1, 15, 10, 30, 20, tzinfo=timezone.utc),
    )
    writer.write_event(event)
    count = db_connection.execute(
        "SELECT count(*) FROM downloads WHERE session_id = %s",
        ("sess-orphan-dl",),
    ).fetchone()
    assert count is not None and count[0] == 0


def test_geo_failure_preserves_session(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Geo upsert failure rolls back only the enrichment, not the session row."""
    from src import writer as writer_module
    from src.geoip import GeoData

    fake_geo = GeoData(
        country_code="US",
        country="United States",
        city="Test",
        latitude=0.0,
        longitude=0.0,
        asn=0,
        as_org="Test",
    )

    with patch.object(writer_module, "geoip_lookup", return_value=fake_geo):
        with patch(
            "src.writer._UPSERT_GEO",
            "INSERT INTO geo_locations (this_column_does_not_exist) VALUES (1)",
        ):
            event = SessionConnect(
                session_id="sess-geo-fail",
                src_ip="203.0.113.7",
                src_port=44444,
                dst_ip="10.0.0.1",
                dst_port=2222,
                protocol="ssh",
                timestamp=datetime(2024, 1, 15, 10, 30, 0, tzinfo=timezone.utc),
                sensor="honeypot-01",
            )
            writer.write_event(event)

    count = db_connection.execute(
        "SELECT count(*) FROM sessions WHERE id = %s",
        ("sess-geo-fail",),
    ).fetchone()
    assert count is not None and count[0] == 1


def test_pool_check_not_called_per_event(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """ConnectionPool.check() runs at checkout, not per write_event."""
    with patch.object(writer.pool, "check") as mock_check:
        writer.write_event(_connect_event())
    mock_check.assert_not_called()


# --- New-event orphan paths (FK violation -> log + skip, never crash) ---


def test_client_version_orphan_caught(
    writer: EventWriter, db_connection: DbConn, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="src.writer"):
        writer.write_event(
            ClientVersion(
                session_id="sess-orphan-cv", version="SSH-2.0-X", timestamp=_TS
            )
        )
    count = db_connection.execute(
        "SELECT count(*) FROM ssh_clients WHERE session_id = %s",
        ("sess-orphan-cv",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any("orphan client_version event" in r.message for r in caplog.records)


def test_client_kex_orphan_caught(
    writer: EventWriter, db_connection: DbConn, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="src.writer"):
        writer.write_event(
            ClientKex(session_id="sess-orphan-kex", hassh="x", timestamp=_TS)
        )
    count = db_connection.execute(
        "SELECT count(*) FROM ssh_clients WHERE session_id = %s",
        ("sess-orphan-kex",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any("orphan client_kex event" in r.message for r in caplog.records)


def test_client_fingerprint_orphan_caught(
    writer: EventWriter, db_connection: DbConn, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="src.writer"):
        writer.write_event(
            ClientFingerprint(
                session_id="sess-orphan-fp",
                fingerprint="SHA256:x",
                type="ssh-rsa",
                timestamp=_TS,
            )
        )
    count = db_connection.execute(
        "SELECT count(*) FROM client_fingerprints WHERE session_id = %s",
        ("sess-orphan-fp",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any("orphan client_fingerprint event" in r.message for r in caplog.records)


def test_direct_tcpip_orphan_caught(
    writer: EventWriter, db_connection: DbConn, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level("INFO", logger="src.writer"):
        writer.write_event(
            DirectTcpipRequest(
                session_id="sess-orphan-dt",
                dst_ip="10.0.0.1",
                dst_port=25,
                timestamp=_TS,
            )
        )
    count = db_connection.execute(
        "SELECT count(*) FROM direct_tcpip_requests WHERE session_id = %s",
        ("sess-orphan-dt",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any("orphan direct_tcpip event" in r.message for r in caplog.records)


# --- DataError poison-pill path (drop + meter, never retry-loop) ---


def test_direct_tcpip_dst_port_overflow_dropped(
    writer: EventWriter, db_connection: DbConn, caplog: pytest.LogCaptureFixture
) -> None:
    """dst_port overflow is dropped with SQLSTATE logged, not retried."""
    writer.write_event(_connect_event())
    with caplog.at_level("WARNING", logger="src.writer"):
        writer.write_event(
            DirectTcpipRequest(
                session_id="sess-001",
                dst_ip="10.0.0.9",
                dst_port=2**31,  # > INT4 max (2147483647)
                timestamp=_TS,
            )
        )
    count = db_connection.execute(
        "SELECT count(*) FROM direct_tcpip_requests WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert count is not None and count[0] == 0
    assert any(
        "dropping malformed direct_tcpip event" in r.message
        and "sqlstate=" in r.message
        for r in caplog.records
    )


def test_direct_tcpip_destination_ip_enrichment(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Direct-tcpip destination IP literals trigger geo enrichment.

    Hostname destinations and private/reserved ranges are skipped.
    """
    fake_geo = GeoData(
        country_code="DE",
        country="Germany",
        city="Berlin",
        latitude=52.5,
        longitude=13.4,
        asn=12345,
        as_org="Example ISP",
    )

    writer.write_event(_connect_event())

    with patch.object(
        writer_module, "geoip_lookup", return_value=fake_geo
    ) as mock_lookup:
        writer.write_event(
            DirectTcpipRequest(
                session_id="sess-001",
                dst_ip="203.0.113.50",
                dst_port=443,
                src_ip="192.168.1.100",
                src_port=54321,
                timestamp=_TS,
            )
        )
    assert mock_lookup.call_count == 1
    mock_lookup.assert_called_with("203.0.113.50")

    row = db_connection.execute(
        "SELECT country_code, city, asn FROM geo_locations WHERE ip = %s",
        ("203.0.113.50",),
    ).fetchone()
    assert row is not None
    assert row == ("DE", "Berlin", 12345)


def test_direct_tcpip_hostname_destination_skipped(
    writer: EventWriter,
    db_connection: DbConn,
) -> None:
    """Direct-tcpip with hostname destination does not trigger enrichment."""
    writer.write_event(_connect_event())

    with patch.object(writer_module, "geoip_lookup") as mock_lookup:
        writer.write_event(
            DirectTcpipRequest(
                session_id="sess-001",
                dst_ip="smtp.example.net",
                dst_port=25,
                src_ip="192.168.1.100",
                src_port=54321,
                timestamp=_TS,
            )
        )
    assert mock_lookup.call_count == 0

    row = db_connection.execute(
        "SELECT dst_ip FROM direct_tcpip_requests WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] == "smtp.example.net"


def test_direct_tcpip_dest_ip_ttl_cache_honored(writer: EventWriter) -> None:
    """Geo lookup for a destination IP is cached to skip redundant queries."""
    fake_geo = GeoData(
        country_code="US",
        country="United States",
        city=None,
        latitude=None,
        longitude=None,
        asn=15169,
        as_org="Google",
    )

    writer.write_event(_connect_event())

    with patch.object(
        writer_module, "geoip_lookup", return_value=fake_geo
    ) as mock_lookup:
        writer.write_event(
            DirectTcpipRequest(
                session_id="sess-001",
                dst_ip="8.8.8.8",
                dst_port=443,
                timestamp=_TS,
            )
        )
        writer.write_event(
            DirectTcpipRequest(
                session_id="sess-001",
                dst_ip="8.8.8.8",
                dst_port=53,
                timestamp=_TS,
            )
        )
    assert mock_lookup.call_count == 1


# --- Attacker-string length clamps (truncate before INSERT) ---


_CAP_CASES = [
    pytest.param(
        ClientVersion(session_id="sess-001", version="A" * 600, timestamp=_TS),
        "SELECT client_version FROM ssh_clients WHERE session_id = %s",
        writer_module._LEN_CLIENT_VERSION,
        id="client_version",
    ),
    pytest.param(
        ClientKex(session_id="sess-001", hassh="A" * 600, timestamp=_TS),
        "SELECT p.hassh FROM ssh_clients c "
        "JOIN ssh_client_profiles p ON p.id = c.profile_id WHERE c.session_id = %s",
        writer_module._LEN_HASSH,
        id="hassh",
    ),
    pytest.param(
        ClientFingerprint(
            session_id="sess-001", fingerprint="A" * 600, type="ssh-rsa", timestamp=_TS
        ),
        "SELECT fingerprint FROM client_fingerprints WHERE session_id = %s",
        writer_module._LEN_FINGERPRINT,
        id="fingerprint",
    ),
    pytest.param(
        DirectTcpipRequest(
            session_id="sess-001", dst_ip="A" * 600, dst_port=25, timestamp=_TS
        ),
        "SELECT dst_ip FROM direct_tcpip_requests WHERE session_id = %s",
        writer_module._LEN_HOST,
        id="dst_ip",
    ),
    pytest.param(
        LoginFailed(
            session_id="sess-001", username="A" * 300, password="x", timestamp=_TS
        ),
        "SELECT username FROM auth_attempts WHERE session_id = %s",
        writer_module._LEN_USERNAME,
        id="username",
    ),
    pytest.param(
        LoginFailed(
            session_id="sess-001", username="root", password="A" * 300, timestamp=_TS
        ),
        "SELECT password FROM auth_attempts WHERE session_id = %s",
        writer_module._LEN_PASSWORD,
        id="password",
    ),
    pytest.param(
        CommandInput(session_id="sess-001", input="A" * 10_000, timestamp=_TS),
        "SELECT input FROM commands WHERE session_id = %s",
        writer_module._LEN_COMMAND_INPUT,
        id="command_input",
    ),
    pytest.param(
        FileDownload(
            session_id="sess-001",
            url="http://evil.com/" + "A" * 3000,
            outfile="/tmp/x",
            sha256="0" * 64,
            timestamp=_TS,
        ),
        "SELECT url FROM downloads WHERE session_id = %s",
        writer_module._LEN_URL,
        id="download_url",
    ),
    pytest.param(
        FileDownload(
            session_id="sess-001",
            url="http://evil.com/x",
            outfile="/tmp/" + "A" * 1000,
            sha256="0" * 64,
            timestamp=_TS,
        ),
        "SELECT outfile FROM downloads WHERE session_id = %s",
        writer_module._LEN_OUTFILE,
        id="download_outfile",
    ),
]


@pytest.mark.parametrize(("event", "query", "cap"), _CAP_CASES)
def test_attacker_strings_clamped_to_cap(
    writer: EventWriter,
    db_connection: DbConn,
    event: CowrieEvent,
    query: LiteralString,
    cap: int,
) -> None:
    """Over-cap attacker strings are truncated to the column width, not dropped."""
    writer.write_event(_connect_event())
    writer.write_event(event)
    row = db_connection.execute(query, ("sess-001",)).fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, str)
    assert len(value) == cap


def test_kex_algorithm_lists_clamped(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """Attacker-controlled KEXINIT name-lists are capped before the Text column."""
    writer.write_event(_connect_event())
    writer.write_event(
        ClientKex(
            session_id="sess-001", hassh="abc", kexAlgs=["x" * 5000], timestamp=_TS
        )
    )
    row = db_connection.execute(
        "SELECT p.kex_algorithms FROM ssh_clients c "
        "JOIN ssh_client_profiles p ON p.id = c.profile_id WHERE c.session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    value = row[0]
    assert isinstance(value, str)
    assert len(value) == writer_module._LEN_ALGORITHMS


# --- ssh_clients dual-event upsert: order-independent, no clobber ---


def test_kex_then_version_upserts_one_row(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """Reverse arrival (kex first) still merges into one row without clobbering."""
    writer.write_event(_connect_event())
    writer.write_event(
        ClientKex(
            session_id="sess-001",
            hassh="deadbeef",
            kexAlgs=["curve25519-sha256"],
            timestamp=_TS,
        )
    )
    writer.write_event(
        ClientVersion(
            session_id="sess-001", version="SSH-2.0-OpenSSH_9.9", timestamp=_TS
        )
    )
    row = db_connection.execute(
        "SELECT c.client_version, p.hassh, p.kex_algorithms "
        "FROM ssh_clients c LEFT JOIN ssh_client_profiles p ON p.id = c.profile_id "
        "WHERE c.session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] == "SSH-2.0-OpenSSH_9.9"  # version not clobbered by the kex upsert
    assert row[1] == "deadbeef"  # hassh preserved from the kex event
    assert row[2] == "curve25519-sha256"
    count = db_connection.execute(
        "SELECT count(*) FROM ssh_clients WHERE session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert count is not None and count[0] == 1


def test_client_version_only_row(writer: EventWriter, db_connection: DbConn) -> None:
    """version arriving alone leaves the kex columns NULL."""
    writer.write_event(_connect_event())
    writer.write_event(
        ClientVersion(session_id="sess-001", version="SSH-2.0-X", timestamp=_TS)
    )
    row = db_connection.execute(
        "SELECT c.client_version, p.hassh "
        "FROM ssh_clients c LEFT JOIN ssh_client_profiles p ON p.id = c.profile_id "
        "WHERE c.session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] == "SSH-2.0-X"
    assert row[1] is None


def test_client_kex_only_row(writer: EventWriter, db_connection: DbConn) -> None:
    """kex arriving alone leaves client_version NULL."""
    writer.write_event(_connect_event())
    writer.write_event(ClientKex(session_id="sess-001", hassh="cafe", timestamp=_TS))
    row = db_connection.execute(
        "SELECT c.client_version, p.hassh "
        "FROM ssh_clients c LEFT JOIN ssh_client_profiles p ON p.id = c.profile_id "
        "WHERE c.session_id = %s",
        ("sess-001",),
    ).fetchone()
    assert row is not None
    assert row[0] is None
    assert row[1] == "cafe"


def _profile_ids(db_connection: DbConn) -> dict[str, int | None]:
    rows = db_connection.execute(
        "SELECT session_id, profile_id FROM ssh_clients"
    ).fetchall()
    return {str(sid): cast("int | None", pid) for sid, pid in rows}


def test_identical_handshakes_share_one_profile(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """Sessions with the same hassh and algorithm lists point at one profile
    row; a different handshake gets its own."""
    for sid, hassh in (("sess-001", "aa"), ("sess-002", "aa"), ("sess-003", "bb")):
        writer.write_event(_connect_event(sid))
        writer.write_event(
            ClientKex(
                session_id=sid,
                hassh=hassh,
                kexAlgs=["curve25519-sha256"],
                timestamp=_TS,
            )
        )
    ids = _profile_ids(db_connection)
    assert ids["sess-001"] == ids["sess-002"] != ids["sess-003"]
    count = db_connection.execute("SELECT count(*) FROM ssh_client_profiles").fetchone()
    assert count is not None and count[0] == 2


def test_profile_digest_is_the_row_text_md5(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """The migration backfills digests with md5(row(<seven columns>)::text); a
    writer that hashed differently would duplicate every pre-migration profile."""
    writer.write_event(_connect_event())
    writer.write_event(
        ClientKex(
            session_id="sess-001",
            hassh="deadbeef",
            hasshAlgorithms="a;b;c;d",
            kexAlgs=["k1", "k2"],
            keyAlgs=["rsa"],
            encCS=["aes"],
            macCS=["hmac"],
            compCS=["none"],
            timestamp=_TS,
        )
    )
    row = db_connection.execute(
        "SELECT digest = md5(row(hassh, hassh_algorithms, kex_algorithms, "
        "key_algorithms, encryption_algorithms, mac_algorithms, "
        "compression_algorithms)::text) FROM ssh_client_profiles"
    ).fetchone()
    assert row is not None and row[0] is True


def test_a_kex_replay_keeps_one_profile(
    writer: EventWriter, db_connection: DbConn
) -> None:
    """Retry may deliver the same kex twice: still one profile, one link."""
    writer.write_event(_connect_event())
    kex = ClientKex(session_id="sess-001", hassh="cafe", timestamp=_TS)
    writer.write_event(kex)
    writer.write_event(kex)
    count = db_connection.execute("SELECT count(*) FROM ssh_client_profiles").fetchone()
    assert count is not None and count[0] == 1
    assert _profile_ids(db_connection)["sess-001"] is not None


# --- Unhandled eventids are counted as dropped, not silently swallowed ---


def _dropped(reason: str) -> float:
    return (
        REGISTRY.get_sample_value("ingestor_events_dropped_total", {"reason": reason})
        or 0.0
    )


def test_unhandled_eventid_counted_as_dropped(writer: EventWriter) -> None:
    """Parsed events without a write_event case are counted as dropped."""
    before = _dropped("unhandled_eventid")
    writer.write_event(
        ClientSize(session_id="sess-001", width=80, height=24, timestamp=_TS)
    )
    assert _dropped("unhandled_eventid") == before + 1


# --- Geo upsert TTL gate: repeat connects from one IP skip the round trip ---


def _fake_geo():
    """Return a fixed GeoData for test mocking."""
    from src.geoip import GeoData

    return GeoData(
        country_code="US",
        country="United States",
        city="Test",
        latitude=0.0,
        longitude=0.0,
        asn=0,
        as_org="Test",
    )


def test_second_connect_same_ip_skips_geo_upsert(writer: EventWriter) -> None:
    """Repeat connect from the same IP within the TTL window doesn't re-upsert."""
    with patch.object(
        writer_module, "geoip_lookup", return_value=_fake_geo()
    ) as mock_lookup:
        writer.write_event(
            SessionConnect(
                session_id="sess-geo-ttl-1",
                src_ip="198.51.100.9",
                src_port=1111,
                dst_ip="10.0.0.1",
                dst_port=2222,
                protocol="ssh",
                timestamp=_TS,
                sensor="honeypot-01",
            )
        )
        writer.write_event(
            SessionConnect(
                session_id="sess-geo-ttl-2",
                src_ip="198.51.100.9",
                src_port=2222,
                dst_ip="10.0.0.1",
                dst_port=2222,
                protocol="ssh",
                timestamp=_TS,
                sensor="honeypot-01",
            )
        )
    assert mock_lookup.call_count == 1


def test_connect_from_different_ip_still_upserts_geo(writer: EventWriter) -> None:
    """A different source IP is not suppressed by another IP's TTL entry."""
    with patch.object(
        writer_module, "geoip_lookup", return_value=_fake_geo()
    ) as mock_lookup:
        writer.write_event(
            SessionConnect(
                session_id="sess-geo-ttl-3",
                src_ip="198.51.100.20",
                src_port=1111,
                dst_ip="10.0.0.1",
                dst_port=2222,
                protocol="ssh",
                timestamp=_TS,
                sensor="honeypot-01",
            )
        )
        writer.write_event(
            SessionConnect(
                session_id="sess-geo-ttl-4",
                src_ip="198.51.100.21",
                src_port=2222,
                dst_ip="10.0.0.1",
                dst_port=2222,
                protocol="ssh",
                timestamp=_TS,
                sensor="honeypot-01",
            )
        )
    assert mock_lookup.call_count == 2
