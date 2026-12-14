"""Фоновые задачи: сроки разрешений, эскалации, HR-отзывы, выезды, визиты, outbox, Calendar, Telegram.
Запуск: python -m app.worker  (в Docker Compose — отдельный сервис)."""
import logging
import time
from datetime import timedelta

from sqlalchemy import select

from . import clock
from .config import get_settings
from .db import session_scope
from .models import Outbox, CalendarSource

log = logging.getLogger("sham.worker")
_last_calendar = None
_last_digest_hour = None


def deliver_outbox(db, limit=100) -> int:
    """Обработка с повторными попытками, очередью ошибок и ручной сверкой (ARCH-02)."""
    from .adapters.skud import get_gateway
    from .services import calendar as cal
    now = clock.now()
    rows = db.scalars(select(Outbox).where(Outbox.status == "pending", Outbox.available_at <= now)
                      .order_by(Outbox.id).limit(limit).with_for_update(skip_locked=True)).all()
    n = 0
    for ev in rows:
        try:
            with db.begin_nested():
                if ev.topic == "RevocationRequested":
                    get_gateway(db).send_revocation(ev.entity_id, ev.payload.get("personRef"))
                elif ev.topic in ("BookingApproved", "BookingCancelled"):
                    for src in db.scalars(select(CalendarSource).where(CalendarSource.purpose == "pavilion")):
                        cal.sync(db, src)
            ev.status, ev.delivered_at = "done", clock.now()
            n += 1
        except Exception as e:  # noqa
            ev.attempts += 1
            ev.last_error = str(e)[:500]
            ev.available_at = clock.now() + timedelta(seconds=10 * 2 ** min(ev.attempts, 8))
            if ev.attempts >= 8:
                ev.status = "dead"  # очередь ошибок для ручной сверки
    return n


def run_once(now=None) -> dict:
    global _last_calendar, _last_digest_hour
    from .services import permits, incidents, gate, hr, trips, visits, opportunities, telegram
    from .services import calendar as cal
    stats = {}
    now = now or clock.now()
    for name, fn in (("hr", hr.tick), ("permits", permits.tick), ("trips", trips.tick), ("visits", visits.tick),
                     ("gate", gate.tick), ("incidents", incidents.tick), ("opp", opportunities.reminders)):
        try:
            with session_scope() as db:
                stats[name] = fn(db, now)
        except Exception:
            log.exception("job %s failed", name)
    with session_scope() as db:
        stats["outbox"] = deliver_outbox(db)
    if _last_calendar is None or now - _last_calendar > timedelta(minutes=2):
        _last_calendar = now
        with session_scope() as db:
            for src in db.scalars(select(CalendarSource).where(CalendarSource.kind == "google")).all():
                stats[f"cal:{src.purpose}"] = cal.sync(db, src)
    hour = clock.local(now).hour
    if hour != _last_digest_hour:
        _last_digest_hour = hour
        with session_scope() as db:
            stats["digests"] = telegram.send_digests(db)
    return stats


def main():
    logging.basicConfig(level=logging.INFO)
    interval = get_settings().worker_interval_seconds
    log.info("SHAM worker started, interval=%ss", interval)
    while True:
        try:
            run_once()
        except Exception:
            log.exception("worker iteration failed")
        time.sleep(interval)


if __name__ == "__main__":
    main()
