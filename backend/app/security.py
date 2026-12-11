"""Сеансы, роли и серверная проверка прав (IAM-01..03, ARCH-02 «все запросы проверяют права на сервере»)."""
import hashlib
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import timedelta

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from fastapi import Depends, Request
from sqlalchemy import select, or_
from sqlalchemy.orm import Session

from . import clock
from .config import get_settings
from .db import get_db
from .errors import ApiError, unauthorized, forbidden
from .models import Account, Person, RoleAssignment, UserSession, GuardianLink, ClassMembership

COOKIE = "sham_session"
_ph = PasswordHasher()

STAFF_ROLES = {"teacher", "homeroom", "mentor", "deputy", "coordinator", "career", "guard", "guard_head",
               "duty", "hr", "nurse", "it", "auditor", "admin", "director", "pavilion"}
ROLE_TITLES = {
    "student": "Ученик", "guardian": "Родитель", "teacher": "Учитель", "homeroom": "Классный руководитель",
    "mentor": "Ментор", "deputy": "Завуч", "coordinator": "Координатор", "career": "Профориентатор",
    "guard": "Охрана", "guard_head": "Руководитель охраны", "duty": "Дежурный", "hr": "HR", "nurse": "Медработник",
    "it": "ИТ", "auditor": "Аудитор", "admin": "Администратор", "director": "Директор",
    "pavilion": "Ответственный за павильон",
}


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(h: str | None, pw: str) -> bool:
    if not h:
        return False
    try:
        return _ph.verify(h, pw)
    except VerifyMismatchError:
        return False
    except Exception:
        return False


@dataclass
class Actor:
    person: Person
    account: Account
    session: UserSession
    roles: list[RoleAssignment] = field(default_factory=list)
    child_ids: set = field(default_factory=set)  # дети в пределах действующей проверенной связи

    @property
    def id(self) -> uuid.UUID:
        return self.person.id

    def has(self, role: str, scope_type: str | None = None, scope_id=None) -> bool:
        for r in self.roles:
            if r.role != role:
                continue
            if scope_id is None or (r.scope_type == scope_type and str(r.scope_id) == str(scope_id)):
                return True
        return False

    def any(self, *roles: str) -> bool:
        return any(self.has(r) for r in roles)

    def scopes(self, role: str, scope_type: str) -> set[str]:
        return {r.scope_id for r in self.roles if r.role == role and r.scope_type == scope_type and r.scope_id}

    @property
    def role_names(self) -> list[str]:
        names = sorted({r.role for r in self.roles})
        if self.child_ids:
            names.insert(0, "guardian")
        if self.person.kind == "student":
            names.insert(0, "student")
        return names

    @property
    def is_staff(self) -> bool:
        return any(r.role in STAFF_ROLES for r in self.roles)

    def recently_reauthenticated(self) -> bool:
        s = self.session
        return bool(s.reauth_at and clock.now() - s.reauth_at <= timedelta(minutes=get_settings().reauth_minutes))


def active_roles(db: Session, person_id, at=None) -> list[RoleAssignment]:
    at = at or clock.now()
    return list(db.scalars(select(RoleAssignment).where(
        RoleAssignment.person_id == person_id, RoleAssignment.revoked_at.is_(None),
        RoleAssignment.valid_from <= at,
        or_(RoleAssignment.valid_to.is_(None), RoleAssignment.valid_to > at))))


def guardian_children(db: Session, guardian_id, on=None) -> set:
    on = on or clock.today_local()
    return set(db.scalars(select(GuardianLink.student_id).where(
        GuardianLink.guardian_id == guardian_id, GuardianLink.verification == "verified",
        GuardianLink.valid_from <= on, or_(GuardianLink.valid_to.is_(None), GuardianLink.valid_to >= on))))


def create_session(db: Session, account: Account, mfa: bool = False) -> str:
    token = secrets.token_urlsafe(32)
    now = clock.now()
    db.add(UserSession(token_hash=hash_token(token), account_id=account.id, created_at=now,
                       expires_at=now + timedelta(hours=get_settings().session_hours), mfa=mfa,
                       reauth_at=now, csrf=secrets.token_urlsafe(16)))
    db.flush()
    return token


def revoke_sessions(db: Session, account_id, reason: str) -> int:
    rows = db.scalars(select(UserSession).where(UserSession.account_id == account_id,
                                                UserSession.revoked_at.is_(None))).all()
    for s in rows:
        s.revoked_at, s.revoked_reason = clock.now(), reason
    return len(rows)


def _token_from(request: Request) -> tuple[str | None, bool]:
    auth = request.headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip(), True
    return request.cookies.get(COOKIE), False


def load_actor(db: Session, token: str | None) -> Actor | None:
    if not token:
        return None
    s = db.scalar(select(UserSession).where(UserSession.token_hash == hash_token(token)))
    now = clock.now()
    if not s or s.revoked_at or s.expires_at <= now:
        return None
    acc = db.get(Account, s.account_id)
    if not acc or acc.status != "active":
        return None
    person = db.get(Person, acc.person_id)
    if person.status != "active":
        return None
    actor = Actor(person=person, account=acc, session=s, roles=active_roles(db, person.id),
                  child_ids=guardian_children(db, person.id))
    return actor


def optional_actor(request: Request, db: Session = Depends(get_db)) -> Actor | None:
    token, bearer = _token_from(request)
    actor = load_actor(db, token)
    request.state.actor = actor
    if actor and not bearer and request.method in ("POST", "PUT", "PATCH", "DELETE"):
        request.state.needs_csrf = True
    return actor


async def _check_csrf(request: Request, actor: Actor):
    if not getattr(request.state, "needs_csrf", False):
        return
    sent = request.headers.get("x-csrf-token")
    if not sent:
        ctype = request.headers.get("content-type", "")
        if "form" in ctype:
            form = await request.form()
            sent = form.get("csrf")
    if not sent or not secrets.compare_digest(str(sent), actor.session.csrf):
        raise forbidden("Сеанс устарел, обновите страницу")


async def current_actor(request: Request, db: Session = Depends(get_db)) -> Actor:
    actor = optional_actor(request, db)
    if not actor:
        raise unauthorized()
    await _check_csrf(request, actor)
    # IAM-03: сотрудникам — многофакторная аутентификация
    if actor.is_staff and not actor.session.mfa and get_settings().oidc_require_mfa:
        if not request.url.path.startswith(("/mfa", "/logout", "/api/v1/auth")):
            raise ApiError(401, "mfa_required", "Требуется второй фактор")
    return actor


def require(*roles: str):
    """Зависимость: действующее назначение хотя бы одной из ролей."""
    async def dep(actor: Actor = Depends(current_actor)) -> Actor:
        names = set(actor.role_names)
        if not names.intersection(roles):
            raise forbidden()
        return actor
    return dep


def require_reauth(actor: Actor):
    """Повторное подтверждение родителем при выдаче согласия (IAM-03, §16 /trips/{id}/consents)."""
    if not actor.recently_reauthenticated():
        raise ApiError(401, "reauth_required", "Подтвердите вход паролем ещё раз")


def class_of(db: Session, student_id, on=None):
    on = on or clock.today_local()
    return db.scalar(select(ClassMembership.class_id).where(
        ClassMembership.person_id == student_id, ClassMembership.valid_from <= on,
        or_(ClassMembership.valid_to.is_(None), ClassMembership.valid_to >= on)))
