"""OpenID Connect школьного провайдера (IAM-01): Authorization Code + PKCE, проверка издателя, аудитории и подписи.
Ключ аккаунта — пара issuer/sub; смена почты не создаёт нового человека. Требует настроек школы (OIDC_*)."""
import base64
import hashlib
import secrets
from functools import lru_cache
from urllib.parse import urlencode

import httpx
import jwt
from sqlalchemy import select
from sqlalchemy.orm import Session

from ..config import get_settings
from ..errors import ApiError
from ..models import Account, Person


@lru_cache
def discovery() -> dict:
    s = get_settings()
    r = httpx.get(s.oidc_issuer.rstrip("/") + "/.well-known/openid-configuration", timeout=10)
    r.raise_for_status()
    return r.json()


def authorize_url(redirect_uri: str) -> tuple[str, dict]:
    s = get_settings()
    state, nonce, verifier = secrets.token_urlsafe(16), secrets.token_urlsafe(16), secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = {"response_type": "code", "client_id": s.oidc_client_id, "redirect_uri": redirect_uri,
         "scope": "openid email profile", "state": state, "nonce": nonce, "code_challenge": challenge,
         "code_challenge_method": "S256"}
    return discovery()["authorization_endpoint"] + "?" + urlencode(q), {"state": state, "nonce": nonce,
                                                                         "verifier": verifier}


def exchange(code: str, redirect_uri: str, verifier: str, nonce: str) -> dict:
    s = get_settings()
    d = discovery()
    r = httpx.post(d["token_endpoint"], data={"grant_type": "authorization_code", "code": code,
                                              "redirect_uri": redirect_uri, "client_id": s.oidc_client_id,
                                              "client_secret": s.oidc_client_secret, "code_verifier": verifier},
                   timeout=10)
    r.raise_for_status()
    id_token = r.json()["id_token"]
    jwks = jwt.PyJWKClient(d["jwks_uri"])
    key = jwks.get_signing_key_from_jwt(id_token)
    claims = jwt.decode(id_token, key.key, algorithms=["RS256", "ES256"], audience=s.oidc_client_id,
                        issuer=d["issuer"])
    if claims.get("nonce") != nonce:
        raise ApiError(401, "oidc_nonce", "Ошибка входа")
    return claims


def account_for(db: Session, claims: dict) -> tuple[Account, bool]:
    """Находит аккаунт по issuer/sub. Новый человек не создаётся: аккаунт заводит администратор по справочнику."""
    acc = db.scalar(select(Account).where(Account.oidc_issuer == claims["iss"], Account.oidc_sub == claims["sub"]))
    if not acc:
        email = (claims.get("email") or "").lower()
        p = db.scalar(select(Person).where(Person.email == email, Person.kind.in_(["staff", "student"]))) if email else None
        if not p or db.scalar(select(Account).where(Account.person_id == p.id)):
            raise ApiError(403, "no_account", "Для этой учётной записи нет действующего назначения в SHAM")
        acc = Account(person_id=p.id, oidc_issuer=claims["iss"], oidc_sub=claims["sub"])
        db.add(acc)
        db.flush()
    amr = set(claims.get("amr") or [])
    return acc, bool(amr & {"mfa", "otp", "hwk", "swk", "sms"})
