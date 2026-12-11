"""Две БД: основная (предметные схемы) и медицинская (отдельная БД, роль и ключ — ARCH-01)."""
from contextlib import contextmanager

from sqlalchemy import MetaData, create_engine
from sqlalchemy.orm import DeclarativeBase, sessionmaker, Session

from .config import get_settings

NAMING = {
    "ix": "ix_%(column_0_label)s",
    "uq": "uq_%(table_name)s_%(column_0_N_name)s",
    "ck": "ck_%(table_name)s_%(constraint_name)s",
    "fk": "fk_%(table_name)s_%(column_0_name)s_%(referred_table_name)s",
    "pk": "pk_%(table_name)s",
}


class Base(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


class CareBase(DeclarativeBase):
    metadata = MetaData(naming_convention=NAMING)


_engines: dict = {}


def engine(kind: str = "main"):
    s = get_settings()
    url = s.database_url if kind == "main" else s.care_database_url
    if url not in _engines:
        _engines[url] = create_engine(url, pool_pre_ping=True, future=True)
    return _engines[url]


def SessionMain() -> Session:
    return sessionmaker(bind=engine("main"), expire_on_commit=False)()


def SessionCare() -> Session:
    return sessionmaker(bind=engine("care"), expire_on_commit=False)()


def get_db():
    db = SessionMain()
    try:
        yield db
    finally:
        db.close()


def get_care_db():
    db = SessionCare()
    try:
        yield db
    finally:
        db.close()


@contextmanager
def session_scope(kind: str = "main"):
    db = SessionMain() if kind == "main" else SessionCare()
    try:
        yield db
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
