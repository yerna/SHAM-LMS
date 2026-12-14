"""Загрузить синтетические данные, только если в базе ещё нет учётных записей.
Используется скриптом start.sh на бесплатном хостинге, чтобы перезапуск не стирал данные стенда."""
from sqlalchemy import text

from .db import engine
from . import seed


def main():
    with engine("main").connect() as c:
        count = c.execute(text("SELECT count(*) FROM account")).scalar()
    if count:
        print(f"В базе уже есть данные ({count} учётных записей), синтетические данные не загружаются.")
        return
    seed.main()


if __name__ == "__main__":
    main()
