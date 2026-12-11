"""Миграции БД «care». Запуск: alembic -c alembic_care.ini upgrade head"""
from alembic import context
from sqlalchemy import create_engine

from app.config import get_settings
import app.models  # noqa
from app.db import CareBase as MetaBase

url = get_settings().care_database_url
target_metadata = MetaBase.metadata


def run():
    if context.is_offline_mode():
        context.configure(url=url, target_metadata=target_metadata, literal_binds=True)
        with context.begin_transaction():
            context.run_migrations()
        return
    engine = create_engine(url)
    with engine.connect() as conn:
        context.configure(connection=conn, target_metadata=target_metadata, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


run()
