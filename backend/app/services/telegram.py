"""Telegram-бот администрации (TG-01..04). В Telegram — только номер, нейтральное название, время, статус и ссылка."""
import re
import secrets
from datetime import timedelta

from sqlalchemy import select, func
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, forbidden, invalid, conflict
from ..adapters.telegram import get_adapter
from ..models import (TelegramChat, TelegramBinding, TelegramLinkCode, TelegramUpdate, InboxItem, TaskSource,
                      AdminTask, Booking, MentorEvent, Person)
from ..security import Actor, active_roles, STAFF_ROLES
from .common import audit, people_with_role, notify
from .tasks import create_task, STATUSES, OPEN, is_overdue

MENU = ("Команды: /today — сегодня, /tasks — мои задачи, /overdue — просрочено, /pending — требует решения, "
        "/summary — сводка руководителя, /link — привязать аккаунт")


def _link(path: str) -> str:
    return get_settings().base_url + path


def staff_person(db: Session, tg_user_id: int) -> Person | None:
    """Проверять роль и действующее назначение при каждом запросе (TG-03)."""
    b = db.scalar(select(TelegramBinding).where(TelegramBinding.telegram_user_id == tg_user_id,
                                                TelegramBinding.unbound_at.is_(None)))
    if not b:
        return None
    p = db.get(Person, b.person_id)
    if not p or p.status != "active":
        return None
    roles = {r.role for r in active_roles(db, p.id)}
    if not roles & STAFF_ROLES:
        return None
    return p


def handle_update(db: Session, update: dict) -> dict:
    uid = update.get("update_id")
    if uid is None:
        raise invalid("update_id обязателен", {"update_id": "required"})
    try:
        with db.begin_nested():
            db.add(TelegramUpdate(update_id=uid, received_at=clock.now()))
            db.flush()
    except IntegrityError:
        return {"ok": True, "duplicate": True}
    msg = update.get("message") or update.get("channel_post")
    if not msg:
        return {"ok": True}
    chat = msg.get("chat", {})
    adapter = get_adapter(db)
    if chat.get("type") == "private":
        return _private(db, adapter, msg)
    return _group(db, adapter, msg, is_channel="channel_post" in update)


def _private(db: Session, adapter, msg: dict) -> dict:
    user_id = msg["from"]["id"]
    text = (msg.get("text") or "").strip()
    fwd = msg.get("forward_from_chat") or (msg.get("forward_origin") or {}).get("chat")
    if fwd:
        mid = msg.get("forward_from_message_id") or (msg.get("forward_origin") or {}).get("message_id")
        person = staff_person(db, user_id)
        if not person:
            adapter.send(msg["chat"]["id"], "Сначала привяжите аккаунт: /link")
            return {"ok": True}
        item = _to_inbox(db, fwd["id"], mid, msg.get("text") or msg.get("caption") or "", user_id,
                         fwd.get("username"))
        if item is None:
            adapter.send(msg["chat"]["id"], "Канал не входит в разрешённые источники")
        else:
            adapter.send(msg["chat"]["id"], f"Принято в разбор: публикация №{str(item.id)[:8]}")
        return {"ok": True}
    if text.startswith("/start") or text.startswith("/link"):
        code = f"{secrets.randbelow(10**6):06d}"
        db.add(TelegramLinkCode(code=code, telegram_user_id=user_id, created_at=clock.now(),
                                expires_at=clock.now() + timedelta(minutes=15)))
        adapter.send(msg["chat"]["id"], f"Код привязки: {code}. Введите его в портале: {_link('/me/telegram')} "
                                        f"(действует 15 минут).")
        return {"ok": True}
    person = staff_person(db, user_id)
    if not person:
        adapter.send(msg["chat"]["id"], "Доступ к сводкам закрыт. Привяжите действующую учётную запись: /link")
        return {"ok": True, "denied": True}
    cmd = text.split()[0].lower() if text else ""
    adapter.send(msg["chat"]["id"], render_menu(db, person, cmd))
    return {"ok": True}


def render_menu(db: Session, person: Person, cmd: str) -> str:
    now = clock.now()
    if cmd in ("/tasks", "мои"):
        rows = db.scalars(select(AdminTask).where(AdminTask.assignee_id == person.id, AdminTask.status.in_(OPEN))
                          .order_by(AdminTask.due_at.nulls_last())).all()
        return _tasks_text("Мои задачи", rows)
    if cmd in ("/overdue",):
        rows = db.scalars(select(AdminTask).where(AdminTask.assignee_id == person.id, AdminTask.status.in_(OPEN),
                                                  AdminTask.due_at < now)).all()
        return _tasks_text("Просрочено", rows)
    if cmd in ("/pending",):
        rows = db.scalars(select(AdminTask).where(AdminTask.assignee_id == person.id,
                                                  AdminTask.status == "waiting")).all()
        return _tasks_text("Требует решения", rows)
    if cmd in ("/summary",):
        roles = {r.role for r in active_roles(db, person.id)}
        if not roles & {"director", "deputy", "admin", "guard_head"}:
            return "Сводка доступна руководителям"
        total = db.scalar(select(func.count(AdminTask.id)).where(AdminTask.status.in_(OPEN)))
        over = db.scalar(select(func.count(AdminTask.id)).where(AdminTask.status.in_(OPEN), AdminTask.due_at < now))
        return f"Сводка: открытых задач {total}, просрочено {over}. {_link('/admin/tasks')}"
    if cmd in ("/today", "сегодня"):
        day = clock.today_local()
        start, end = clock.at_local(day, 0), clock.at_local(day, 23, 59)
        lines = ["Сегодня:"]
        for b in db.scalars(select(Booking).where(Booking.event_from >= start, Booking.event_from <= end,
                                                  Booking.status.in_(["approved", "suspended"])).order_by(Booking.event_from)):
            ready = "площадка готова" if b.status == "approved" else "требует сверки"
            lines.append(f"• {clock.local(b.event_from):%H:%M} {b.neutral_title} — {ready} {_link(f'/bookings/{b.id}')}")
        for e in db.scalars(select(MentorEvent).where(MentorEvent.starts_at >= start, MentorEvent.starts_at <= end)):
            lines.append(f"• {clock.local(e.starts_at):%H:%M} Мероприятие — {_link(f'/events/{e.id}')}")
        return "\n".join(lines) if len(lines) > 1 else "Сегодня мероприятий нет"
    return MENU


def _tasks_text(title: str, rows) -> str:
    if not rows:
        return f"{title}: нет"
    lines = [f"{title}:"]
    for t in rows[:20]:
        due = clock.local(t.due_at).strftime("%d.%m %H:%M") if t.due_at else "без срока"
        mark = " ⚠ просрочено" if is_overdue(t) else ""
        lines.append(f"#{t.number} {t.title} — {due}, {STATUSES[t.status]}{mark} {_link(f'/admin/tasks/{t.id}')}")
    return "\n".join(lines)


def _group(db: Session, adapter, msg: dict, is_channel: bool) -> dict:
    chat_id = msg["chat"]["id"]
    chat = db.scalar(select(TelegramChat).where(TelegramChat.chat_id == chat_id, TelegramChat.allowed.is_(True)))
    if not chat:
        return {"ok": True, "ignored": "chat_not_allowed"}
    text = (msg.get("text") or "")
    bot = get_settings().telegram_bot_username.lower()
    addressed = f"@{bot}" in text.lower() or text.startswith("/task")
    reply = msg.get("reply_to_message")
    if is_channel or not addressed or not reply:
        return {"ok": True, "ignored": "not_addressed"}
    if not staff_person(db, msg.get("from", {}).get("id", 0)):
        return {"ok": True, "ignored": "unbound_user"}
    item = _to_inbox(db, chat_id, reply["message_id"], reply.get("text") or reply.get("caption") or "",
                     msg["from"]["id"], chat.public_username)
    adapter.send(chat_id, f"Принято в разбор (№{str(item.id)[:8]})")  # краткая квитанция без имён
    return {"ok": True, "inbox": str(item.id)}


def _to_inbox(db: Session, chat_id: int, message_id: int | None, text: str, from_user: int | None,
              username: str | None = None) -> InboxItem | None:
    """По известному ID источника и сообщения повторная обработка возвращает прежнюю карточку (TG-01)."""
    chat = db.scalar(select(TelegramChat).where(TelegramChat.chat_id == chat_id, TelegramChat.allowed.is_(True)))
    if not chat:
        return None
    if message_id is not None:
        src = db.scalar(select(TaskSource).where(TaskSource.chat_id == chat_id, TaskSource.message_id == message_id))
        if src:
            return db.get(InboxItem, src.inbox_item_id)
    link = f"https://t.me/{username}/{message_id}" if username and message_id else None
    item = InboxItem(chat_id=chat_id, message_id=message_id, source_link=link, text=text[:4000],
                     from_user_id=from_user, created_at=clock.now())
    db.add(item)
    db.flush()
    if message_id is not None:
        try:
            with db.begin_nested():
                db.add(TaskSource(chat_id=chat_id, message_id=message_id, inbox_item_id=item.id))
                db.flush()
        except IntegrityError:
            db.delete(item)
            src = db.scalar(select(TaskSource).where(TaskSource.chat_id == chat_id, TaskSource.message_id == message_id))
            return db.get(InboxItem, src.inbox_item_id)
    if chat.coordinator_id:
        notify(db, [chat.coordinator_id], "inbox", "Новое сообщение в очереди «Разобрать»", "/admin/inbox",
               "inbox", item.id)
    return item


def add_link_manually(db: Session, actor: Actor, url: str, text: str) -> InboxItem:
    """Ссылка на публикацию канала, добавленная в портале. Без ID источника — возможное совпадение подтверждает координатор."""
    if not actor.any("coordinator", "admin"):
        raise forbidden()
    m = re.match(r"https?://t\.me/(?:c/)?([\w\d_]+)/(\d+)", url or "")
    if not m:
        raise invalid("Ссылка вида https://t.me/<канал>/<номер>", {"url": "format"})
    username, mid = m.group(1), int(m.group(2))
    chat = db.scalar(select(TelegramChat).where(TelegramChat.public_username == username))
    if chat:
        item = _to_inbox(db, chat.chat_id, mid, text, None, username)
        if item is None:
            raise forbidden("Канал не входит в разрешённые источники")
        return item
    dup = db.scalar(select(InboxItem).where(InboxItem.source_link == url))
    item = InboxItem(source_link=url, text=text, created_at=clock.now(), possible_duplicate_of=dup.id if dup else None)
    db.add(item)
    db.flush()
    return item


def process_inbox(db: Session, actor: Actor, item_id, action: str, data: dict) -> InboxItem:
    """Координатор: «Задача», «Мероприятие» или «Связать с существующей записью» (TG-01)."""
    if not actor.any("coordinator", "admin"):
        raise forbidden()
    item = db.get(InboxItem, item_id)
    if not item:
        raise not_found()
    if item.status != "new":
        return item  # повторная обработка возвращает прежнюю карточку
    if action == "task":
        t = create_task(db, actor.id, {"title": data.get("title"), "assigneeId": data.get("assigneeId"),
                                       "dueAt": data.get("dueAt"), "priority": data.get("priority", "normal"),
                                       "description": f"Источник: {item.source_link or 'Telegram'}",
                                       "entityType": data.get("entityType"), "entityId": data.get("entityId")})
        item.status, item.task_id = "task", t.id
        if t.assignee_id:
            notify(db, [t.assignee_id], "task", f"Задача #{t.number}: {t.title}", f"/admin/tasks/{t.id}",
                   "admin_task", t.id)
    elif action == "event":
        from .opportunities import create_event
        e = create_event(db, actor, {"startsAt": data.get("startsAt"), "topic": data.get("title"),
                                     "goal": data.get("goal") or "Уточнить", "expectedResult": "Уточнить",
                                     "invitees": [], "source": "telegram", "status": "draft"})
        item.status, item.event_id = "event", e.id
    elif action == "link":
        item.status, item.task_id = "linked", data.get("taskId")
    elif action == "dismiss":
        item.status = "dismissed"
    else:
        raise invalid("Неизвестное действие", {"action": "enum"})
    audit(db, actor.id, f"inbox.{action}", "inbox", item.id)
    return item


def confirm_link_code(db: Session, actor: Actor, code: str) -> TelegramBinding:
    """Привязка Telegram ID одноразовым кодом с подтверждением в корпоративном кабинете (TG-03)."""
    if not actor.is_staff:
        raise forbidden()
    lc = db.scalar(select(TelegramLinkCode).where(TelegramLinkCode.code == code.strip(),
                                                  TelegramLinkCode.confirmed_by.is_(None)))
    if not lc or lc.expires_at < clock.now():
        raise invalid("Код не найден или истёк", {"code": "invalid"})
    lc.confirmed_by = actor.id
    b = db.scalar(select(TelegramBinding).where(TelegramBinding.telegram_user_id == lc.telegram_user_id))
    if b:
        b.person_id, b.unbound_at, b.bound_at = actor.id, None, clock.now()
    else:
        b = TelegramBinding(telegram_user_id=lc.telegram_user_id, person_id=actor.id, bound_at=clock.now())
        db.add(b)
    audit(db, actor.id, "telegram.bound", "telegram_binding", lc.telegram_user_id)
    get_adapter(db).send(lc.telegram_user_id, "Аккаунт привязан. " + MENU)
    return b


def unbind(db: Session, actor: Actor):
    for b in db.scalars(select(TelegramBinding).where(TelegramBinding.person_id == actor.id,
                                                      TelegramBinding.unbound_at.is_(None))):
        b.unbound_at = clock.now()


def send_digests(db: Session, force=False) -> int:
    """Плановые уведомления группируются в сводку; роль проверяется при каждой отправке (TG-02, TG-03)."""
    now = clock.local(clock.now())
    n = 0
    adapter = get_adapter(db)
    for b in db.scalars(select(TelegramBinding).where(TelegramBinding.unbound_at.is_(None))).all():
        if not force and now.hour != b.digest_hour:
            continue
        p = staff_person(db, b.telegram_user_id)
        if not p:
            continue
        rows = db.scalars(select(AdminTask).where(AdminTask.assignee_id == p.id, AdminTask.status.in_(OPEN))).all()
        over = [t for t in rows if is_overdue(t)]
        try:
            adapter.send(b.telegram_user_id, f"Сводка: открытых задач {len(rows)}, просрочено {len(over)}. "
                                             f"{_link('/admin/tasks')}")
            n += 1
        except Exception:
            pass  # сбой Telegram не останавливает очередь задач и оповещения поста (TG-04)
    return n
