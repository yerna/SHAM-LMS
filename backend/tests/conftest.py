import os
import subprocess
import sys
from datetime import datetime

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://postgres@localhost:5432/sham_test")
os.environ.setdefault("CARE_DATABASE_URL", "postgresql+psycopg://postgres@localhost:5432/sham_care_test")
os.environ["APP_MODE"] = "test"
os.environ.setdefault("FILE_STORAGE_DIR", "/tmp/sham-test-files")
os.environ.setdefault("CARE_STORAGE_DIR", "/tmp/sham-test-care")

import pytest
from fastapi.testclient import TestClient

ROOT = os.path.dirname(os.path.dirname(__file__))


@pytest.fixture(scope="session", autouse=True)
def migrated():
    for ini in ("alembic_main.ini", "alembic_care.ini"):
        subprocess.run([sys.executable, "-m", "alembic", "-c", ini, "upgrade", "head"], cwd=ROOT, check=True,
                       env=os.environ.copy())
    yield


@pytest.fixture
def ids(migrated):
    from app import clock
    from app.seed import reset_db, seed
    clock.set_now(datetime(2026, 12, 16, 9, 0, tzinfo=clock.ALMATY))  # среда, идут уроки 1-й смены
    from sqlalchemy import text
    from app.db import engine
    for kind in ("main", "care"):  # сеансы, оставшиеся от упавшего теста, не должны блокировать очистку
        with engine(kind).begin() as c:
            c.execute(text("select pg_terminate_backend(pid) from pg_stat_activity where datname = current_database() "
                           "and pid <> pg_backend_pid() and state like 'idle in transaction%'"))
    reset_db()
    data = seed()
    yield data
    clock.set_now(None)


class Api:
    def __init__(self, client, ids):
        self.c, self.ids, self._tokens = client, ids, {}

    def token(self, who):
        pid = self.ids[who] if isinstance(who, str) else who
        if pid not in self._tokens:
            r = self.c.post("/api/v1/auth/dev-login", json={"personId": str(pid)})
            assert r.status_code == 200, r.text
            self._tokens[pid] = r.json()["token"]
        return self._tokens[pid]

    def __call__(self, method, path, who=None, expect=None, **kw):
        headers = kw.pop("headers", {})
        if who is not None:
            headers["Authorization"] = f"Bearer {self.token(who)}"
        r = self.c.request(method, "/api/v1" + path, headers=headers, **kw)
        if expect is not None:
            assert r.status_code == expect, f"{method} {path}: {r.status_code} {r.text}"
        return r

    def gate(self, device, event_id, subject_ref, direction, occurred_at, event_type="passed"):
        return self.c.post("/api/v1/gate/events", headers={"X-Gateway-Key": "test-gateway-key"},
                           json={"eventId": event_id, "deviceId": device, "subjectRef": subject_ref,
                                 "direction": direction, "eventType": event_type,
                                 "occurredAt": occurred_at.isoformat()})


@pytest.fixture
def api(ids):
    from app.main import app
    with TestClient(app) as c:
        yield Api(c, ids)
