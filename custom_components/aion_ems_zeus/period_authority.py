"""Canonical local-calendar period authority for AION EMS Zeus.

All accounting engines must use these boundaries rather than independently
reconstructing Today / Week / Month / Year windows.
"""
from __future__ import annotations

from calendar import monthrange
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

_TRUSTED_DATA_EPOCH: datetime | None = None
_ACCOUNTING_ANNIVERSARY: tuple[int, int] | None = None

from homeassistant.util import dt as dt_util


@dataclass(frozen=True)
class PeriodWindow:
    name: str
    start: datetime | None
    end: datetime
    definition: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "start": self.start.isoformat() if self.start else None,
            "end": self.end.isoformat(),
            "definition": self.definition,
        }


def configure_data_epoch(value: str | datetime | None) -> datetime | None:
    """Configure the process-local trusted Zeus accounting epoch.

    The persisted source of truth remains the Zeus registry. This module-level
    boundary lets every accounting engine consume the same epoch without
    independently reading storage. Home Assistant Recorder history is untouched.
    """
    global _TRUSTED_DATA_EPOCH, _ACCOUNTING_ANNIVERSARY
    _ACCOUNTING_ANNIVERSARY = None
    if value in (None, ""):
        _TRUSTED_DATA_EPOCH = None
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = dt_util.parse_datetime(str(value))
        if parsed is None:
            try:
                parsed = datetime.fromisoformat(str(value))
            except ValueError as err:
                raise ValueError("Invalid Zeus data epoch") from err
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_util.DEFAULT_TIME_ZONE)
    _TRUSTED_DATA_EPOCH = dt_util.as_local(parsed)
    return _TRUSTED_DATA_EPOCH


def configure_accounting_periods(settings: dict[str, Any]) -> None:
    """Use existing persisted settings for the billing cycle and trusted cutoff."""
    global _ACCOUNTING_ANNIVERSARY
    epoch = configure_data_epoch(settings.get("data_epoch"))
    try:
        month = int(settings.get("accounting_year_start_month") or (epoch.month if epoch else 1))
        day = int(settings.get("accounting_year_start_day") or (epoch.day if epoch else 1))
        date(2000, month, day)
    except (TypeError, ValueError):
        _ACCOUNTING_ANNIVERSARY = None
    else:
        _ACCOUNTING_ANNIVERSARY = month, day


def accounting_year_start(day: date) -> date:
    epoch = trusted_data_epoch()
    month, start_day = _ACCOUNTING_ANNIVERSARY or ((epoch.month, epoch.day) if epoch else (1, 1))
    candidate = date(day.year, month, min(start_day, monthrange(day.year, month)[1]))
    if candidate > day:
        year = day.year - 1
        candidate = date(year, month, min(start_day, monthrange(year, month)[1]))
    return candidate


def trusted_data_epoch() -> datetime | None:
    return _TRUSTED_DATA_EPOCH


def _apply_epoch(start: datetime | None) -> datetime | None:
    epoch = trusted_data_epoch()
    if epoch is None:
        return start
    if start is None or epoch > start:
        return epoch
    return start


def canonical_period_start(name: str, now: datetime | None = None) -> datetime | None:
    """Return the canonical local start boundary for an accounting period."""
    now = now or dt_util.now()
    if name == "today":
        return _apply_epoch(dt_util.start_of_local_day(now))
    if name == "week":
        return _apply_epoch(dt_util.start_of_local_day(now - timedelta(days=now.weekday())))
    if name == "month":
        return _apply_epoch(dt_util.start_of_local_day(now.replace(day=1)))
    if name == "year":
        return _apply_epoch(dt_util.start_of_local_day(accounting_year_start(now.date())))
    if name == "total":
        return trusted_data_epoch()
    raise ValueError(f"Unsupported canonical period: {name}")


def canonical_period_window(name: str, now: datetime | None = None) -> PeriodWindow:
    """Return one canonical local-calendar accounting window."""
    now = now or dt_util.now()
    definitions = {
        "today": "local midnight -> now",
        "week": "local Monday 00:00 -> now",
        "month": "local first day of month 00:00 -> now",
        "year": "local accounting-year start -> now",
        "total": "trusted Zeus dataset start -> now",
    }
    return PeriodWindow(name, canonical_period_start(name, now), now, definitions[name])


def canonical_period_windows(now: datetime | None = None) -> dict[str, PeriodWindow]:
    now = now or dt_util.now()
    return {name: canonical_period_window(name, now) for name in ("today", "week", "month", "year", "total")}


def date_in_period(day: date, name: str, today: date) -> bool:
    """Return whether a local calendar date belongs to the canonical period."""
    if day > today:
        return False
    epoch = trusted_data_epoch()
    if epoch is not None and day < epoch.date():
        return False
    if name == "today":
        return day == today
    if name == "week":
        return today - timedelta(days=today.weekday()) <= day <= today
    if name == "month":
        return accounting_year_start(today) <= day <= today and day.month == today.month
    if name == "year":
        return accounting_year_start(today) <= day <= today
    if name == "total":
        return day <= today
    raise ValueError(f"Unsupported canonical period: {name}")
