"""Календарь (CAL-01..03), задачи администрации и Telegram (TASK-01, TG-01..04), павильон и гости (VIS-01..03)."""
import uuid
from datetime import datetime, date

from sqlalchemy import (Boolean, Date, ForeignKey, Integer, String, Text, UniqueConstraint, Uuid, BigInteger,
                        Index, text)
from sqlalchemy.dialects.postgresql import ExcludeConstraint, TSTZRANGE
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .base import pk, ts, created, JSONType, Versioned


class CalendarSource(Base):
    __tablename__ = "calendar_source"
    id: Mapped[uuid.UUID] = pk()
    kind: Mapped[str] = mapped_column(String(10))  # google | ics
    purpose: Mapped[str] = mapped_column(String(16))  # events | pavilion | deadlines
    name: Mapped[str] = mapped_column(String(200))
    external_calendar_id: Mapped[str] = mapped_column(String(300), unique=True)
    timezone: Mapped[str] = mapped_column(String(40), default="Asia/Almaty")
    sync_token: Mapped[str | None] = mapped_column(String(300))
    last_success_at: Mapped[datetime | None] = ts()
    last_error_at: Mapped[datetime | None] = ts()
    last_error: Mapped[str | None] = mapped_column(String(300))
    status: Mapped[str] = mapped_column(String(16), default="ok")  # ok | unavailable


class CalendarLink(Base):
    """Уникальная пара календарь + внешний ID (+ экземпляр серии) (CAL-01)."""
    __tablename__ = "calendar_link"
    __table_args__ = (UniqueConstraint("calendar_id", "external_id", "instance_key"),)
    id: Mapped[uuid.UUID] = pk()
    calendar_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("calendar_source.id"), index=True)
    external_id: Mapped[str] = mapped_column(String(300))
    instance_key: Mapped[str] = mapped_column(String(80), default="")  # originalStartTime для экземпляра серии
    entity_type: Mapped[str] = mapped_column(String(20))  # booking | event | deadline
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    direction: Mapped[str] = mapped_column(String(10))  # inbound | outbound
    external_updated: Mapped[str | None] = mapped_column(String(60))
    local_version: Mapped[int] = mapped_column(Integer, default=1)
    synced_local_version: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | cancelled | conflict
    conflict: Mapped[dict | None] = mapped_column(JSONType)
    last_synced_at: Mapped[datetime | None] = ts()


class CalendarDeadline(Base):
    """Контрольный срок из календаря. Дата без времени остаётся датой (CAL-02)."""
    __tablename__ = "calendar_deadline"
    id: Mapped[uuid.UUID] = pk()
    title: Mapped[str] = mapped_column(String(300))
    all_day: Mapped[bool] = mapped_column(Boolean, default=False)
    due_date: Mapped[date | None] = mapped_column(Date)
    due_at: Mapped[datetime | None] = ts()
    source_tz: Mapped[str] = mapped_column(String(40), default="Asia/Almaty")
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | cancelled
    publish: Mapped[bool] = mapped_column(Boolean, default=False)
    history: Mapped[list | None] = mapped_column(JSONType)


class FakeCalendarEvent(Base):
    """Хранилище тестового адаптера Google Calendar (явно обозначенный тестовый режим)."""
    __tablename__ = "fake_calendar_event"
    __table_args__ = (UniqueConstraint("calendar_id", "event_id"),)
    id: Mapped[uuid.UUID] = pk()
    calendar_id: Mapped[str] = mapped_column(String(300))
    event_id: Mapped[str] = mapped_column(String(300))
    recurring_event_id: Mapped[str | None] = mapped_column(String(300))
    original_start: Mapped[str | None] = mapped_column(String(60))
    data: Mapped[dict] = mapped_column(JSONType)
    updated_seq: Mapped[int] = mapped_column(BigInteger)


class Venue(Base):
    __tablename__ = "venue"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(40), unique=True)
    name: Mapped[str] = mapped_column(String(120))
    zone: Mapped[str] = mapped_column(String(40), default="pavilion")
    entrance: Mapped[str] = mapped_column(String(120), default="Вход павильона")
    child_zone_route: Mapped[bool] = mapped_column(Boolean, default=False)


class Booking(Base, Versioned):
    """Бронь площадки. Пересечение интервалов одной площадки блокирует БД (VIS-01)."""
    __tablename__ = "booking"
    __table_args__ = (
        ExcludeConstraint(("venue_id", "="), ("span", "&&"), name="booking_no_overlap",
                          using="gist", where=text("status IN ('approved','pending')")),
    )
    id: Mapped[uuid.UUID] = pk()
    venue_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("venue.id"))
    title: Mapped[str] = mapped_column(String(200))
    neutral_title: Mapped[str] = mapped_column(String(120), default="Бронь павильона")
    kind: Mapped[str] = mapped_column(String(10), default="internal")  # internal | external
    organizer_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    organization: Mapped[str | None] = mapped_column(String(200))
    basis: Mapped[str | None] = mapped_column(String(300))
    setup_from: Mapped[datetime] = ts(False)
    event_from: Mapped[datetime] = ts(False)
    event_to: Mapped[datetime] = ts(False)
    teardown_to: Mapped[datetime] = ts(False)
    span: Mapped[object] = mapped_column(TSTZRANGE)
    entrance: Mapped[str | None] = mapped_column(String(120))
    route: Mapped[str | None] = mapped_column(String(300))
    students_present: Mapped[bool] = mapped_column(Boolean, default=False)
    crosses_child_zone: Mapped[bool] = mapped_column(Boolean, default=False)
    escort_arranged: Mapped[bool] = mapped_column(Boolean, default=False)
    host_staff_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    guest_list_deadline: Mapped[datetime | None] = ts()
    # draft | pending | approved | suspended | cancelled
    status: Mapped[str] = mapped_column(String(16), default="draft", index=True)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    source: Mapped[str] = mapped_column(String(16), default="portal")  # portal | calendar
    series_id: Mapped[str | None] = mapped_column(String(300))
    created_at: Mapped[datetime] = created()


class GuestListVersion(Base):
    __tablename__ = "guest_list_version"
    __table_args__ = (UniqueConstraint("booking_id", "version"),)
    id: Mapped[uuid.UUID] = pk()
    booking_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("booking.id"), index=True)
    version: Mapped[int] = mapped_column(Integer)
    ready: Mapped[bool] = mapped_column(Boolean, default=False)
    approved_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    approved_at: Mapped[datetime | None] = ts()
    submitted_at: Mapped[datetime] = created()
    submitted_by: Mapped[uuid.UUID] = mapped_column(Uuid)
    late: Mapped[bool] = mapped_column(Boolean, default=False)


class GuestEntry(Base):
    __tablename__ = "guest_entry"
    id: Mapped[uuid.UUID] = pk()
    list_version_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("guest_list_version.id"), index=True)
    full_name: Mapped[str] = mapped_column(String(200))
    organization: Mapped[str | None] = mapped_column(String(200))
    window_from: Mapped[datetime] = ts(False)
    window_to: Mapped[datetime] = ts(False)
    host_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    approved: Mapped[bool] = mapped_column(Boolean, default=True)  # добавленный позже требует адресного одобрения


class Visit(Base):
    """Факт посещения отдельно от утверждения (VIS-03, §21)."""
    __tablename__ = "visit"
    id: Mapped[uuid.UUID] = pk()
    booking_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("booking.id"), index=True)
    guest_entry_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("guest_entry.id"))
    full_name: Mapped[str] = mapped_column(String(200))
    status: Mapped[str] = mapped_column(String(16))  # waiting | inside | left | rejected | overdue
    checkpoint_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("checkpoint.id"))
    pass_number: Mapped[str | None] = mapped_column(String(40))
    checkin_at: Mapped[datetime | None] = ts()
    checkin_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    checkout_at: Mapped[datetime | None] = ts()
    checkout_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    pass_returned: Mapped[bool] = mapped_column(Boolean, default=False)
    list_version: Mapped[int | None] = mapped_column(Integer)
    decided_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()


class AdminTask(Base, Versioned):
    __tablename__ = "admin_task"
    id: Mapped[uuid.UUID] = pk()
    number: Mapped[int] = mapped_column(Integer, unique=True)
    title: Mapped[str] = mapped_column(String(120))  # короткое нейтральное название для уведомлений
    description: Mapped[str | None] = mapped_column(Text)
    assignee_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"), index=True)
    department: Mapped[str | None] = mapped_column(String(80))
    due_at: Mapped[datetime | None] = ts()
    priority: Mapped[str] = mapped_column(String(10), default="normal")  # low|normal|high
    status: Mapped[str] = mapped_column(String(16), default="new")  # new|in_progress|waiting|done|cancelled
    entity_type: Mapped[str | None] = mapped_column(String(20))  # event | booking | project
    entity_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    result: Mapped[str | None] = mapped_column(Text)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()


class AdminTaskHistory(Base):
    __tablename__ = "admin_task_history"
    id: Mapped[uuid.UUID] = pk()
    task_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("admin_task.id"), index=True)
    at: Mapped[datetime] = created()
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    field: Mapped[str] = mapped_column(String(30))
    old: Mapped[str | None] = mapped_column(String(300))
    new: Mapped[str | None] = mapped_column(String(300))


class TaskSource(Base):
    """Связь задачи с источником в Telegram. Повтор по ID источника возвращает ту же карточку (TG-01)."""
    __tablename__ = "task_source"
    __table_args__ = (UniqueConstraint("chat_id", "message_id"),)
    id: Mapped[uuid.UUID] = pk()
    chat_id: Mapped[int] = mapped_column(BigInteger)
    message_id: Mapped[int] = mapped_column(BigInteger)
    inbox_item_id: Mapped[uuid.UUID] = mapped_column(Uuid)


class TelegramChat(Base):
    __tablename__ = "telegram_chat"
    id: Mapped[uuid.UUID] = pk()
    chat_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    title: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))  # group | supergroup | channel
    allowed: Mapped[bool] = mapped_column(Boolean, default=True)
    coordinator_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("person.id"))
    public_username: Mapped[str | None] = mapped_column(String(100))


class TelegramBinding(Base):
    __tablename__ = "telegram_binding"
    id: Mapped[uuid.UUID] = pk()
    telegram_user_id: Mapped[int] = mapped_column(BigInteger, unique=True)
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    bound_at: Mapped[datetime] = created()
    unbound_at: Mapped[datetime | None] = ts()
    digest_hour: Mapped[int] = mapped_column(Integer, default=8)


class TelegramLinkCode(Base):
    __tablename__ = "telegram_link_code"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(12), unique=True)
    telegram_user_id: Mapped[int] = mapped_column(BigInteger)
    created_at: Mapped[datetime] = created()
    expires_at: Mapped[datetime] = ts(False)
    confirmed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class TelegramUpdate(Base):
    """Дедупликация update_id (TG-04)."""
    __tablename__ = "telegram_update"
    update_id: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    received_at: Mapped[datetime] = created()


class InboxItem(Base):
    """Очередь «Разобрать» координатора (TG-01)."""
    __tablename__ = "inbox_item"
    id: Mapped[uuid.UUID] = pk()
    chat_id: Mapped[int | None] = mapped_column(BigInteger)
    message_id: Mapped[int | None] = mapped_column(BigInteger)
    source_link: Mapped[str | None] = mapped_column(String(400))
    text: Mapped[str] = mapped_column(Text)
    from_user_id: Mapped[int | None] = mapped_column(BigInteger)
    status: Mapped[str] = mapped_column(String(16), default="new")  # new | task | event | linked | dismissed
    task_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    event_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    possible_duplicate_of: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()


class TelegramOutbound(Base):
    """Журнал отправок бота; в тестовом режиме — единственный «канал» доставки."""
    __tablename__ = "telegram_outbound"
    id: Mapped[uuid.UUID] = pk()
    chat_id: Mapped[int] = mapped_column(BigInteger, index=True)
    text: Mapped[str] = mapped_column(Text)
    created_at: Mapped[datetime] = created()
    status: Mapped[str] = mapped_column(String(10), default="sent")
    mode: Mapped[str] = mapped_column(String(10), default="fake")


class TestFlag(Base):
    """Флаги имитаторов в тестовом режиме (например, «Google Calendar недоступен»)."""
    __tablename__ = "test_flag"
    key: Mapped[str] = mapped_column(String(60), primary_key=True)
    value: Mapped[str] = mapped_column(String(200))
