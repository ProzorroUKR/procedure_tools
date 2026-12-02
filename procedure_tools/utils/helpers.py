import datetime
import re
from typing import Any

from procedure_tools.utils.date import fix_datetime, get_now, parse_date

DEFAULT_ACCELERATION = 1

# sandbox virtual clock of the tender: "time_offset=<seconds>" in procurementMethodDetails (set by the API)
TIME_OFFSET_RE = re.compile(r"(?:^|[\s,])time_offset=(?P<time_offset>-?\d+)\b")


def get_time_offset(obj: dict[str, Any] | None) -> datetime.timedelta:
    """
    The clock offset of a tender (procurementMethodDetails) or a framework (frameworkDetails) from the real time,
    zero without time_offset; a negative one is in the past.
    """
    obj = obj or {}
    details = obj.get("procurementMethodDetails", obj.get("frameworkDetails"))
    match = TIME_OFFSET_RE.search(details) if isinstance(details, str) else None
    return datetime.timedelta(seconds=int(match.group("time_offset"))) if match else datetime.timedelta()


def set_details_time_offset(details: str | None, seconds: int) -> str:
    """procurementMethodDetails (frameworkDetails) with time_offset=<seconds>, the other tokens are kept."""
    tokens = [token.strip() for token in (details or "").split(",")]
    tokens = [token for token in tokens if token and not token.startswith("time_offset=")]
    tokens.append(f"time_offset={seconds}")
    return ", ".join(tokens)


def to_tender_clock(date: str, tender: dict[str, Any] | None = None) -> str:
    """
    A real date of the server (e.g. the root dateModified) in the tender clock: shifted by the tender time_offset.
    The date is returned as is for a tender without time_offset.
    """
    time_offset = get_time_offset(tender)
    if not date or not time_offset:
        return date
    return (parse_date(date) + time_offset).isoformat()


def from_date(
    date: str | datetime.datetime,
    acceleration: float = DEFAULT_ACCELERATION,
    client_timedelta: datetime.timedelta | None = None,
    **kwargs: float,
) -> datetime.datetime:
    if isinstance(date, str):
        date = parse_date(date)
    if client_timedelta:
        date = fix_datetime(date, client_timedelta)
    td = datetime.timedelta(**kwargs)
    if acceleration:
        td /= acceleration
    return date + td


def from_now(
    acceleration: float = DEFAULT_ACCELERATION,
    client_timedelta: datetime.timedelta | None = None,
    time_offset: datetime.timedelta | None = None,
    **kwargs: float,
) -> datetime.datetime:
    """``time_offset``: the tender clock offset (sandbox), then it's "now" of the tender."""
    now = get_now()
    if time_offset:
        # in the absolute time (UTC): the wall clock arithmetic of the local zone is an hour off across a DST change
        now = (now.astimezone(datetime.timezone.utc) + time_offset).astimezone(now.tzinfo)
    return from_date(
        now,
        acceleration=acceleration,
        client_timedelta=client_timedelta,
        **kwargs,
    )


def from_date_iso(
    date: str | datetime.datetime,
    acceleration: float = DEFAULT_ACCELERATION,
    client_timedelta: datetime.timedelta | None = None,
    **kwargs: float,
) -> str:
    return from_date(
        date,
        acceleration=acceleration,
        client_timedelta=client_timedelta,
        **kwargs,
    ).isoformat()


def from_now_iso(
    acceleration: float = DEFAULT_ACCELERATION,
    client_timedelta: datetime.timedelta | None = None,
    time_offset: datetime.timedelta | None = None,
    **kwargs: float,
) -> str:
    return from_now(
        acceleration=acceleration,
        client_timedelta=client_timedelta,
        time_offset=time_offset,
        **kwargs,
    ).isoformat()
