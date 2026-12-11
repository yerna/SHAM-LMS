"""Справочник: люди, связи представителей, назначения ролей, приглашения и вход (IAM-01..03)."""
import secrets
import uuid
from datetime import date, timedelta

from sqlalchemy import select, or_, func
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..errors import not_found, forbidden, invalid, conflict, ApiError
from ..models import (Person, Account, Invitation, RoleAssignment, GuardianLink, ClassMembership, ClassGroup,
                      Employment, ExternalRef, UserSession, Permit)
from ..security import (Actor, hash_token, hash_password, verify_password, create_session, revoke_sessions,
                        STAFF_ROLES, ROLE_TITLES, active_roles)
from .common import audit, notify, parse_dt

ADMIN = ("admin",)


def search_people(db: Session, actor: Actor, q: str | None = None, kind: str | None = None, class_id=None,
                  limit=100) -> list[Person]:
    if not actor.any("admin", "deputy", "coordinator", "hr", "director", "it", "nurse", "career", "mentor",
                     "pavilion", "duty", "guard", "guard_head", "homeroom", "teacher"):
        raise forbidden()
    query = select(Person)
    if q:
        like = f"%{q.strip()}%"
        query = query.where(or_(Person.last_name.ilike(like), Person.first_name.ilike(like),
                                (Person.last_name + " " + Person.first_name).ilike(like)))
    if kind:
        query = query.where(Person.kind == kind)
    if class_id:
        query = query.join(ClassMembership, ClassMembership.person_id == Person.id).where(
            ClassMembership.class_id == class_id, ClassMembership.valid_to.is_(None))
    return list(db.scalars(query.order_by(Person.last_name, Person.first_name).limit(limit)))


def person_card(db: Session, actor: Actor, pid) -> dict:
    p = db.get(Person, pid)
    if not p:
        raise not_found()
    full = actor.any("admin", "deputy", "hr", "it")
    if not full and not actor.is_staff:
        raise not_found()
    cls = db.execute(select(ClassGroup, ClassMembership).join(ClassMembership, ClassMembership.class_id == ClassGroup.id)
                     .where(ClassMembership.person_id == p.id).order_by(ClassMembership.valid_from)).all()
    links = db.scalars(select(GuardianLink).where(or_(GuardianLink.student_id == p.id,
                                                      GuardianLink.guardian_id == p.id))).all()
    return {"person": p,
            "refs": db.scalars(select(ExternalRef).where(ExternalRef.entity_id == p.id)).all() if full else [],
            "roles": db.scalars(select(RoleAssignment).where(RoleAssignment.person_id == p.id)
                                .order_by(RoleAssignment.valid_from.desc())).all() if full else [],
            "classes": cls, "links": [(l, db.get(Person, l.guardian_id), db.get(Person, l.student_id)) for l in links]
            if full else [],
            "employment": db.scalars(select(Employment).where(Employment.person_id == p.id)).all() if full else [],
            "account": db.scalar(select(Account).where(Account.person_id == p.id)) if full else None}


def create_person(db: Session, actor: Actor, data: dict) -> Person:
    if not actor.any(*ADMIN):
        raise forbidden()
    if data.get("kind") not in ("student", "staff", "guardian"):
        raise invalid("Тип записи: ученик, сотрудник, представитель", {"kind": "enum"})
    if not data.get("lastName") or not data.get("firstName"):
        raise invalid("ФИО обязательно", {"lastName": "required"})
    p = Person(kind=data["kind"], last_name=data["lastName"].strip(), first_name=data["firstName"].strip(),
               middle_name=(data.get("middleName") or "").strip() or None, email=data.get("email") or None,
               phone=data.get("phone") or None)
    db.add(p)
    db.flush()
    if data.get("externalId"):
        db.add(ExternalRef(source=data.get("source") or "school", ref_type="person", external_id=data["externalId"],
                           entity_type="person", entity_id=p.id))
    if data.get("classId") and p.kind == "student":
        cls = db.get(ClassGroup, data["classId"])
        p.grade = cls.grade
        db.add(ClassMembership(person_id=p.id, class_id=cls.id, valid_from=clock.today_local()))
    audit(db, actor.id, "person.created", "person", p.id)
    return p


def grant_role(db: Session, actor: Actor, person_id, role: str, scope_type=None, scope_id=None, valid_from=None,
               valid_to=None, reason: str | None = None) -> RoleAssignment:
    """Назначения доступа подтверждает уполномоченный сотрудник; выдача прав журналируется (SEC-02)."""
    if not actor.any("admin", "deputy"):
        raise forbidden()
    if role not in ROLE_TITLES or role in ("student", "guardian"):
        raise invalid("Неизвестная роль", {"role": "enum"})
    if role in ("nurse", "admin", "it", "auditor", "hr") and not actor.has("admin"):
        raise forbidden("Эту роль назначает администратор")
    p = db.get(Person, person_id)
    if not p or p.kind != "staff":
        raise invalid("Роли сотрудников назначаются сотрудникам", {"personId": "kind"})
    ra = RoleAssignment(person_id=p.id, role=role, scope_type=(scope_type or None) if scope_id else None, scope_id=str(scope_id) if scope_id else None,
                        valid_from=parse_dt(valid_from) or clock.now(), valid_to=parse_dt(valid_to),
                        granted_by=actor.id, reason=reason, created_at=clock.now())
    db.add(ra)
    db.flush()
    audit(db, actor.id, "role.granted", "role_assignment", ra.id, role=role, scope=scope_type)
    return ra


def revoke_role(db: Session, actor: Actor, ra_id, reason: str):
    if not actor.any("admin", "deputy"):
        raise forbidden()
    ra = db.get(RoleAssignment, ra_id)
    if not ra:
        raise not_found()
    ra.revoked_at = clock.now()
    ra.valid_to = min(ra.valid_to, clock.now()) if ra.valid_to else clock.now()
    audit(db, actor.id, "role.revoked", "role_assignment", ra.id, role=ra.role)
    return ra


def add_guardian_link(db: Session, actor: Actor, guardian_id, student_id, relation: str, valid_from=None,
                      valid_to=None) -> GuardianLink:
    if not actor.any("admin", "deputy"):
        raise forbidden()
    g, s = db.get(Person, guardian_id), db.get(Person, student_id)
    if not g or not s or g.kind != "guardian" or s.kind != "student":
        raise invalid("Связь представителя и ученика", {"guardianId": "kind"})
    gl = GuardianLink(guardian_id=g.id, student_id=s.id, relation=relation or "родитель",
                      valid_from=date.fromisoformat(valid_from) if valid_from else clock.today_local(),
                      valid_to=date.fromisoformat(valid_to) if valid_to else None, verification="pending")
    db.add(gl)
    db.flush()
    audit(db, actor.id, "guardian_link.created", "guardian_link", gl.id)
    return gl


def verify_link(db: Session, actor: Actor, link_id, status: str):
    """Проверка представительства школой. Спор → заявка сотруднику (IAM-02)."""
    if not actor.any("admin", "deputy"):
        raise forbidden()
    if status not in ("verified", "disputed", "revoked"):
        raise invalid("Статус проверки", {"status": "enum"})
    gl = db.get(GuardianLink, link_id)
    if not gl:
        raise not_found()
    gl.verification, gl.verified_by, gl.verified_at = status, actor.id, clock.now()
    if status == "revoked":
        gl.valid_to = clock.today_local() - timedelta(days=1)
    if status == "disputed":
        from .tasks import create_task
        create_task(db, actor.id, {"title": "Спор о полномочиях представителя", "assigneeId": actor.id,
                                   "dueAt": clock.now() + timedelta(days=2), "priority": "high"})
    audit(db, actor.id, f"guardian_link.{status}", "guardian_link", gl.id)
    return gl


def invite_guardian(db: Session, actor: Actor, guardian_id) -> str:
    """Индивидуальное приглашение после проверки представительства. Самопривязка исключена (IAM-02)."""
    if not actor.any("admin", "deputy"):
        raise forbidden()
    g = db.get(Person, guardian_id)
    if not g or g.kind != "guardian":
        raise not_found()
    if not db.scalar(select(GuardianLink.id).where(GuardianLink.guardian_id == g.id,
                                                   GuardianLink.verification == "verified")):
        raise conflict("not_verified", "Сначала подтвердите представительство")
    token = secrets.token_urlsafe(24)
    db.add(Invitation(person_id=g.id, token_hash=hash_token(token), purpose="invite",
                      expires_at=clock.now() + timedelta(days=7), created_by=actor.id))
    audit(db, actor.id, "guardian.invited", "person", g.id)
    return token


def accept_invitation(db: Session, token: str, login: str, password: str, channel: str, contact: str) -> Account:
    inv = db.scalar(select(Invitation).where(Invitation.token_hash == hash_token(token)))
    if not inv or inv.used_at or inv.expires_at < clock.now():
        raise not_found()
    if len(password) < 10:
        raise invalid("Пароль не короче 10 символов", {"password": "too_short"})
    if not login or db.scalar(select(Account.id).where(Account.login == login.lower())):
        raise invalid("Логин занят", {"login": "taken"})
    acc = db.scalar(select(Account).where(Account.person_id == inv.person_id))
    if inv.purpose == "invite":
        if acc:
            raise conflict("account_exists")
        acc = Account(person_id=inv.person_id, login=login.lower(), password_hash=hash_password(password),
                      recovery_channel=channel, recovery_contact=contact, created_at=clock.now())
        db.add(acc)
    inv.used_at = clock.now()
    db.flush()
    audit(db, acc.person_id, "account.activated", "account", acc.id)
    return acc


def start_recovery(db: Session, login: str) -> str | None:
    """Восстановление по подтверждённому каналу. Ответ не раскрывает существование логина."""
    acc = db.scalar(select(Account).where(Account.login == (login or "").lower()))
    if not acc or not acc.recovery_contact:
        return None
    token = secrets.token_urlsafe(24)
    db.add(Invitation(person_id=acc.person_id, token_hash=hash_token(token), purpose="recovery",
                      expires_at=clock.now() + timedelta(hours=1)))
    # Отправка по каналу: в тестовом режиме ссылка видна в журнале уведомлений (outbox)
    from .common import emit
    emit(db, "AccountRecovery", "account", acc.id, channel=acc.recovery_channel)
    return token


def finish_recovery(db: Session, token: str, password: str):
    inv = db.scalar(select(Invitation).where(Invitation.token_hash == hash_token(token),
                                             Invitation.purpose == "recovery"))
    if not inv or inv.used_at or inv.expires_at < clock.now():
        raise not_found()
    if len(password) < 10:
        raise invalid("Пароль не короче 10 символов", {"password": "too_short"})
    acc = db.scalar(select(Account).where(Account.person_id == inv.person_id))
    acc.password_hash = hash_password(password)
    inv.used_at = clock.now()
    revoke_sessions(db, acc.id, "password_reset")
    audit(db, acc.person_id, "account.password_reset", "account", acc.id)


def password_login(db: Session, login: str, password: str) -> str:
    acc = db.scalar(select(Account).where(Account.login == (login or "").lower()))
    if not acc or acc.status != "active" or not verify_password(acc.password_hash, password or ""):
        raise ApiError(401, "invalid_credentials", "Неверный логин или пароль")
    audit(db, acc.person_id, "auth.login", "account", acc.id, method="password")
    return create_session(db, acc, mfa=False)


def reauth(db: Session, actor: Actor, password: str):
    """Повторное подтверждение родителя паролем перед согласием (IAM-03)."""
    if not verify_password(actor.account.password_hash, password or ""):
        if get_settings().is_test_mode and not actor.account.password_hash and password == "test":
            pass
        else:
            raise ApiError(401, "invalid_credentials", "Неверный пароль")
    actor.session.reauth_at = clock.now()


def block_account(db: Session, actor: Actor, person_id, reason: str):
    """Срочная блокировка при утрате доступа: отзыв сеансов, проверка незавершённых заявок (IAM-03)."""
    if not actor.any("admin", "deputy", "it"):
        raise forbidden()
    acc = db.scalar(select(Account).where(Account.person_id == person_id))
    if not acc:
        raise not_found()
    acc.status = "blocked"
    n = revoke_sessions(db, acc.id, "blocked")
    pending = db.scalars(select(Permit).where(Permit.guardian_id == person_id,
                                              Permit.status.in_(["submitted", "homeroom_approved", "published"]))).all()
    if pending:
        from .tasks import create_task
        create_task(db, actor.id, {"title": f"Проверить заявки заблокированного аккаунта ({len(pending)})",
                                   "assigneeId": actor.id, "priority": "high", "dueAt": clock.now() + timedelta(hours=2)})
    audit(db, actor.id, "account.blocked", "account", acc.id, sessions=n)
    return acc


def dev_login(db: Session, person_id) -> str:
    """ТЕСТОВЫЙ РЕЖИМ: вход выбором синтетического пользователя (с подтверждённой MFA)."""
    if not get_settings().is_test_mode:
        raise not_found()
    acc = db.scalar(select(Account).where(Account.person_id == person_id))
    if not acc:
        p = db.get(Person, person_id)
        if not p:
            raise not_found()
        acc = Account(person_id=p.id, login=None, oidc_issuer="test-idp", oidc_sub=f"test:{p.id}",
                      created_at=clock.now())
        db.add(acc)
        db.flush()
    if acc.status != "active":
        raise ApiError(401, "blocked", "Учётная запись заблокирована")
    audit(db, acc.person_id, "auth.login", "account", acc.id, method="test")
    return create_session(db, acc, mfa=True)
