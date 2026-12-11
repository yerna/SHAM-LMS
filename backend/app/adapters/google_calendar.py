"""Адаптер Google Calendar (CAL-01..03).

* GoogleCalendarAdapter — реальный REST API (сервисный аккаунт с делегированием домена школы).
  Требует ключей школы: GOOGLE_SERVICE_ACCOUNT_JSON и ID календарей. Не проверен без школьного доступа.
* FakeCalendarAdapter — явно обозначенный ТЕСТОВЫЙ РЕЖИМ: события хранятся в таблице fake_calendar_event,
  поддерживает инкрементальную синхронизацию (syncToken), экземпляры серий и имитацию недоступности.
Оба возвращают события в формате Calendar API v3 с singleEvents=true.
"""
import json
import time
import uuid

import httpx
import jwt
from sqlalchemy import select, func
from sqlalchemy.orm import Session

from .. import clock
from ..config import get_settings
from ..models import FakeCalendarEvent, TestFlag


class CalendarUnavailable(Exception):
    pass


class FakeCalendarAdapter:
    mode = "fake"

    def __init__(self, db: Session):
        self.db = db

    def _down(self) -> bool:
        f = self.db.get(TestFlag, "google_calendar_down")
        return bool(f and f.value == "1")

    def _seq(self) -> int:
        return (self.db.scalar(select(func.max(FakeCalendarEvent.updated_seq))) or 0) + 1

    def list_changes(self, calendar_id: str, sync_token: str | None, time_min=None, time_max=None):
        if self._down():
            raise CalendarUnavailable("Google Calendar недоступен (тестовая имитация)")
        since = int(sync_token or 0)
        rows = self.db.scalars(select(FakeCalendarEvent).where(FakeCalendarEvent.calendar_id == calendar_id,
                                                               FakeCalendarEvent.updated_seq > since)
                               .order_by(FakeCalendarEvent.updated_seq)).all()
        events = [r.data for r in rows]
        if time_min or time_max:
            events = [e for e in events if _in_range(e, time_min, time_max)]
        nxt = max([since] + [r.updated_seq for r in rows])
        return events, str(nxt)

    def upsert(self, calendar_id: str, event_id: str | None, body: dict) -> dict:
        if self._down():
            raise CalendarUnavailable("Google Calendar недоступен (тестовая имитация)")
        row = None
        seq = self._seq()
        stamp = f"{clock.now().isoformat()}#{seq}"  # как поле updated у Google: меняется при каждой правке
        if event_id:
            row = self.db.scalar(select(FakeCalendarEvent).where(FakeCalendarEvent.calendar_id == calendar_id,
                                                                 FakeCalendarEvent.event_id == event_id))
        if row:
            data = {**row.data, **body, "id": event_id, "updated": stamp}
            row.data, row.updated_seq = data, seq
        else:
            event_id = event_id or f"evt{uuid.uuid4().hex[:12]}"
            data = {**body, "id": event_id, "status": body.get("status", "confirmed"),
                    "updated": stamp}
            row = FakeCalendarEvent(calendar_id=calendar_id, event_id=event_id, data=data, updated_seq=seq,
                                    recurring_event_id=body.get("recurringEventId"),
                                    original_start=(body.get("originalStartTime") or {}).get("dateTime"))
            self.db.add(row)
        self.db.flush()
        return data

    # --- операции «внешнего мира» для тестов и демонстрации ---
    def external_create_series(self, calendar_id: str, summary: str, starts: list[tuple], organizer: str):
        """Создать серию как Google с singleEvents=true: каждый экземпляр — отдельное событие."""
        series_id = f"ser{uuid.uuid4().hex[:10]}"
        out = []
        for s, e in starts:
            body = {"summary": summary, "start": {"dateTime": s.isoformat()}, "end": {"dateTime": e.isoformat()},
                    "recurringEventId": series_id, "originalStartTime": {"dateTime": s.isoformat()},
                    "organizer": {"email": organizer}}
            out.append(self.upsert(calendar_id, f"{series_id}_{s.strftime('%Y%m%dT%H%M%S')}", body))
        return series_id, out

    def set_down(self, down: bool):
        f = self.db.get(TestFlag, "google_calendar_down")
        if not f:
            f = TestFlag(key="google_calendar_down", value="0")
            self.db.add(f)
        f.value = "1" if down else "0"
        self.db.flush()


def _in_range(e, tmin, tmax):
    s = (e.get("start") or {}).get("dateTime") or (e.get("start") or {}).get("date")
    if not s:
        return True
    from datetime import datetime
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=clock.ALMATY)
    return (not tmin or dt >= tmin) and (not tmax or dt <= tmax)


class GoogleCalendarAdapter:
    """Реальный адаптер Calendar API v3. Инкрементальная синхронизация по syncToken; 410 → полная пересинхронизация."""
    mode = "google"
    API = "https://www.googleapis.com/calendar/v3"

    def __init__(self, db: Session):
        self.db = db
        self.s = get_settings()
        self._token = None
        self._exp = 0

    def _access_token(self) -> str:
        if self._token and time.time() < self._exp - 60:
            return self._token
        raw = self.s.google_service_account_json.strip()
        info = json.loads(raw if raw.startswith("{") else open(raw, encoding="utf-8").read())
        now = int(time.time())
        assertion = jwt.encode({"iss": info["client_email"], "scope": "https://www.googleapis.com/auth/calendar",
                                "aud": "https://oauth2.googleapis.com/token", "iat": now, "exp": now + 3600,
                                **({"sub": info["subject"]} if info.get("subject") else {})},
                               info["private_key"], algorithm="RS256")
        r = httpx.post("https://oauth2.googleapis.com/token", data={
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}, timeout=20)
        r.raise_for_status()
        self._token, self._exp = r.json()["access_token"], now + 3600
        return self._token

    def _req(self, method, path, **kw):
        try:
            r = httpx.request(method, self.API + path, headers={"Authorization": f"Bearer {self._access_token()}"},
                              timeout=30, **kw)
        except httpx.HTTPError as e:
            raise CalendarUnavailable(str(e)[:200])
        if r.status_code >= 500 or r.status_code == 429:
            raise CalendarUnavailable(f"HTTP {r.status_code}")
        return r

    def list_changes(self, calendar_id: str, sync_token: str | None, time_min=None, time_max=None):
        events, page, params = [], None, {"singleEvents": "true", "showDeleted": "true", "maxResults": 250}
        if sync_token:
            params["syncToken"] = sync_token
        else:
            if time_min:
                params["timeMin"] = time_min.isoformat()
            if time_max:
                params["timeMax"] = time_max.isoformat()
        while True:
            if page:
                params["pageToken"] = page
            r = self._req("GET", f"/calendars/{calendar_id}/events", params=params)
            if r.status_code == 410:  # токен устарел — полная синхронизация
                return self.list_changes(calendar_id, None, time_min, time_max)
            r.raise_for_status()
            data = r.json()
            events += data.get("items", [])
            page = data.get("nextPageToken")
            if not page:
                return events, data.get("nextSyncToken")

    def upsert(self, calendar_id: str, event_id: str | None, body: dict) -> dict:
        if event_id:
            r = self._req("PATCH", f"/calendars/{calendar_id}/events/{event_id}", json=body)
        else:
            r = self._req("POST", f"/calendars/{calendar_id}/events", json=body)
        r.raise_for_status()
        return r.json()


def get_adapter(db: Session):
    s = get_settings()
    if s.google_calendar_mode == "google" and s.google_service_account_json:
        return GoogleCalendarAdapter(db)
    return FakeCalendarAdapter(db)
