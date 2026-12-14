"""Единый источник времени. В тестовом режиме время можно зафиксировать (сценарии A03, A05)."""
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

ALMATY = ZoneInfo("Asia/Almaty")
_frozen: datetime | None = None
_offset: timedelta = timedelta(0)


def now() -> datetime:
    if _frozen is not None:
        return _frozen
    return datetime.now(timezone.utc) + _offset


def set_now(value: datetime | None) -> None:
    global _frozen
    if value is not None and value.tzinfo is None:
        value = value.replace(tzinfo=ALMATY)
    _frozen = value


def advance(**kw) -> datetime:
    global _frozen
    _frozen = now() + timedelta(**kw)
    return _frozen


def local(dt: datetime | None) -> datetime | None:
    return dt.astimezone(ALMATY) if dt else None


def today_local():
    return now().astimezone(ALMATY).date()


def at_local(d, hh: int, mm: int = 0) -> datetime:
    return datetime(d.year, d.month, d.day, hh, mm, tzinfo=ALMATY)
