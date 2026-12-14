#!/usr/bin/env bash
# Ежедневная резервная копия обеих БД на рабочем сервере (запускается из cron, см. install-server.sh).
# Копии шифруются ключом BACKUP_ENCRYPTION_KEY из .env и хранятся 14 дней в /var/backups/sham.
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; . ./.env; set +a
OUT=/var/backups/sham/$(date +%Y-%m-%d_%H%M)
mkdir -p "$OUT"; chmod 700 /var/backups/sham
docker compose exec -T db pg_dump -Fc --no-owner -U sham sham > "$OUT/main.dump"
docker compose exec -T care-db pg_dump -Fc --no-owner -U sham_care sham_care > "$OUT/care.dump"
for f in "$OUT"/*.dump; do
  openssl enc -aes-256-cbc -pbkdf2 -salt -in "$f" -out "$f.enc" -pass env:BACKUP_ENCRYPTION_KEY
  rm -f "$f"
done
find /var/backups/sham -mindepth 1 -maxdepth 1 -type d -mtime +14 -exec rm -rf {} +
echo "Резервная копия: $OUT"
