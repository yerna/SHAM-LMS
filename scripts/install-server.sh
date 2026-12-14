#!/usr/bin/env bash
# Установка и обновление SHAM на собственном сервере (Ubuntu 22.04/24.04) одной командой:
#
#   curl -fsSL https://raw.githubusercontent.com/yerna/SHAM-LMS/HEAD/scripts/install-server.sh | sudo bash
#   curl -fsSL https://raw.githubusercontent.com/yerna/SHAM-LMS/HEAD/scripts/install-server.sh | sudo bash -s -- lms.sham.edu.kz
#
# Без домена сайт открывается по http://<IP сервера>. С доменом (его A-запись должна указывать на IP сервера)
# сертификат HTTPS выпускается автоматически. Повторный запуск обновляет сайт до последней версии,
# пароли и данные сохраняются.
set -euo pipefail

DIR=/opt/sham
REPO=https://github.com/yerna/SHAM-LMS.git
DOMAIN_ARG="${1:-}"

say() { printf '\n\033[1;32m==> %s\033[0m\n' "$*"; }
[ "$(id -u)" = 0 ] || { echo "Запустите через sudo (см. инструкцию)."; exit 1; }

say "Устанавливаю системные пакеты"
export DEBIAN_FRONTEND=noninteractive
apt-get update -qq
apt-get install -y -qq git curl openssl ca-certificates cron >/dev/null
if ! command -v docker >/dev/null || ! docker compose version >/dev/null 2>&1; then
  say "Устанавливаю Docker"
  curl -fsSL https://get.docker.com | sh
fi
systemctl enable --now docker >/dev/null 2>&1 || true

say "Загружаю последнюю версию SHAM"
if [ -d "$DIR/.git" ]; then
  git -C "$DIR" pull -q --ff-only
else
  git clone -q "$REPO" "$DIR"
fi
cd "$DIR"

# --- Настройки (.env): создаются один раз, при обновлении сохраняются ---
set_kv() {  # set_kv KEY VALUE — заменить или добавить строку в .env
  if grep -q "^$1=" .env; then
    sed -i "s|^$1=.*|$1=$2|" .env
  else
    printf '%s=%s\n' "$1" "$2" >> .env
  fi
}
get_kv() { grep "^$1=" .env | tail -1 | cut -d= -f2-; }
rand() { openssl rand -hex "${1:-24}"; }

if [ ! -f .env ]; then
  say "Создаю настройки и пароли"
  cp .env.example .env
  set_kv APP_MODE test
  set_kv SEED_SYNTHETIC 1
  set_kv SECRET_KEY "$(rand 32)"
  set_kv POSTGRES_PASSWORD "$(rand)"
  set_kv CARE_POSTGRES_PASSWORD "$(rand)"
  set_kv CARE_ENCRYPTION_KEY "$(openssl rand -base64 32 | tr '+/' '-_')"
  set_kv TELEGRAM_WEBHOOK_SECRET "$(rand)"
  set_kv BACKUP_ENCRYPTION_KEY "$(rand 32)"
  set_kv STAND_USER sham
  set_kv STAND_PASSWORD "$(rand 6)"
  chmod 600 .env
fi
set_kv COMPOSE_FILE docker-compose.yml:deploy/docker-compose.server.yml
if [ -n "$DOMAIN_ARG" ]; then set_kv SITE_DOMAIN "$DOMAIN_ARG"; fi
DOMAIN="$(get_kv SITE_DOMAIN || true)"
IP="$(curl -fsS --max-time 5 https://api.ipify.org 2>/dev/null || hostname -I | awk '{print $1}')"
if [ -n "$DOMAIN" ]; then URL="https://$DOMAIN"; ADDR="$DOMAIN"; else URL="http://$IP"; ADDR=":80"; fi
set_kv BASE_URL "$URL"

# --- Caddy: HTTPS и, пока сайт в тестовом режиме, общий пароль на весь сайт от посторонних ---
say "Настраиваю веб-сервер"
docker pull -q caddy:2 >/dev/null
MODE="$(get_kv APP_MODE)"
AUTH=""
if [ "$MODE" = test ]; then
  HASH="$(docker run --rm caddy:2 caddy hash-password --plaintext "$(get_kv STAND_PASSWORD)")"
  AUTH="basic_auth {
			$(get_kv STAND_USER) $HASH
		}"
fi
cat > deploy/Caddyfile.server <<EOF
$ADDR {
	encode gzip
	handle /healthz {
		reverse_proxy app:8000
	}
	handle {
		$AUTH
		reverse_proxy app:8000
	}
}
EOF

say "Собираю и запускаю (первый раз 5–10 минут)"
docker compose up -d --build --remove-orphans
docker compose restart caddy >/dev/null

for _ in $(seq 60); do
  if docker compose exec -T app python -c "import urllib.request; urllib.request.urlopen('http://localhost:8000/healthz')" >/dev/null 2>&1; then
    OK=1; break
  fi
  sleep 5
done

say "Включаю ежедневные резервные копии (03:00)"
cat > /etc/cron.d/sham-backup <<EOF
0 3 * * * root $DIR/scripts/server-backup.sh >> /var/log/sham-backup.log 2>&1
EOF
chmod 644 /etc/cron.d/sham-backup

echo
if [ "${OK:-0}" = 1 ]; then
  echo "============================================================"
  echo " Готово! Сайт: $URL"
  if [ "$MODE" = test ]; then
    echo " Пароль на вход в сайт (тестовый режим):"
    echo "   логин:  $(get_kv STAND_USER)"
    echo "   пароль: $(get_kv STAND_PASSWORD)"
  fi
  echo
  echo " Ключ резервных копий (сохраните в надёжном месте вне сервера):"
  echo "   $(get_kv BACKUP_ENCRYPTION_KEY)"
  echo " Резервные копии: /var/backups/sham (каждую ночь, 14 дней)"
  echo " Обновить сайт: запустите эту же команду ещё раз."
  echo "============================================================"
else
  echo "Сайт не ответил за 5 минут. Журнал: cd $DIR && docker compose logs --tail 50 app"
  exit 1
fi
