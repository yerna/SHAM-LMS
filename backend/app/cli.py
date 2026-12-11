"""Первичная настройка рабочей среды (без синтетических данных).

  python -m app.cli bootstrap-admin --email it@sham.edu.kz --last Иванов --first Иван
  python -m app.cli add-checkpoint --code MAIN --name "Главный вход" [--internal] [--zone main]
  python -m app.cli add-device --code T1 --checkpoint MAIN          # печатает ключ шлюза один раз
  python -m app.cli add-venue --code PAVILION --name "Павильон"
  python -m app.cli add-calendar --purpose pavilion --name "Павильон" --calendar-id xxx@group.calendar.google.com
  python -m app.cli add-telegram-chat --chat-id -100123 --title "Объявления" --kind channel [--username sham_news]
  python -m app.cli set-telegram-webhook                           # TELEGRAM_MODE=telegram
  python -m app.cli check-config

Сотрудники и ученики входят через OIDC: аккаунт связывается с записью справочника по email при первом входе.
Роли назначаются в портале (Справочник) или импортом; первый администратор — командой bootstrap-admin."""
import argparse
import secrets
import sys

from sqlalchemy import select

from . import clock
from .config import get_settings
from .db import session_scope
from .models import Person, RoleAssignment, Checkpoint, GateDevice, Venue, CalendarSource, TelegramChat
from .security import hash_token


def bootstrap_admin(a):
    with session_scope() as db:
        p = db.scalar(select(Person).where(Person.email == a.email.lower()))
        if not p:
            p = Person(kind="staff", last_name=a.last, first_name=a.first, email=a.email.lower())
            db.add(p)
            db.flush()
        if not db.scalar(select(RoleAssignment).where(RoleAssignment.person_id == p.id,
                                                      RoleAssignment.role == "admin")):
            db.add(RoleAssignment(person_id=p.id, role="admin", valid_from=clock.now(),
                                  reason="первичная настройка", granted_by=p.id))
        print(f"Администратор: {p.full_name} ({p.email}). Вход — через школьный OIDC с этим email.")


def add_checkpoint(a):
    with session_scope() as db:
        db.add(Checkpoint(code=a.code, name=a.name, zone=a.zone, is_perimeter=not a.internal))
    print("Пост добавлен:", a.code)


def add_device(a):
    key = secrets.token_urlsafe(32)
    with session_scope() as db:
        cp = db.scalar(select(Checkpoint).where(Checkpoint.code == a.checkpoint))
        if not cp:
            sys.exit("Пост не найден")
        db.add(GateDevice(code=a.code, checkpoint_id=cp.id, kind=a.kind, gateway_key_hash=hash_token(key),
                          has_pass_sensor=a.kind == "turnstile"))
    print(f"Терминал {a.code} добавлен. Ключ шлюза (X-Gateway-Key), сохраните — повторно не показывается:\n{key}")


def add_venue(a):
    with session_scope() as db:
        db.add(Venue(code=a.code, name=a.name))
    print("Площадка добавлена:", a.code)


def add_calendar(a):
    with session_scope() as db:
        db.add(CalendarSource(kind="google", purpose=a.purpose, name=a.name, external_calendar_id=a.calendar_id))
    print("Календарь подключён:", a.calendar_id)


def add_telegram_chat(a):
    with session_scope() as db:
        db.add(TelegramChat(chat_id=a.chat_id, title=a.title, kind=a.kind, public_username=a.username))
    print("Чат разрешён как источник:", a.chat_id)


def set_telegram_webhook(_):
    from .adapters.telegram import TelegramAdapter
    with session_scope() as db:
        print(TelegramAdapter(db).set_webhook(get_settings().base_url.rstrip("/") + "/api/v1/telegram/webhook"))


def check_config(_=None) -> list[str]:
    s = get_settings()
    problems = []
    if not s.is_test_mode:
        if s.secret_key in ("", "change-me-dev-only") or len(s.secret_key) < 32:
            problems.append("SECRET_KEY: задайте случайную строку не короче 32 символов")
        if not s.care_encryption_key:
            problems.append("CARE_ENCRYPTION_KEY: обязателен для медицинских файлов")
        if s.care_database_url == s.database_url:
            problems.append("CARE_DATABASE_URL должен указывать на отдельную БД")
        if not (s.oidc_issuer and s.oidc_client_id and s.oidc_client_secret):
            problems.append("OIDC_*: не настроен школьный вход")
        if s.telegram_mode == "telegram" and (not s.telegram_bot_token or s.telegram_webhook_secret == "dev-webhook-secret"):
            problems.append("TELEGRAM_BOT_TOKEN / TELEGRAM_WEBHOOK_SECRET")
        if s.google_calendar_mode == "google" and not s.google_service_account_json:
            problems.append("GOOGLE_SERVICE_ACCOUNT_JSON")
        if not s.base_url.startswith("https://"):
            problems.append("BASE_URL должен быть https:// в рабочей среде")
    for p in problems:
        print("✗", p)
    if not problems:
        print("✓ Конфигурация", "тестового" if s.is_test_mode else "рабочего", "режима в порядке")
    return problems


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python -m app.cli")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("bootstrap-admin"); p.add_argument("--email", required=True); p.add_argument("--last", required=True); p.add_argument("--first", required=True); p.set_defaults(fn=bootstrap_admin)
    p = sub.add_parser("add-checkpoint"); p.add_argument("--code", required=True); p.add_argument("--name", required=True); p.add_argument("--zone", default="main"); p.add_argument("--internal", action="store_true"); p.set_defaults(fn=add_checkpoint)
    p = sub.add_parser("add-device"); p.add_argument("--code", required=True); p.add_argument("--checkpoint", required=True); p.add_argument("--kind", default="turnstile"); p.set_defaults(fn=add_device)
    p = sub.add_parser("add-venue"); p.add_argument("--code", required=True); p.add_argument("--name", required=True); p.set_defaults(fn=add_venue)
    p = sub.add_parser("add-calendar"); p.add_argument("--purpose", choices=["events", "pavilion", "deadlines"], required=True); p.add_argument("--name", required=True); p.add_argument("--calendar-id", required=True); p.set_defaults(fn=add_calendar)
    p = sub.add_parser("add-telegram-chat"); p.add_argument("--chat-id", type=int, required=True); p.add_argument("--title", required=True); p.add_argument("--kind", default="group", choices=["group", "supergroup", "channel"]); p.add_argument("--username"); p.set_defaults(fn=add_telegram_chat)
    p = sub.add_parser("set-telegram-webhook"); p.set_defaults(fn=set_telegram_webhook)
    p = sub.add_parser("check-config"); p.set_defaults(fn=check_config)
    a = ap.parse_args(argv)
    res = a.fn(a)
    if a.cmd == "check-config" and res:
        sys.exit(1)


if __name__ == "__main__":
    main()
