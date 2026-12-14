import uuid
from datetime import datetime, date

from sqlalchemy import DateTime, String, Integer, Uuid, JSON, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from .. import clock

JSONType = JSON().with_variant(JSONB(), "postgresql")


def uid() -> uuid.UUID:
    return uuid.uuid4()


def pk():
    return mapped_column(Uuid, primary_key=True, default=uid)


def ts(nullable=True, **kw):
    return mapped_column(DateTime(timezone=True), nullable=nullable, **kw)


def created():
    return mapped_column(DateTime(timezone=True), nullable=False, default=clock.now)


class Versioned:
    """Версия записи для оптимистичной блокировки (§16: проверка версии записи → 409)."""
    row_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
