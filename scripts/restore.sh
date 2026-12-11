#!/usr/bin/env bash
# Восстановление на чистом стенде (OPS-02: RTO до 4 ч). Использование: restore.sh <каталог> <новая_основная> <новая_мед>
# Удалённые записи не восстанавливаются в рабочей системе из старой копии: после восстановления
# администратор повторно применяет журнал удалений (SEC-02) — см. README.
set -euo pipefail
IN=${1:?каталог}; MAIN=${2:?основная}; CARE=${3:?медицинская}
for KIND in main care; do
  DB=$([ "$KIND" = main ] && echo "$MAIN" || echo "$CARE")
  FILE="$IN/$KIND.dump"
  if [ -f "$FILE.enc" ]; then
    openssl enc -d -aes-256-cbc -pbkdf2 -in "$FILE.enc" -out "$FILE" -pass env:BACKUP_ENCRYPTION_KEY
  fi
  dropdb --if-exists "$DB"
  createdb "$DB"
  pg_restore --no-owner -d "$DB" "$FILE"
done
echo "Восстановлено: $MAIN, $CARE"
