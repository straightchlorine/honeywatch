"""Pieces shared by more than one stats module."""

from __future__ import annotations

from typing import Collection

from sqlalchemy import ColumnElement, Select, func, select

from src.models.geo_location import GeoLocation
from src.models.session import Session

DEFAULT_TOP_N = 10


def require_one_of(value: str, valid: Collection[str], name: str) -> None:
    """Raise ValueError if value is not in valid set."""
    if value not in valid:
        raise ValueError(f"{name} must be one of {sorted(valid)}")


# Country code standing in for sessions whose source IP has no geo_locations row.
UNKNOWN_COUNTRY = "??"


def sessions_per_ip():
    """Sessions and login attempts aggregated per source IP. Callers that use only
    `cnt` still get an index-only scan: Postgres drops the unused sums.
    """
    return (
        select(
            Session.src_ip,
            func.count().label("cnt"),
            func.sum(Session.n_auth_attempts).label("attempts"),
            func.sum(Session.n_auth_success).label("successful"),
        )
        .group_by(Session.src_ip)
        .subquery()
    )


def country_match(country: str) -> ColumnElement[bool]:
    """SQL predicate for a single country on a geo_locations row."""
    if country == UNKNOWN_COUNTRY:
        return GeoLocation.country_code.is_(None)
    return GeoLocation.country_code == country


def scope_to_country[*Ts](stmt: Select[*Ts], country: str | None) -> Select[*Ts]:
    """Join geo_locations and filter to a single country;
    None returns stmt unchanged.
    """
    if country is None:
        return stmt
    join = stmt.outerjoin if country == UNKNOWN_COUNTRY else stmt.join
    return join(GeoLocation, GeoLocation.ip == Session.src_ip).where(
        country_match(country)
    )
