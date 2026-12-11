"""Единый список задач администрации (TASK-01)."""
from datetime import datetime

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from .. import clock
from ..errors import not_found, invalid, forbidden
from ..models import AdminTask, AdminTaskHistory
from ..security import Actor
from .common import audit, check_version, bump, parse_dt, emit

STATUSES = {"new": "Новая", "in_progress": "В работе", "waiting": "Ожидает решения", "done": "Выполнена",
            "cancelled": "Отменена"}
OPEN = ("new", "in_progress", "waiting")


def next_number(db: Session) -> int:
    db.execute(select(func.pg_advisory_xact_lock(424242)))
    return (db.scalar(select(func.max(AdminTask.number))) or 0) + 1


def create_task(db: Session, actor_id, data: dict) -> AdminTask:
    title = (data.get("title") or "").strip()
    if not title or len(title) > 120:
        raise invalid("Короткое название обязательно (до 120 символов)", {"title": "required"})
    t = AdminTask(number=next_number(db), title=title, description=data.get("description"),
                  assignee_id=data.get("assigneeId"), department=data.get("department"),
                  due_at=parse_dt(data.get("dueAt")), priority=data.get("priority") or "normal",
                  entity_type=data.get("entityType"), entity_id=data.get("entityId"), created_by=actor_id,
                  created_at=clock.now())
    db.add(t)
    db.flush()
    emit(db, "TaskCreated", "admin_task", t.id, 1, assignee=str(t.assignee_id) if t.assignee_id else None)
    return t


def is_overdue(t: AdminTask, now=None) -> bool:
    return t.status in OPEN and t.due_at is not None and t.due_at < (now or clock.now())


def can_manage(actor: Actor) -> bool:
    return actor.any("admin", "coordinator", "deputy", "director")


def visible_query(actor: Actor):
    q = select(AdminTask)
    if not can_manage(actor):
        q = q.where(AdminTask.assignee_id == actor.id)
    return q


def list_tasks(db: Session, actor: Actor, *, assignee=None, status=None, due_before=None, entity_id=None,
               overdue=False) -> list[AdminTask]:
    q = visible_query(actor)
    if assignee:
        q = q.where(AdminTask.assignee_id == assignee)
    if status:
        q = q.where(AdminTask.status == status)
    if due_before:
        q = q.where(AdminTask.due_at <= parse_dt(due_before))
    if entity_id:
        q = q.where(AdminTask.entity_id == entity_id)
    if overdue:
        q = q.where(AdminTask.status.in_(OPEN), AdminTask.due_at < clock.now())
    return list(db.scalars(q.order_by(AdminTask.due_at.nulls_last(), AdminTask.number)))


def update_task(db: Session, actor: Actor, task_id, version: int | None, changes: dict) -> AdminTask:
    t = db.get(AdminTask, task_id)
    if not t or (not can_manage(actor) and t.assignee_id != actor.id):
        raise not_found()
    check_version(t, version)
    if not can_manage(actor) and set(changes) - {"status", "result"}:
        raise forbidden("Исполнитель меняет только статус и результат")
    for field in ("status", "assignee_id", "due_at", "result", "priority", "title"):
        key = {"assignee_id": "assigneeId", "due_at": "dueAt"}.get(field, field)
        if key not in changes:
            continue
        new = changes[key]
        if field == "due_at":
            new = parse_dt(new)
        if field == "status" and new not in STATUSES:
            raise invalid("Неизвестный статус", {"status": "enum"})
        old = getattr(t, field)
        if str(old) != str(new):
            db.add(AdminTaskHistory(task_id=t.id, actor_id=actor.id, field=field, old=str(old) if old else None,
                                    new=str(new) if new else None, at=clock.now()))
            setattr(t, field, new)
    bump(t)
    emit(db, "TaskUpdated", "admin_task", t.id, t.row_version)
    return t
