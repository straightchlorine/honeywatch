"""Persist cowrie events to PostgreSQL, with defensive isolation and truncation."""

from __future__ import annotations

import ipaddress
import logging
import re
import time
from types import TracebackType
from typing import Any, LiteralString, Self

import psycopg
from psycopg_pool import ConnectionPool

from src import metrics
from src.events import (
    ClientFingerprint,
    ClientKex,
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
from src.geoip import lookup as geoip_lookup
from src.sanitize import truncate

# Mirrors VARCHAR(N) in api/src/models/
_LEN_SESSION_ID = 64
_LEN_PROTOCOL = 16
_LEN_SENSOR = 64
_LEN_USERNAME = 256
_LEN_PASSWORD = 256
_LEN_COMMAND_INPUT = 8192
_LEN_URL = 2048
_LEN_OUTFILE = 512
_LEN_SHA256 = 64
_LEN_COUNTRY_CODE = 2
_LEN_COUNTRY = 128
_LEN_CITY = 128
_LEN_AS_ORG = 256
_LEN_CLIENT_VERSION = 256
_LEN_HASSH = 64
_LEN_HASSH_ALGORITHMS = 1024
_LEN_FINGERPRINT = 512
_LEN_FINGERPRINT_TYPE = 64
_LEN_HOST = 256
# kex/key/enc/mac/compression lists land in unbounded Text columns, but the
# attacker controls the pre-auth KEXINIT name-lists, so cap them defensively
# (hassh_algorithms is separately VARCHAR(1024)-capped via _LEN_HASSH_ALGORITHMS).
_LEN_ALGORITHMS = 4096

# Geo/ASN data does not change within an hour, so a repeat connect from the
# same IP (the dominant honeypot traffic pattern - botnets reconnect from
# the same source repeatedly) can skip the geo upsert round trip entirely.
# A missed refresh just means slightly stale enrichment, which is harmless.
_GEO_UPSERT_TTL_SECONDS = 3600
# Cap on the in-process last-upsert tracker so it can't grow unbounded
# against a botnet with many distinct source IPs.
_GEO_UPSERT_CACHE_CAP = 10_000

# Metric label guard: only a real alpha-2 code may become a label value, so a
# malformed mmdb entry can't inflate the label set.
_COUNTRY_RE = re.compile(r"[A-Z]{2}")

logger = logging.getLogger(__name__)


def _country_label(code: str | None) -> str:
    """Return `code` if it is exactly two uppercase ASCII letters, else 'unknown'."""
    if code is not None and _COUNTRY_RE.fullmatch(code):
        return code
    return "unknown"


def _is_loopback(src_ip: str | None) -> bool:
    """Return True if `src_ip` parses as a loopback IP address.

    Args:
        src_ip: IP string or None.

    Returns:
        True for loopback addresses; False for None, empty, or unparseable input.
    """
    if not src_ip:
        return False
    try:
        return ipaddress.ip_address(src_ip).is_loopback
    except ValueError:
        return False


_INSERT_SESSION = """
    INSERT INTO sessions
        (id, src_ip, src_port, dst_ip, dst_port,
         protocol, started_at, sensor)
    VALUES
        (%(id)s, %(src_ip)s, %(src_port)s, %(dst_ip)s,
         %(dst_port)s, %(protocol)s, %(started_at)s, %(sensor)s)
    ON CONFLICT (id) DO NOTHING
"""

_UPDATE_SESSION_CLOSED = """
    UPDATE sessions SET ended_at = %(ended_at)s WHERE id = %(id)s
"""
# Pure UPDATE, no upsert. Rationale: postgres validates the INSERT row
# (including NOT NULL constraints on src_ip/src_port) before evaluating
# ON CONFLICT, so an upsert with partial columns blows up.
# If no connect event this session, silently skip the close - no half-empty rows.

# ON CONFLICT DO NOTHING on (session_id, timestamp): Retry (reliability.py)
# re-runs a write whose transaction actually committed if the client only
# saw the acknowledgment fail (psycopg.Error), and the retried call carries
# the identical event - same timestamp, down to the microsecond cowrie
# stamps it with.
_INSERT_AUTH_ATTEMPT = """
    INSERT INTO auth_attempts (session_id, username, password, success, timestamp)
    VALUES (%(session_id)s, %(username)s, %(password)s, %(success)s, %(timestamp)s)
    ON CONFLICT (session_id, timestamp) DO NOTHING
"""

_INSERT_COMMAND = """
    INSERT INTO commands (session_id, input, success, timestamp)
    VALUES (%(session_id)s, %(input)s, %(success)s, %(timestamp)s)
    ON CONFLICT (session_id, timestamp) DO NOTHING
"""

_INSERT_DOWNLOAD = """
    INSERT INTO downloads (session_id, url, outfile, sha256, timestamp)
    VALUES (%(session_id)s, %(url)s, %(outfile)s, %(sha256)s, %(timestamp)s)
    ON CONFLICT (session_id, timestamp) DO NOTHING
"""

_UPSERT_GEO = """
    INSERT INTO geo_locations
        (ip, country_code, country, city, latitude, longitude,
         asn, as_org, last_updated)
    VALUES
        (%(ip)s, %(country_code)s, %(country)s, %(city)s, %(latitude)s,
         %(longitude)s, %(asn)s, %(as_org)s, now())
    ON CONFLICT (ip) DO UPDATE SET
        country_code = EXCLUDED.country_code,
        country      = EXCLUDED.country,
        city         = EXCLUDED.city,
        latitude     = EXCLUDED.latitude,
        longitude    = EXCLUDED.longitude,
        asn          = EXCLUDED.asn,
        as_org       = EXCLUDED.as_org,
        last_updated = now()
"""

# Two events populate ssh_clients; each upserts only its own columns so it
# never overwrites the other's (version and kex arrive as separate events).
# The handshake is stored once per distinct value in ssh_client_profiles.

# Profile another writer commits between the insert and the lookup leaves
# profile_id NULL for that one session.
_UPSERT_SSH_CLIENT_VERSION = """
    INSERT INTO ssh_clients (session_id, client_version)
    VALUES (%(session_id)s, %(client_version)s)
    ON CONFLICT (session_id) DO UPDATE SET
        client_version = EXCLUDED.client_version
"""

_UPSERT_SSH_CLIENT_KEX = """
    WITH k AS (
        SELECT %(hassh)s::varchar(64) AS hassh,
               %(hassh_algorithms)s::varchar(1024) AS hassh_algorithms,
               %(kex_algorithms)s::text AS kex_algorithms,
               %(key_algorithms)s::text AS key_algorithms,
               %(encryption_algorithms)s::text AS encryption_algorithms,
               %(mac_algorithms)s::text AS mac_algorithms,
               %(compression_algorithms)s::text AS compression_algorithms
    ),
    d AS (SELECT md5(row(k.*)::text) AS digest, k.* FROM k),
    made AS (
        INSERT INTO ssh_client_profiles
            (digest, hassh, hassh_algorithms, kex_algorithms, key_algorithms,
             encryption_algorithms, mac_algorithms, compression_algorithms)
        SELECT * FROM d
        ON CONFLICT (digest) DO NOTHING
        RETURNING id
    )
    INSERT INTO ssh_clients (session_id, profile_id)
    VALUES (
        %(session_id)s,
        COALESCE(
            (SELECT id FROM made),
            (SELECT p.id FROM ssh_client_profiles p JOIN d USING (digest))
        )
    )
    ON CONFLICT (session_id) DO UPDATE SET profile_id = EXCLUDED.profile_id
"""

_INSERT_CLIENT_FINGERPRINT = """
    INSERT INTO client_fingerprints
        (session_id, username, fingerprint, fingerprint_type, timestamp)
    VALUES
        (%(session_id)s, %(username)s, %(fingerprint)s,
         %(fingerprint_type)s, %(timestamp)s)
    ON CONFLICT (session_id, timestamp) DO NOTHING
"""

_INSERT_DIRECT_TCPIP = """
    INSERT INTO direct_tcpip_requests
        (session_id, dst_ip, dst_port, src_ip, src_port, timestamp)
    VALUES
        (%(session_id)s, %(dst_ip)s, %(dst_port)s,
         %(src_ip)s, %(src_port)s, %(timestamp)s)
    ON CONFLICT (session_id, timestamp) DO NOTHING
"""

# Sessions explorer sort/filter counters (dashboard/REDESIGN_PLAN.md section
# 6.5). Run in the same transaction as the child-row insert below, so they
# never drift from the rows they count; no DB triggers, so the write path
# stays visible here and testable.
_INCR_N_COMMANDS = (
    "UPDATE sessions SET n_commands = n_commands + 1 WHERE id = %(session_id)s"
)
_INCR_N_DOWNLOADS = (
    "UPDATE sessions SET n_downloads = n_downloads + 1 WHERE id = %(session_id)s"
)
_INCR_N_TCPIP = "UPDATE sessions SET n_tcpip = n_tcpip + 1 WHERE id = %(session_id)s"
_INCR_N_AUTH_FAILED = (
    "UPDATE sessions SET n_auth_attempts = n_auth_attempts + 1 "
    "WHERE id = %(session_id)s"
)
_INCR_N_AUTH_SUCCESS = (
    "UPDATE sessions SET n_auth_attempts = n_auth_attempts + 1, "
    "n_auth_success = n_auth_success + 1, auth_success = true "
    "WHERE id = %(session_id)s"
)
_COPY_CLIENT_VERSION = (
    "UPDATE sessions s SET client_version = c.client_version "
    "FROM ssh_clients c WHERE s.id = %(session_id)s AND c.session_id = s.id"
)

# Sessions written by a release that did not keep these columns: the one still running
# while the migration that added them ran, or one that was rolled back to.
_RECOUNT_RECENT = """
    UPDATE sessions s
    SET n_auth_attempts = x.n, n_auth_success = x.ok, client_version = x.version
    FROM (
        SELECT r.id, COUNT(a.session_id) AS n,
               COUNT(*) FILTER (WHERE a.success) AS ok,
               MAX(c.client_version) AS version
        FROM sessions r
        LEFT JOIN auth_attempts a ON a.session_id = r.id
        LEFT JOIN ssh_clients c ON c.session_id = r.id
        WHERE r.started_at > now() - interval '7 days'
        GROUP BY r.id
    ) x
    WHERE x.id = s.id
      AND s.started_at > now() - interval '7 days'
      AND (s.n_auth_attempts, s.n_auth_success, s.client_version)
          IS DISTINCT FROM (x.n, x.ok, x.version)
"""


class EventWriter:
    """Persists the subset of cowrie events we care about to PostgreSQL.

    Events not matched below (e.g. `cowrie.client.size`, `cowrie.log.open`)
    are dropped and counted via `events_dropped_total{reason="unhandled_eventid"}`
    - they are not persisted anywhere, so that counter is the only record of
    them.
    """

    def __init__(self, conninfo: str, *, drop_loopback: bool = True) -> None:
        # `check=` runs on every checkout
        self.pool = ConnectionPool(
            conninfo, open=False, check=ConnectionPool.check_connection
        )
        self._drop_loopback = drop_loopback

        # ip -> (time.monotonic() of the last successful geo upsert, country
        # label), so a connect that skips the lookup still has its country.
        # No lock needed: EventWriter is driven by a single consumer thread.
        self._geo_upserted_at: dict[str, tuple[float, str]] = {}

    def __enter__(self) -> Self:
        self.pool.open()
        self.pool.wait()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.pool.close()

    def write_event(self, event: CowrieEvent) -> None:
        """Persist a cowrie event to PostgreSQL.

        Args:
            event: The parsed cowrie event.

        Note:
            Events not matched by the dispatch table below are counted as
            dropped (`events_dropped_total{reason="unhandled_eventid"}`) and
            are not persisted anywhere.
        """
        match event:
            case SessionConnect():
                self._write_session_connect(event)
            case LoginSuccess() | LoginFailed():
                self._write_login_attempt(event)
            case CommandInput():
                self._write_command(event)
            case FileDownload():
                self._write_download(event)
            case FileDownloadFailed():
                self._write_download_failed(event)
            case SessionClosed():
                self._write_session_closed(event)
            case ClientVersion():
                self._write_client_version(event)
            case ClientKex():
                self._write_client_kex(event)
            case ClientFingerprint():
                self._write_client_fingerprint(event)
            case DirectTcpipRequest():
                self._write_direct_tcpip(event)
            case _:
                # Cardinality-bounded: label is a fixed string, not the
                # eventid, so an attacker can't inflate the label set. The
                # eventid itself goes to the log for humans debugging.
                metrics.events_dropped_total.labels(reason="unhandled_eventid").inc()
                logger.debug("dropping unhandled eventid=%s", event.eventid)

    def recount_recent(self) -> None:
        """Repair the login counters of the last week. Run before consuming events."""
        try:
            with self.pool.connection() as conn:
                cur = conn.execute(_RECOUNT_RECENT)
            logger.info("recounted %d recent sessions", cur.rowcount)
        except psycopg.Error:
            logger.warning("recount of recent sessions failed", exc_info=True)

    def _write_session_connect(self, event: SessionConnect) -> None:
        # Suppress cowrie's docker-compose healthcheck dials.
        # They must not contribute to the counts or pollute stats.
        if self._drop_loopback and _is_loopback(event.src_ip):
            return

        # Two transactions:
        # - session insert is durable;
        # - geo upsert is best-effort and never rolls back the session row
        with self.pool.connection() as conn:
            try:
                with conn.transaction():
                    cur = conn.execute(
                        _INSERT_SESSION,
                        {
                            "id": truncate(event.session_id, _LEN_SESSION_ID),
                            "src_ip": event.src_ip,
                            "src_port": event.src_port,
                            "dst_ip": event.dst_ip,
                            "dst_port": event.dst_port,
                            "protocol": truncate(event.protocol, _LEN_PROTOCOL),
                            "started_at": event.timestamp,
                            "sensor": truncate(event.sensor, _LEN_SENSOR),
                        },
                    )
            except psycopg.errors.DataError as exc:
                self._drop_bad_event("session_connect", event.session_id, exc)
                return

            country = self._enrich_geo(conn, event.src_ip)

            # rowcount 0 is a replayed or duplicate connect: already counted.
            if cur.rowcount != 0:
                metrics.attack_events_total.labels(type="session").inc()
                metrics.sessions_by_country_total.labels(country=country).inc()

    def _enrich_geo(self, conn: psycopg.Connection[Any], src_ip: str) -> str:
        """Upsert geo for `src_ip` (TTL-gated, best-effort); return its country."""
        now = time.monotonic()
        cached = self._geo_upserted_at.get(src_ip)
        if cached is not None and now - cached[0] < _GEO_UPSERT_TTL_SECONDS:
            # Same IP was upserted recently (repeat botnet connects are
            # the dominant traffic pattern here) - skip the geo lookup
            # and DB round trip entirely.
            return cached[1]

        try:
            geo = geoip_lookup(src_ip)
        except Exception:
            # geoip.lookup is documented as never-raise, but isolate from
            # session-write outcome defensively.
            logger.warning(
                "geoip lookup raised for %s; continuing without enrichment",
                src_ip,
                exc_info=True,
            )
            geo = None
        if geo is None:
            return "unknown"
        country = _country_label(geo.country_code)
        try:
            with conn.transaction():
                conn.execute(
                    _UPSERT_GEO,
                    {
                        "ip": src_ip,
                        "country_code": truncate(geo.country_code, _LEN_COUNTRY_CODE),
                        "country": truncate(geo.country, _LEN_COUNTRY),
                        "city": truncate(geo.city, _LEN_CITY),
                        "latitude": geo.latitude,
                        "longitude": geo.longitude,
                        "asn": geo.asn,
                        "as_org": truncate(geo.as_org, _LEN_AS_ORG),
                    },
                )
        except psycopg.Error:
            metrics.geo_upsert_failures_total.inc()
            logger.warning(
                "geo upsert failed for %s; session row preserved",
                src_ip,
                exc_info=True,
            )
            return country

        # Only recorded after a successful upsert - a failed one must
        # not suppress the retry on the next connect from this IP.
        # Whole-dict flush at cap to prevent unbounded memory growth.
        if len(self._geo_upserted_at) >= _GEO_UPSERT_CACHE_CAP:
            self._geo_upserted_at.clear()
        self._geo_upserted_at[src_ip] = (now, country)
        return country

    def _execute(
        self,
        kind: str,
        session_id: str,
        sql: LiteralString,
        params: dict[str, Any],
        *,
        counter_sql: LiteralString | None = None,
        attack_type: str | None = None,
    ) -> None:
        """Run one INSERT/UPSERT, isolating the orphan and poison-event cases.

        Shared by every `_write_*` method whose only failure modes are "no
        parent session row yet" (FK violation) and "Postgres rejected the
        value" (DataError). `_write_session_connect` and
        `_write_session_closed` have their own control flow (two
        transactions / rowcount check) and don't go through here.

        `counter_sql`, when given, runs in the same pooled-connection
        transaction as the insert (psycopg commits on a clean `with` exit,
        rolls back on the exceptions caught below) - the child row and its
        session counter always land or fail together. It only ever targets
        `session_id`, which the insert above already proved exists via FK.
        Skipped when the insert's `ON CONFLICT DO NOTHING` no-ops (a
        `Retry`-replayed write, see `_INSERT_COMMAND` et al.), so a
        deduped row can't still double-bump its counter.

        `attack_type` (a fixed metric label, never attacker data) is counted
        only once a new row is committed, so replays never double-count.
        """
        try:
            with self.pool.connection() as conn:
                cur = conn.execute(sql, params)
                inserted = cur.rowcount != 0
                if not inserted:
                    self._log_deduped(kind, session_id)
                elif counter_sql is not None:
                    conn.execute(counter_sql, {"session_id": params["session_id"]})
            if inserted and attack_type is not None:
                metrics.attack_events_total.labels(type=attack_type).inc()
        except psycopg.errors.ForeignKeyViolation:
            self._log_orphan(kind, session_id)
        except psycopg.errors.DataError as exc:
            self._drop_bad_event(kind, session_id, exc)

    def _write_login_attempt(self, event: LoginSuccess | LoginFailed) -> None:
        success = isinstance(event, LoginSuccess)
        self._execute(
            "auth",
            event.session_id,
            _INSERT_AUTH_ATTEMPT,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "username": truncate(event.username, _LEN_USERNAME),
                "password": truncate(event.password, _LEN_PASSWORD),
                "success": success,
                "timestamp": event.timestamp,
            },
            counter_sql=_INCR_N_AUTH_SUCCESS if success else _INCR_N_AUTH_FAILED,
            attack_type="login_success" if success else "login_failed",
        )

    def _write_command(self, event: CommandInput) -> None:
        self._execute(
            "cmd",
            event.session_id,
            _INSERT_COMMAND,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "input": truncate(event.input, _LEN_COMMAND_INPUT),
                "success": True,
                "timestamp": event.timestamp,
            },
            counter_sql=_INCR_N_COMMANDS,
            attack_type="command",
        )

    def _write_download(self, event: FileDownload) -> None:
        self._execute(
            "download",
            event.session_id,
            _INSERT_DOWNLOAD,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "url": truncate(event.url, _LEN_URL),
                "outfile": truncate(event.outfile, _LEN_OUTFILE),
                "sha256": truncate(event.sha256, _LEN_SHA256),
                "timestamp": event.timestamp,
            },
            counter_sql=_INCR_N_DOWNLOADS,
            attack_type="download",
        )

    def _write_download_failed(self, event: FileDownloadFailed) -> None:
        """A fetch the attacker attempted but that captured no file.

        Stored for the URL alone (the only place cowrie records intended
        payload sources). `sha256 IS NULL` marks failures and gates the
        Payloads specimen queries.
        """
        self._execute(
            "download_failed",
            event.session_id,
            _INSERT_DOWNLOAD,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "url": truncate(event.url, _LEN_URL),
                "outfile": None,
                "sha256": None,
                "timestamp": event.timestamp,
            },
        )

    def _write_session_closed(self, event: SessionClosed) -> None:
        with self.pool.connection() as conn:
            try:
                cur = conn.execute(
                    _UPDATE_SESSION_CLOSED,
                    {
                        "id": truncate(event.session_id, _LEN_SESSION_ID),
                        "ended_at": event.timestamp,
                    },
                )
            except psycopg.errors.DataError as exc:
                self._drop_bad_event("session_closed", event.session_id, exc)
                return
            if cur.rowcount == 0:
                self._log_orphan("session_closed", event.session_id)

    def _write_client_version(self, event: ClientVersion) -> None:
        self._execute(
            "client_version",
            event.session_id,
            _UPSERT_SSH_CLIENT_VERSION,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "client_version": truncate(event.version, _LEN_CLIENT_VERSION),
            },
            counter_sql=_COPY_CLIENT_VERSION,
        )

    def _write_client_kex(self, event: ClientKex) -> None:
        def _join(values: list[str]) -> str | None:
            return truncate(",".join(values), _LEN_ALGORITHMS) if values else None

        self._execute(
            "client_kex",
            event.session_id,
            _UPSERT_SSH_CLIENT_KEX,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "hassh": truncate(event.hassh, _LEN_HASSH),
                "hassh_algorithms": truncate(
                    event.hasshAlgorithms, _LEN_HASSH_ALGORITHMS
                ),
                "kex_algorithms": _join(event.kexAlgs),
                "key_algorithms": _join(event.keyAlgs),
                "encryption_algorithms": _join(event.encCS),
                "mac_algorithms": _join(event.macCS),
                "compression_algorithms": _join(event.compCS),
            },
        )

    def _write_client_fingerprint(self, event: ClientFingerprint) -> None:
        self._execute(
            "client_fingerprint",
            event.session_id,
            _INSERT_CLIENT_FINGERPRINT,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "username": truncate(event.username, _LEN_USERNAME),
                "fingerprint": truncate(event.fingerprint, _LEN_FINGERPRINT),
                "fingerprint_type": truncate(event.type, _LEN_FINGERPRINT_TYPE),
                "timestamp": event.timestamp,
            },
        )

    def _write_direct_tcpip(self, event: DirectTcpipRequest) -> None:
        self._execute(
            "direct_tcpip",
            event.session_id,
            _INSERT_DIRECT_TCPIP,
            {
                "session_id": truncate(event.session_id, _LEN_SESSION_ID),
                "dst_ip": truncate(event.dst_ip, _LEN_HOST),
                "dst_port": event.dst_port,
                "src_ip": truncate(event.src_ip, _LEN_HOST),
                "src_port": event.src_port,
                "timestamp": event.timestamp,
            },
            counter_sql=_INCR_N_TCPIP,
        )

        # Enrich destination IP if it parses as a public IP literal, using
        # the same TTL cache as session connects to avoid repeat lookups.
        if not event.dst_ip:
            return
        try:
            ipaddress.ip_address(event.dst_ip)
        except ValueError:
            return

        now = time.monotonic()
        cached = self._geo_upserted_at.get(event.dst_ip)
        if cached is not None and now - cached[0] < _GEO_UPSERT_TTL_SECONDS:
            return

        try:
            geo = geoip_lookup(event.dst_ip)
        except Exception:
            logger.warning(
                "geoip lookup raised for tcpip dest %s; continuing without enrichment",
                event.dst_ip,
                exc_info=True,
            )
            geo = None
        if geo is None:
            return
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    conn.execute(
                        _UPSERT_GEO,
                        {
                            "ip": event.dst_ip,
                            "country_code": truncate(
                                geo.country_code, _LEN_COUNTRY_CODE
                            ),
                            "country": truncate(geo.country, _LEN_COUNTRY),
                            "city": truncate(geo.city, _LEN_CITY),
                            "latitude": geo.latitude,
                            "longitude": geo.longitude,
                            "asn": geo.asn,
                            "as_org": truncate(geo.as_org, _LEN_AS_ORG),
                        },
                    )
        except psycopg.Error:
            metrics.geo_upsert_failures_total.inc()
            logger.warning(
                "geo upsert failed for tcpip dest %s; request row preserved",
                event.dst_ip,
                exc_info=True,
            )
            return
        if len(self._geo_upserted_at) >= _GEO_UPSERT_CACHE_CAP:
            self._geo_upserted_at.clear()
        self._geo_upserted_at[event.dst_ip] = (now, _country_label(geo.country_code))

    @staticmethod
    def _log_orphan(kind: str, session_id: str) -> None:
        """Log + meter an event whose session row never landed."""
        metrics.orphan_event_total.labels(kind=kind).inc()
        logger.info("orphan %s event for session_id=%s", kind, session_id)

    @staticmethod
    def _log_deduped(kind: str, session_id: str) -> None:
        """Log + meter a write the (session_id, timestamp) index rejected."""
        metrics.deduped_write_total.labels(kind=kind).inc()
        logger.info("deduped %s event for session_id=%s", kind, session_id)

    @staticmethod
    def _drop_bad_event(kind: str, session_id: str, exc: psycopg.Error) -> None:
        """Skip a poison event to prevent infinite replay in retry/fuse loop.

        Logs SQLSTATE only (never exc_info) to avoid smuggling unsanitized
        attacker bytes into log sinks via the DataError message.
        """
        metrics.events_dropped_total.labels(reason="db_data_error").inc()
        logger.warning(
            "dropping malformed %s event for session_id=%s sqlstate=%s",
            kind,
            session_id,
            getattr(exc, "sqlstate", "-"),
        )
