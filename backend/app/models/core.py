"""Люди, аккаунты, роли, справочник (IAM-01..03, ARCH-01 «Люди и занятия»), сквозные сущности."""
import uuid
from datetime import datetime, date

from sqlalchemy import (Boolean, Date, ForeignKey, Integer, String, Text, UniqueConstraint, Index,
                        Uuid, BigInteger)
from sqlalchemy.orm import Mapped, mapped_column, relationship

from ..db import Base
from .base import pk, ts, created, JSONType, Versioned


class Person(Base, Versioned):
    __tablename__ = "person"
    id: Mapped[uuid.UUID] = pk()
    kind: Mapped[str] = mapped_column(String(16))  # student | staff | guardian | guest
    last_name: Mapped[str] = mapped_column(String(120))
    first_name: Mapped[str] = mapped_column(String(120))
    middle_name: Mapped[str | None] = mapped_column(String(120))
    birth_date: Mapped[date | None] = mapped_column(Date)
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | inactive
    email: Mapped[str | None] = mapped_column(String(200))
    phone: Mapped[str | None] = mapped_column(String(40))
    grade: Mapped[int | None] = mapped_column(Integer)  # для ученика: параллель (для фильтров каталога)
    created_at: Mapped[datetime] = created()

    @property
    def full_name(self) -> str:
        return " ".join(p for p in (self.last_name, self.first_name, self.middle_name) if p)

    @property
    def short_name(self) -> str:
        return f"{self.last_name} {self.first_name[:1]}." if self.first_name else self.last_name


class ExternalRef(Base):
    """Источник + тип + внешний ключ уникальны (IMP-02, ARCH-01 «Интеграции»)."""
    __tablename__ = "external_ref"
    __table_args__ = (UniqueConstraint("source", "ref_type", "external_id"),)
    id: Mapped[uuid.UUID] = pk()
    source: Mapped[str] = mapped_column(String(40))  # edupage | nobd | school | skud | hr | prototype
    ref_type: Mapped[str] = mapped_column(String(40))  # person | class | subject | room | lesson ...
    external_id: Mapped[str] = mapped_column(String(120))
    entity_type: Mapped[str] = mapped_column(String(40))
    entity_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    created_at: Mapped[datetime] = created()
    import_batch_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)


class Account(Base):
    """Ключ аккаунта — внутренний ID и пара issuer/sub (IAM-01)."""
    __tablename__ = "account"
    __table_args__ = (UniqueConstraint("oidc_issuer", "oidc_sub"),)
    id: Mapped[uuid.UUID] = pk()
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), unique=True)
    login: Mapped[str | None] = mapped_column(String(200), unique=True)  # для родителей
    oidc_issuer: Mapped[str | None] = mapped_column(String(300))
    oidc_sub: Mapped[str | None] = mapped_column(String(300))
    password_hash: Mapped[str | None] = mapped_column(String(300))
    totp_secret: Mapped[str | None] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | blocked
    recovery_channel: Mapped[str | None] = mapped_column(String(16))  # email | phone
    recovery_contact: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = created()
    person: Mapped[Person] = relationship()


class Invitation(Base):
    """Индивидуальное приглашение родителя после проверки представительства (IAM-02)."""
    __tablename__ = "invitation"
    id: Mapped[uuid.UUID] = pk()
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    purpose: Mapped[str] = mapped_column(String(20), default="invite")  # invite | recovery
    expires_at: Mapped[datetime] = ts(False)
    used_at: Mapped[datetime | None] = ts()
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = created()


class UserSession(Base):
    __tablename__ = "user_session"
    id: Mapped[uuid.UUID] = pk()
    token_hash: Mapped[str] = mapped_column(String(128), unique=True)
    account_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("account.id"), index=True)
    created_at: Mapped[datetime] = created()
    expires_at: Mapped[datetime] = ts(False)
    revoked_at: Mapped[datetime | None] = ts()
    revoked_reason: Mapped[str | None] = mapped_column(String(60))
    reauth_at: Mapped[datetime | None] = ts()
    mfa: Mapped[bool] = mapped_column(Boolean, default=False)
    csrf: Mapped[str] = mapped_column(String(64))


class RoleAssignment(Base):
    """У человека много ролей и назначений с интервалами (ARCH-01). Замещение ограничено временем (§4)."""
    __tablename__ = "role_assignment"
    id: Mapped[uuid.UUID] = pk()
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    role: Mapped[str] = mapped_column(String(30), index=True)
    scope_type: Mapped[str | None] = mapped_column(String(30))  # class | direction | trip | school
    scope_id: Mapped[str | None] = mapped_column(String(120))
    valid_from: Mapped[datetime] = ts(False)
    valid_to: Mapped[datetime | None] = ts()
    granted_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reason: Mapped[str | None] = mapped_column(String(300))
    revoked_at: Mapped[datetime | None] = ts()
    created_at: Mapped[datetime] = created()


class ClassGroup(Base):
    __tablename__ = "class_group"
    id: Mapped[uuid.UUID] = pk()
    code: Mapped[str] = mapped_column(String(20))  # «8А»
    grade: Mapped[int] = mapped_column(Integer)
    shift: Mapped[int] = mapped_column(Integer, default=1)
    academic_year: Mapped[str] = mapped_column(String(9))  # 2026-2027
    __table_args__ = (UniqueConstraint("code", "academic_year"),)


class ClassMembership(Base):
    __tablename__ = "class_membership"
    id: Mapped[uuid.UUID] = pk()
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    class_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("class_group.id"), index=True)
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)


class StudyGroup(Base):
    """Учебная подгруппа (EDU-02)."""
    __tablename__ = "study_group"
    id: Mapped[uuid.UUID] = pk()
    class_id: Mapped[uuid.UUID | None] = mapped_column(ForeignKey("class_group.id"))
    name: Mapped[str] = mapped_column(String(80))


class StudyGroupMember(Base):
    __tablename__ = "study_group_member"
    __table_args__ = (UniqueConstraint("group_id", "person_id"),)
    id: Mapped[uuid.UUID] = pk()
    group_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("study_group.id"))
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"))


class GuardianLink(Base):
    """Связь представителя и ребёнка: срок и статус проверки (IAM-02, IMP «Справочник»)."""
    __tablename__ = "guardian_link"
    __table_args__ = (UniqueConstraint("guardian_id", "student_id", "valid_from"),)
    id: Mapped[uuid.UUID] = pk()
    guardian_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    student_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    relation: Mapped[str] = mapped_column(String(40), default="родитель")
    valid_from: Mapped[date] = mapped_column(Date)
    valid_to: Mapped[date | None] = mapped_column(Date)
    verification: Mapped[str] = mapped_column(String(16), default="pending")  # pending|verified|disputed|revoked
    verified_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    verified_at: Mapped[datetime | None] = ts()


class Employment(Base):
    __tablename__ = "employment"
    id: Mapped[uuid.UUID] = pk()
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    hr_id: Mapped[str] = mapped_column(String(60), unique=True)
    position: Mapped[str] = mapped_column(String(120))
    department: Mapped[str | None] = mapped_column(String(120))
    start_at: Mapped[datetime] = ts(False)
    end_at: Mapped[datetime | None] = ts()
    status: Mapped[str] = mapped_column(String(16), default="active")  # active | terminating | terminated


class AuditEvent(Base):
    """Журнал аудита. Без диагнозов, причин, токенов и содержимого файлов (SEC-02)."""
    __tablename__ = "audit_event"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = created()
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    action: Mapped[str] = mapped_column(String(60), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(60), index=True)
    request_id: Mapped[str | None] = mapped_column(String(40))
    details: Mapped[dict | None] = mapped_column(JSONType)


class Outbox(Base):
    """Решение и исходящее событие сохраняются в одной транзакции (ARCH-02)."""
    __tablename__ = "outbox"
    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    event_id: Mapped[uuid.UUID] = mapped_column(Uuid, unique=True)
    topic: Mapped[str] = mapped_column(String(60), index=True)
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(60))
    entity_version: Mapped[int | None] = mapped_column(Integer)
    payload: Mapped[dict] = mapped_column(JSONType)
    occurred_at: Mapped[datetime] = created()
    available_at: Mapped[datetime] = created()
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|done|dead
    last_error: Mapped[str | None] = mapped_column(Text)
    delivered_at: Mapped[datetime | None] = ts()


class IdempotencyRecord(Base):
    __tablename__ = "idempotency_record"
    __table_args__ = (UniqueConstraint("actor_key", "key"),)
    id: Mapped[uuid.UUID] = pk()
    actor_key: Mapped[str] = mapped_column(String(80))
    key: Mapped[str] = mapped_column(String(120))
    endpoint: Mapped[str] = mapped_column(String(200))
    request_hash: Mapped[str] = mapped_column(String(64))
    status_code: Mapped[int] = mapped_column(Integer)
    body: Mapped[dict | None] = mapped_column(JSONType)
    created_at: Mapped[datetime] = created()


class Notification(Base):
    """Уведомление в портале. Текст нейтральный; подробности — только по ссылке с входом."""
    __tablename__ = "notification"
    id: Mapped[uuid.UUID] = pk()
    person_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("person.id"), index=True)
    kind: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(200))
    link: Mapped[str | None] = mapped_column(String(300))
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(60))
    created_at: Mapped[datetime] = created()
    read_at: Mapped[datetime | None] = ts()
    ack_required: Mapped[bool] = mapped_column(Boolean, default=False)
    acked_at: Mapped[datetime | None] = ts()
    dedupe_key: Mapped[str | None] = mapped_column(String(160), unique=True)


class FileAsset(Base):
    """Вложение: версия, владелец, классификация и контрольная сумма (ARCH-01)."""
    __tablename__ = "file_asset"
    id: Mapped[uuid.UUID] = pk()
    owner_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    filename: Mapped[str] = mapped_column(String(300))
    content_type: Mapped[str] = mapped_column(String(120))
    size: Mapped[int] = mapped_column(BigInteger, default=0)
    sha256: Mapped[str | None] = mapped_column(String(64))
    storage_path: Mapped[str | None] = mapped_column(String(400))
    external_url: Mapped[str | None] = mapped_column(String(600))  # ссылка на Drive и т. п.
    external_id: Mapped[str | None] = mapped_column(String(200))
    classification: Mapped[str] = mapped_column(String(20), default="school")  # school|restricted|family
    archive_status: Mapped[str] = mapped_column(String(20), default="none")  # none|archived|link_only
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = created()


class Incident(Base):
    """Инциденты поста и задачи сверки (PASS-03, HR-02, VIS-03, DASH-03)."""
    __tablename__ = "incident"
    id: Mapped[uuid.UUID] = pk()
    kind: Mapped[str] = mapped_column(String(40), index=True)
    # return_not_confirmed | exit_without_permit | late_return | unclosed_visit | guest_waiting |
    # revocation_unconfirmed | reconcile | care_supplies | trip_return_overdue | late_entry_check
    status: Mapped[str] = mapped_column(String(16), default="open", index=True)  # open|acknowledged|escalated|closed
    dedupe_key: Mapped[str] = mapped_column(String(160), unique=True)
    title: Mapped[str] = mapped_column(String(200))
    student_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    subject_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    entity_type: Mapped[str | None] = mapped_column(String(40))
    entity_id: Mapped[str | None] = mapped_column(String(60))
    opened_at: Mapped[datetime] = created()
    notified_at: Mapped[datetime | None] = ts()
    acked_at: Mapped[datetime | None] = ts()
    acked_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    escalated_at: Mapped[datetime | None] = ts()
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    closed_at: Mapped[datetime | None] = ts()
    closed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    closure_basis: Mapped[str | None] = mapped_column(String(300))
    details: Mapped[dict | None] = mapped_column(JSONType)


class IncidentAction(Base):
    __tablename__ = "incident_action"
    id: Mapped[uuid.UUID] = pk()
    incident_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("incident.id"), index=True)
    at: Mapped[datetime] = created()
    actor_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    action: Mapped[str] = mapped_column(String(30))  # notified|ack|escalated|contact_attempt|note|linked|closed
    note: Mapped[str | None] = mapped_column(Text)
