"""Times as text: UTC, whole seconds, one spelling."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

TIME_FORMAT = "%Y-%m-%dT%H:%M:%SZ"


class MomentError(ValueError):
    """The text is not a time in the one accepted spelling."""


def format_time(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime(TIME_FORMAT)


def parse_time(text: Any) -> datetime:
    try:
        moment = datetime.strptime(text, TIME_FORMAT).replace(tzinfo=UTC)
    except (TypeError, ValueError) as exc:
        raise MomentError(f"bad time {text!r}") from exc
    if format_time(moment) != text:
        raise MomentError(f"bad time {text!r}")
    return moment


def now_utc() -> datetime:
    return datetime.now(UTC)
