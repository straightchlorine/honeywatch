"""Per-country and per-network attack breakdowns (Countries page)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import BigInteger, ColumnElement, cast, func, nulls_last, select, true
from sqlalchemy.orm import Session as DbSession

from src.models.geo_location import GeoLocation
from src.models.session import Session
from src.services.stats.activity import activity
from src.services.stats.common import (
    DEFAULT_TOP_N,
    UNKNOWN_COUNTRY,
    country_match,
    require_one_of,
    sessions_per_ip,
)
from src.services.stats.credentials import top_credentials
from src.services.stats.map_deck import map_cities
from src.services.types import (
    CountriesDict,
    CountryAsnDict,
    CountryDetailDict,
    CountryRowDict,
    TopCountryDict,
)

# Drawer bundle sub-lists stay short - it is a summary panel, not a leaderboard page.
DRAWER_TOP_N = 5

VALID_COUNTRY_SORTS = frozenset({"sessions", "ips", "attempts", "success_rate"})

UNKNOWN_COUNTRY_NAME = "Unknown"


def _direction(col: ColumnElement[Any], resolved_order: str) -> ColumnElement[Any]:
    """asc()/desc() for one column; every sort key routes through this so the
    four order_by branches cannot drift apart."""
    return col.asc() if resolved_order == "asc" else col.desc()


def top_countries(db: DbSession, top_n: int = DEFAULT_TOP_N) -> list[TopCountryDict]:
    """Top-N countries by session count; unresolved IPs use UNKNOWN_COUNTRY."""
    per_ip = sessions_per_ip()
    country_code = func.coalesce(GeoLocation.country_code, UNKNOWN_COUNTRY).label(
        "country_code"
    )
    country = func.coalesce(GeoLocation.country, UNKNOWN_COUNTRY_NAME).label("country")
    count = cast(func.sum(per_ip.c.cnt), BigInteger).label("count")
    rows = db.execute(
        select(country_code, country, count)
        .select_from(per_ip)
        .outerjoin(GeoLocation, GeoLocation.ip == per_ip.c.src_ip)
        .group_by(country_code, country)
        .order_by(count.desc())
        .limit(top_n)
    ).all()
    return [{"country_code": r[0], "country": r[1], "count": r[2]} for r in rows]


def country_breakdown(
    db: DbSession,
    sort: str = "sessions",
    top_n: int = DEFAULT_TOP_N,
    order: str | None = None,
) -> CountriesDict:
    """Top-N countries ranked by sort key; countries with no attempts sort last on
    success_rate. All four sort keys default to descending; order= overrides it."""
    require_one_of(sort, VALID_COUNTRY_SORTS, "sort")

    # Pre-aggregate per src_ip to reduce geo join cardinality.
    per_ip = sessions_per_ip()
    country_code = func.coalesce(GeoLocation.country_code, UNKNOWN_COUNTRY).label(
        "country_code"
    )
    country = func.coalesce(GeoLocation.country, UNKNOWN_COUNTRY_NAME).label("country")
    sessions = cast(func.sum(per_ip.c.cnt), BigInteger).label("sessions")
    distinct_ips = func.count().label("distinct_ips")
    attempts = cast(func.sum(per_ip.c.attempts), BigInteger).label("attempts")
    successful = cast(func.sum(per_ip.c.successful), BigInteger).label("successful")

    # NULL for a country without attempts;
    # nulls_last() keeps those last in BOTH directions
    rate_order = successful * 1.0 / func.nullif(attempts, 0)
    resolved_order = order or "desc"  # all four keys default desc
    order_by = {
        "sessions": _direction(sessions, resolved_order),
        "ips": _direction(distinct_ips, resolved_order),
        "attempts": _direction(attempts, resolved_order),
        "success_rate": nulls_last(_direction(rate_order, resolved_order)),
    }[sort]

    rows = db.execute(
        select(country_code, country, sessions, distinct_ips, attempts, successful)
        .select_from(per_ip)
        .outerjoin(GeoLocation, GeoLocation.ip == per_ip.c.src_ip)
        .group_by(country_code, country)
        # sessions, then country_code, as stable tiebreakers for equal-rank rows.
        .order_by(order_by, sessions.desc(), country_code)
    ).all()

    countries: list[CountryRowDict] = []
    for r in rows[:top_n]:
        att = r.attempts
        countries.append(
            {
                "country_code": r.country_code,
                "country": r.country,
                "sessions": r.sessions,
                "distinct_ips": r.distinct_ips,
                "attempts": att,
                "successful": r.successful,
                "success_rate": round(r.successful / att * 100, 2) if att else None,
            }
        )

    # Header counters must span all countries, not just the top-N page.
    total = sum(r.sessions for r in rows)
    resolved = [r for r in rows if r.country_code != UNKNOWN_COUNTRY]
    return {
        "countries": countries,
        "total_countries": len({r.country_code for r in resolved}),
        "geo_resolved_pct": (
            round(sum(r.sessions for r in resolved) / total * 100, 2) if total else None
        ),
    }


def country_asns(
    db: DbSession, country: str | None = None, top_n: int = DEFAULT_TOP_N
) -> list[CountryAsnDict]:
    """Top-N source networks (ASN / org) by session count.

    `country` scopes to one alpha-2 code or UNKNOWN_COUNTRY. No country_code
    is returned for an ASN because GeoLite2 has no notion of ASN's real country,
    and modal geolocation is meaningless when filtered to a single country.
    """
    per_ip = (
        select(func.count().label("cnt"))
        .where(Session.src_ip == GeoLocation.ip)
        .correlate(GeoLocation)
        .lateral("per_ip")
    )
    sessions = cast(func.sum(per_ip.c.cnt), BigInteger).label("sessions")
    distinct_ips = func.count().label("distinct_ips")
    stmt = (
        select(GeoLocation.asn, GeoLocation.as_org, sessions, distinct_ips)
        .select_from(GeoLocation)
        .join(per_ip, true())
        .where(GeoLocation.asn.isnot(None))
        .where(per_ip.c.cnt > 0)
    )
    # GeoLocation is already the driving table; filter directly instead of using
    # scope_to_country.
    if country is not None:
        stmt = stmt.where(country_match(country))
    rows = db.execute(
        stmt.group_by(GeoLocation.asn, GeoLocation.as_org)
        .order_by(sessions.desc())
        .limit(top_n)
    ).all()
    return [
        {
            "asn": r.asn,
            "as_org": r.as_org,
            "sessions": r.sessions,
            "distinct_ips": r.distinct_ips,
        }
        for r in rows
    ]


def country_detail(db: DbSession, a2: str) -> CountryDetailDict | None:
    """Intel-drawer bundle for one country; returns None if no sessions found."""
    # Per address through the src_ip index, so only this country's sessions are read.
    per_ip = (
        select(
            func.count().label("cnt"),
            func.sum(Session.n_auth_attempts).label("attempts"),
            func.sum(Session.n_auth_success).label("successful"),
        )
        .where(Session.src_ip == GeoLocation.ip)
        .correlate(GeoLocation)
        .lateral("per_ip")
    )
    row = db.execute(
        select(
            func.mode().within_group(GeoLocation.country).label("name"),
            cast(func.sum(per_ip.c.cnt), BigInteger).label("sessions"),
            func.count().label("ips"),
            cast(func.sum(per_ip.c.attempts), BigInteger).label("attempts"),
            cast(func.sum(per_ip.c.successful), BigInteger).label("successful"),
        )
        .select_from(GeoLocation)
        .join(per_ip, true())
        .where(GeoLocation.country_code == a2)
        .where(per_ip.c.cnt > 0)
    ).one()
    if row.sessions is None:
        return None

    # Drawer shows only the last 14 days of the trailing 30-day activity window.
    daily = activity(db, "day", country=a2)[-14:]
    top_cities = map_cities(db, country=a2, top_n=5)

    return {
        "a2": a2,
        "name": row.name or UNKNOWN_COUNTRY_NAME,
        "sessions": row.sessions,
        "ips": row.ips,
        "attempts": row.attempts,
        "success_rate": (
            round(row.successful / row.attempts * 100, 2) if row.attempts else None
        ),
        "top_asns": country_asns(db, country=a2, top_n=DRAWER_TOP_N),
        "top_credentials": top_credentials(db, country=a2, top_n=DRAWER_TOP_N),
        "daily": [{"date": b["bucket"][:10], "sessions": b["count"]} for b in daily],
        "top_cities": top_cities,
    }
