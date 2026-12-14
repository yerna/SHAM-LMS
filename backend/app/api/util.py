import json

from fastapi import Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import JSONResponse
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.orm import Session

from ..security import Actor
from ..services.common import idem_lookup, idem_store


def ser(obj, exclude=()):
    if obj is None:
        return None
    if isinstance(obj, (list, tuple)):
        return [ser(o, exclude) for o in obj]
    if isinstance(obj, dict):
        return jsonable_encoder(obj)
    out = {}
    for c in sa_inspect(obj).mapper.column_attrs:
        if c.key in exclude or c.key in ("password_hash", "totp_secret", "token_hash", "gateway_key_hash", "span"):
            continue
        out[_camel(c.key)] = getattr(obj, c.key)
    return jsonable_encoder(out)


def _camel(s: str) -> str:
    parts = s.split("_")
    return parts[0] + "".join(p.capitalize() for p in parts[1:])


def command(db: Session, actor_key: str, request: Request, body, fn, status: int = 200):
    """Команда с побочным эффектом: ключ идемпотентности, одна транзакция (§16, ARCH-02)."""
    key = request.headers.get("idempotency-key")
    endpoint = f"{request.method} {request.url.path}"
    prev = idem_lookup(db, actor_key, key, endpoint, body)
    if prev:
        return JSONResponse(prev["body"], status_code=prev["status"], headers={"Idempotent-Replay": "true"})
    result = fn()
    payload = jsonable_encoder(result)
    idem_store(db, actor_key, key, endpoint, body, status, payload)
    db.commit()
    return JSONResponse(payload, status_code=status)


def akey(actor: Actor) -> str:
    return f"person:{actor.id}"
