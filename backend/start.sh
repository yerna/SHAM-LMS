#!/bin/sh
# Запуск «всё в одном» для бесплатного хостинга (Render и подобные): один контейнер,
# без отдельного сервиса миграций и отдельного worker.
#   1. миграции обеих БД;
#   2. синтетические данные — только APP_MODE=test, SEED_SYNTHETIC=1 и пустая база
#      (перезапуск или «засыпание» сервиса не стирает то, что вы сделали на стенде);
#   3. фоновые проверки (worker) в фоне;
#   4. веб-сервер на порту $PORT (его задаёт хостинг), по умолчанию 8000.
set -e
cd "$(dirname "$0")"
# Render сам сообщает внешний адрес сервиса
export BASE_URL="${BASE_URL:-${RENDER_EXTERNAL_URL:-http://localhost:8000}}"

alembic -c alembic_main.ini upgrade head
alembic -c alembic_care.ini upgrade head

if [ "${APP_MODE:-test}" = test ] && [ "${SEED_SYNTHETIC:-0}" = 1 ]; then
  python -m app.seed_if_empty
fi

python -m app.worker &

exec uvicorn app.main:app --host 0.0.0.0 --port "${PORT:-8000}" --proxy-headers --forwarded-allow-ips='*'
