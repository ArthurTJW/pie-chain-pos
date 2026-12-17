"""Timestamps are stored as ISO strings with second precision, e.g. 2026-12-16T10:15:00.

That format sorts correctly as text, which the ledger relies on.
"""

from __future__ import annotations

from datetime import date, datetime

from .errors import PosError


def norm_ts(value: str | datetime) -> str:
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value)
        except ValueError as exc:
            raise PosError(f"not a valid timestamp: {value!r}") from exc
    if value.tzinfo is not None:
        raise PosError("timestamps are local shop time; drop the timezone")
    return value.replace(microsecond=0).isoformat(timespec="seconds")


def norm_date(value: str | date) -> str:
    if isinstance(value, str):
        try:
            value = date.fromisoformat(value)
        except ValueError as exc:
            raise PosError(f"not a valid date: {value!r}") from exc
    return value.isoformat()


def now_ts() -> str:
    return norm_ts(datetime.now())


def business_date(ts: str) -> str:
    return ts[:10]


def end_of_day(business_date_: str) -> str:
    return f"{business_date_}T23:59:59"
