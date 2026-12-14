#!/usr/bin/env bash
# Резервная копия основной и медицинской БД (OPS-01, SEC-02).
# Использование: backup.sh <каталог> [основная_БД] [медицинская_БД]
# Если задан BACKUP_ENCRYPTION_KEY — копии шифруются (AES-256, отдельный ключ, хранить вне сервера).
set -euo pipefail
OUT=${1:?каталог}; MAIN=${2:-sham}; CARE=${3:-sham_care}
mkdir -p "$OUT"
TS=$(date -u +%Y%m%dT%H%M%SZ)
for DB in "$MAIN" "$CARE"; do
  KIND=$([ "$DB" = "$MAIN" ] && echo main || echo care)
  FILE="$OUT/$KIND.dump"
  pg_dump -Fc --no-owner "$DB" > "$FILE"
  if [ -n "${BACKUP_ENCRYPTION_KEY:-}" ]; then
    openssl enc -aes-256-cbc -pbkdf2 -salt -in "$FILE" -out "$FILE.enc" -pass env:BACKUP_ENCRYPTION_KEY
    rm -f "$FILE"
  fi
  echo "$TS $KIND $(sha256sum "$FILE"* | cut -d' ' -f1)" >> "$OUT/manifest.txt"
done
echo "Резервная копия готова: $OUT"
