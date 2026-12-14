"""A11 Telegram, A12 серия в Calendar, A13 гости павильона, A14–A15 дашборд присутствия."""
from datetime import timedelta, datetime

from app import clock


def run_worker():
    from app.worker import run_once
    return run_once()


def tg(api, update):
    # Часы стенда заморожены: сдвиг на секунду сохраняет порядок исходящих сообщений
    clock.advance(seconds=1)
    return api.c.post("/api/v1/telegram/webhook", json=update,
                      headers={"X-Telegram-Bot-Api-Secret-Token": "dev-webhook-secret"})


def outbound(chat_id=None):
    from app.db import SessionMain
    from app.models import TelegramOutbound
    db = SessionMain()
    q = db.query(TelegramOutbound).order_by(TelegramOutbound.created_at, TelegramOutbound.id)
    rows = [(r.chat_id, r.text) for r in q.all() if chat_id is None or r.chat_id == chat_id]
    db.close()
    return rows


def bind(api, who, tg_id, upd_id):
    tg(api, {"update_id": upd_id, "message": {"message_id": 1, "chat": {"id": tg_id, "type": "private"},
                                              "from": {"id": tg_id}, "text": "/link"}})
    code = outbound(tg_id)[-1][1].split("Код привязки: ")[1][:6]
    api("POST", "/me/telegram", who, json={"code": code}, expect=200)


def test_a11_telegram_task_overdue_revoke(api):
    ids = api.ids
    assert tg(api, {"update_id": 1}).status_code == 200
    bad = api.c.post("/api/v1/telegram/webhook", json={"update_id": 2}, headers={"X-Telegram-Bot-Api-Secret-Token": "x"})
    assert bad.status_code == 401
    bind(api, "pavilion", 777, 10)
    bind(api, "coordinator", 778, 11)
    msg = {"message_id": 900, "chat": {"id": -100500, "type": "supergroup"}, "from": {"id": 778},
           "text": "@sham_admin_bot задача",
           "reply_to_message": {"message_id": 55, "text": "Подготовить павильон к субботе. Гости: Иванов, Петров"}}
    r1 = tg(api, {"update_id": 20, "message": msg}).json()
    r2 = tg(api, {"update_id": 21, "message": {**msg, "message_id": 901}}).json()  # то же сообщение второй раз
    r3 = tg(api, {"update_id": 21, "message": {**msg, "message_id": 901}}).json()  # повтор update_id
    assert r1["inbox"] == r2["inbox"] and r3["duplicate"]
    inbox = api("GET", "/admin/inbox", "coordinator", expect=200).json()
    assert len(inbox) == 1
    item = api("POST", f"/admin/inbox/{inbox[0]['id']}/process", "coordinator", expect=200, json={
        "action": "task", "title": "Подготовить павильон", "assigneeId": str(ids["pavilion"]),
        "dueAt": (clock.now() + timedelta(hours=1)).isoformat()}).json()
    again = api("POST", f"/admin/inbox/{inbox[0]['id']}/process", "coordinator", expect=200,
                json={"action": "task", "title": "Дубль"}).json()
    assert again["taskId"] == item["taskId"]
    assert len(api("GET", "/admin/tasks", "coordinator").json()) == 1
    clock.advance(hours=2)
    tg(api, {"update_id": 30, "message": {"message_id": 2, "chat": {"id": 777, "type": "private"},
                                          "from": {"id": 777}, "text": "/overdue"}})
    last = outbound(777)[-1][1]
    assert "Просрочено" in last and "#1 Подготовить павильон" in last and "просрочено" in last
    tasks = api("GET", "/admin/tasks", "coordinator", params={"overdue": True}).json()
    assert len(tasks) == 1 and tasks[0]["overdue"]
    # В чат не попал поимённый список
    assert all("Иванов" not in t for _, t in outbound(-100500))
    # Отзыв роли → сводка недоступна
    from app.db import SessionMain
    from app.models import RoleAssignment
    db = SessionMain()
    ra = db.query(RoleAssignment).filter_by(person_id=ids["pavilion"]).one()
    db.close()
    api("POST", f"/roles/{ra.id}/revoke", "admin", json={"reason": "смена должности"}, expect=200)
    tg(api, {"update_id": 31, "message": {"message_id": 3, "chat": {"id": 777, "type": "private"},
                                          "from": {"id": 777}, "text": "/overdue"}})
    assert "Доступ к сводкам закрыт" in outbound(777)[-1][1]
    from app.db import SessionMain
    db = SessionMain()
    from app.services.telegram import send_digests
    n = send_digests(db, force=True)
    db.commit()
    db.close()
    assert all("Сводка" not in t for c, t in outbound(777)[-1:])


def test_a12_calendar_series_instance(api):
    ids = api.ids
    cal = str(ids["calendar_pavilion"])
    from app.db import SessionMain
    from app.adapters.google_calendar import FakeCalendarAdapter
    db = SessionMain()
    fake = FakeCalendarAdapter(db)
    d0 = clock.today_local() + timedelta(days=3)
    starts = [(clock.at_local(d0 + timedelta(days=7 * k), 18), clock.at_local(d0 + timedelta(days=7 * k), 20))
              for k in range(3)]
    series_id, evs = fake.external_create_series("pavilion@group.calendar.google.com", "Театральная студия", starts,
                                                 "pavilion@sham.edu.kz")
    db.commit()
    db.close()
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)  # повтор доставки
    bookings = sorted(api("GET", "/bookings", "pavilion").json(), key=lambda b: b["eventFrom"])
    assert len(bookings) == 3  # одна связанная запись на экземпляр
    second = bookings[1]
    api("PATCH", f"/bookings/{second['id']}", "pavilion", json={"hostStaffId": str(ids["pavilion"])}, expect=200)
    api("POST", f"/bookings/{second['id']}/approve", "pavilion", expect=200)
    r = api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200).json()
    assert r["stats"]["published"] == 1
    published = api("POST", "/test/calendar/pavilion@group.calendar.google.com/events",
                    json={"id": evs[1]["id"], "event": {}}, expect=200).json()
    assert published["summary"] == "Бронь павильона" and "/bookings/" in published["description"]
    # Перенос одного экземпляра во внешнем календаре
    s, e = starts[1]
    api("POST", "/test/calendar/pavilion@group.calendar.google.com/events", expect=200, json={
        "id": evs[1]["id"], "event": {"start": {"dateTime": (s + timedelta(hours=1)).isoformat()},
                                      "end": {"dateTime": (e + timedelta(hours=1)).isoformat()}}})
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)
    b = api("GET", f"/bookings/{second['id']}", "pavilion").json()
    assert b["status"] == "suspended"
    assert datetime.fromisoformat(b["setupFrom"]) == s + timedelta(hours=1)  # прежний интервал закрыт
    assert any("приостановлены" in n["title"] for n in api("GET", "/notifications", "guard").json())
    others = [x for x in api("GET", "/bookings", "pavilion").json() if x["id"] != second["id"]]
    assert all(x["status"] == "draft" for x in others)
    # Отмена экземпляра и повтор доставки
    api("POST", "/test/calendar/pavilion@group.calendar.google.com/events", expect=200,
        json={"id": evs[1]["id"], "event": {"status": "cancelled"}})
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)
    api("POST", f"/calendars/{cal}/sync", "pavilion", expect=200)
    assert api("GET", f"/bookings/{second['id']}", "pavilion").json()["status"] == "cancelled"
    assert len(api("GET", "/bookings", "pavilion").json()) == 3


def make_booking(api, start, end, **extra):
    ids = api.ids
    b = api("POST", "/bookings", "pavilion", expect=201, json={
        "venueId": str(ids["venue"]), "title": "Выставка партнёра", "kind": "external", "organization": "ТОО Пример",
        "basis": "Договор аренды № 12", "setupFrom": (start - timedelta(hours=1)).isoformat(),
        "eventFrom": start.isoformat(), "eventTo": end.isoformat(), "teardownTo": (end + timedelta(minutes=30)).isoformat(),
        "hostStaffId": str(ids["pavilion"]), "route": "Улица → вход павильона", **extra}).json()
    api("POST", f"/bookings/{b['id']}/submit", "pavilion", expect=200)
    return b


def test_vis01_overlap_and_child_zone(api):
    d = clock.today_local() + timedelta(days=1)
    b = make_booking(api, clock.at_local(d, 14), clock.at_local(d, 16))
    ids = api.ids
    b2 = api("POST", "/bookings", "pavilion", expect=201, json={
        "venueId": str(ids["venue"]), "title": "Вторая", "eventFrom": clock.at_local(d, 15).isoformat(),
        "eventTo": clock.at_local(d, 17).isoformat(), "hostStaffId": str(ids["pavilion"])}).json()
    err = api("POST", f"/bookings/{b2['id']}/submit", "pavilion", expect=409).json()
    assert err["error"]["code"] == "booking_overlap"
    b3 = make_booking(api, clock.at_local(d, 18), clock.at_local(d, 19), crossesChildZone=True, studentsPresent=True)
    assert api("POST", f"/bookings/{b3['id']}/approve", "pavilion", expect=409).json()["error"]["code"] == "route_child_zone"
    api("PATCH", f"/bookings/{b3['id']}", "pavilion", json={"escortArranged": True}, expect=200)
    api("POST", f"/bookings/{b3['id']}/approve", "pavilion", expect=200)


def test_a13_guests(api):
    ids = api.ids
    d = clock.today_local()
    clock.set_now(clock.at_local(d, 9, 0))
    b = make_booking(api, clock.at_local(d, 11), clock.at_local(d, 13))
    api("POST", f"/bookings/{b['id']}/approve", "pavilion", expect=200)
    guests = [{"fullName": f"Гость {i}", "organization": "ТОО Пример"} for i in range(1, 6)]
    gl = api("POST", f"/bookings/{b['id']}/guest-lists", "pavilion", json={"guests": guests}, expect=201).json()
    api("POST", f"/guest-lists/{gl['id']}/approve", "pavilion", expect=200)
    clock.set_now(clock.at_local(d, 10, 30))
    plan = api("GET", "/post/day-plan", "guard", expect=200).json()
    entries = plan[0]["guests"]
    visits = []
    for g in entries[:4]:
        v = api("POST", "/visits/check-in", "guard", expect=200, json={
            "bookingId": b["id"], "guestEntryId": g["id"], "checkpointId": str(ids["cp_main"]),
            "passNumber": f"G-{g['name'][-1]}", "listVersion": plan[0]["listVersion"]}).json()
        assert v["status"] == "inside"
        visits.append(v)
    w = api("POST", "/visits/check-in", "guard", expect=200, json={"bookingId": b["id"], "fullName": "Незаявленный Посетитель"}).json()
    assert w["status"] == "waiting"
    inc = [i for i in api("GET", "/incidents", "pavilion").json() if i["kind"] == "guest_waiting"]
    assert len(inc) == 1
    # Повторный вход того же гостя невозможен
    api("POST", "/visits/check-in", "guard", expect=409, json={"bookingId": b["id"], "guestEntryId": entries[0]["id"]})
    for v in visits[:3]:
        api("POST", "/visits/check-out", "guard", expect=200, json={"visitId": v["id"], "passReturned": True})
    clock.set_now(clock.at_local(d, 14, 0))
    run_worker()
    overdue = [i for i in api("GET", "/incidents", "duty").json() if i["kind"] == "unclosed_visit"]
    assert len(overdue) == 1
    summ = api("GET", "/presence/summary", "director").json()
    assert summ["guestsInside"] == 1 and summ["onTerritory"] == 0  # гости не в счётчике учеников
    # Учётная запись без роли охраны не регистрирует вход
    api("POST", "/visits/check-in", "teacher_rus", expect=403, json={"bookingId": b["id"], "fullName": "X"})


def _cancel_other_lessons(ids, keep_class):
    from app.db import SessionMain
    from app.models import Lesson
    db = SessionMain()
    for l in db.query(Lesson).filter(Lesson.date == clock.today_local()):
        if l.class_id != ids[f"class_{keep_class}"] and l.period < 5:
            l.status = "cancelled"
    db.commit()
    db.close()


def test_a14_presence_counts(api):
    ids = api.ids
    from tests.test_a04_a06 import make_trip, approve_trip, consent
    d = clock.today_local()
    _cancel_other_lessons(ids, "8А")
    s = ids["students"]["8А"]
    refs = {sid: f"K{i + 1:05d}" for i, sid in enumerate(s)}
    clock.set_now(clock.at_local(d, 8, 0))
    # 3 ученика на съёмке (выезд с согласиями)
    t = approve_trip(api, make_trip(api, s[22:25]))
    for i in range(22, 25):
        consent(api, t, i, "granted")
    clock.set_now(clock.at_local(d, 8, 10))
    for i, sid in enumerate(s[:25]):
        api.gate("T1", f"in-{i}", refs[sid], "in", clock.now())
    clock.set_now(clock.at_local(d, 11, 0))
    api("POST", f"/trips/{t['id']}/depart", "teacher_media", expect=200)
    for i in range(22, 25):
        api.gate("T2", f"out-{i}", refs[s[i]], "out", clock.now())
    # 2 — проверено отсутствие дежурным
    for i in (25, 26):
        api("POST", "/presence/checks", "duty", expect=200, json={"studentId": str(s[i]), "state": "absent",
                                                                 "basis": "Звонок родителю: болеет"})
    # Ещё один ученик другой смены (5А)
    api.gate("T1", "in-5a", "K00047", "in", clock.now())
    clock.set_now(clock.at_local(d, 11, 15))
    summ = api("GET", "/presence/summary", "director", expect=200).json()
    assert summ["expected"] == 30
    assert summ["onTerritory"] == 23
    assert summ["summary"] == {"inside": 22, "absent": 5, "reconcile": 3}
    assert summ["absentGroups"]["на выезде"] == 3 and summ["absentGroups"]["прочие"] == 2
    for group, n in (("inside", 22), ("absent", 5), ("reconcile", 3), ("territory", 23)):
        lst = api("GET", "/presence/students", "director", params={"group": group}).json()
        assert lst["count"] == n == len(lst["rows"]) and lst["snapshotId"] == summ["snapshotId"]
    # Классный руководитель видит только свой класс
    api("GET", "/presence/students", "homeroom8b", params={"classId": str(ids["class_8А"])}, expect=403)
    assert api("GET", "/presence/students", "homeroom8a", params={"group": "inside"}).json()["count"] == 22
    api("GET", "/presence/summary", "teacher_rus", expect=403)


def test_a15_duplicate_internal_move_offline_late_event(api):
    ids = api.ids
    d = clock.today_local()
    _cancel_other_lessons(ids, "8А")
    clock.set_now(clock.at_local(d, 8, 10))
    for i in range(1, 31):
        api.gate("T1", f"in-{i}", f"K{i:05d}", "in", clock.now())
    clock.set_now(clock.at_local(d, 10, 0))
    base = api("GET", "/presence/summary", "director").json()
    assert base["summary"]["inside"] == 30
    api.gate("T1", "in-1", "K00001", "in", clock.at_local(d, 8, 10))  # повтор события
    api.gate("P1", "pav-1", "K00002", "out", clock.now())  # переход в павильон внутри периметра
    api.gate("P1", "pav-2", "K00002", "in", clock.now())
    s = api("GET", "/presence/summary", "director").json()
    assert s["summary"] == base["summary"] and s["onTerritory"] == 30
    # Пост отключён
    api("POST", "/test/gate/devices/T2/online", json={"online": False}, expect=200)
    clock.set_now(clock.at_local(d, 10, 20))
    s = api("GET", "/presence/summary", "director").json()
    assert s["incomplete"]
    # Связь восстановлена, доставлен запоздалый выход (по времени факта 10:05)
    api("POST", "/test/gate/devices/T2/online", json={"online": True}, expect=200)
    api.gate("T2", "late-1", "K00003", "out", clock.at_local(d, 10, 5))
    s = api("GET", "/presence/summary", "director").json()
    assert not s["incomplete"] and s["onTerritory"] == 29
    lst = api("GET", "/presence/students", "director", params={"group": "absent"}).json()
    assert lst["count"] == 1 and lst["rows"][0]["lastEventAt"].startswith("2026-12-16T05:05")
    # срез на момент до запоздалого выхода
    past = api("GET", "/presence/summary", "director", params={"at": clock.at_local(d, 10, 0).isoformat()}).json()
    assert past["onTerritory"] == 30
