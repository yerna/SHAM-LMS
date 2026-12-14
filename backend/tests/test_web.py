"""Интерфейс ролей: оболочки страниц, вход, выход, CSRF, приглашение и восстановление."""
import re

from app.web.pages import PAGES


def login_cookie(api, who):
    pid = api.ids[who] if isinstance(who, str) else who
    r = api.c.post("/login/test", data={"personId": str(pid), "next": "/"}, follow_redirects=False)
    assert r.status_code == 303
    return r


def test_login_page_lists_synthetic_users_in_test_mode(api):
    r = api.c.get("/login")
    assert r.status_code == 200
    assert "Тестовый режим" in r.text and "/login/test" in r.text


def test_anonymous_redirected_to_login(api):
    r = api.c.get("/guard", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login")


def test_role_pages_render_and_are_limited(api):
    login_cookie(api, "guard")
    assert api.c.get("/guard").status_code == 200
    assert api.c.get("/incidents").status_code == 200
    r = api.c.get("/nurse", headers={"accept": "text/html"})
    assert r.status_code == 403  # медицинский раздел охране недоступен
    assert api.c.get("/admin/imports", headers={"accept": "text/html"}).status_code == 403


def test_every_page_renders_for_admin_shell(api):
    login_cookie(api, "admin")
    for path, (_tpl, roles) in PAGES.items():
        url = re.sub(r"\{[^}]+\}", "00000000-0000-0000-0000-000000000000", path)
        r = api.c.get(url, headers={"accept": "text/html"})
        assert r.status_code in (200, 403), (path, r.status_code)
        if r.status_code == 200:
            assert '<meta name="csrf"' in r.text


def test_parent_password_login_logout_and_csrf(api):
    r = api.c.post("/login", data={"login": "parent01", "password": "Parent-2026!", "next": "/permits"},
                   follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/permits"
    page = api.c.get("/")
    assert "Разрешение на выход" in page.text
    csrf = re.search(r'name="csrf" content="([^"]+)"', page.text).group(1)
    # Команда API из браузера без CSRF-токена отклоняется
    assert api.c.post("/api/v1/auth/reauth", json={"password": "Parent-2026!"}).status_code == 403
    assert api.c.post("/api/v1/auth/reauth", json={"password": "Parent-2026!"},
                      headers={"X-CSRF-Token": csrf}).status_code == 200
    r = api.c.post("/logout", data={"csrf": csrf}, follow_redirects=False)
    assert r.status_code == 303
    assert api.c.get("/api/v1/me").status_code == 401


def test_wrong_password_shows_error(api):
    r = api.c.post("/login", data={"login": "parent01", "password": "wrong"}, follow_redirects=False)
    assert r.status_code == 303 and "err=" in r.headers["location"]


def test_invitation_and_recovery_pages(api):
    gid = api.ids["guardian_pending"]
    card = api("GET", f"/people/{gid}", "admin", expect=200).json()
    api("POST", f"/guardian-links/{card['links'][0]['link']['id']}/verify", "admin", json={"status": "verified"}, expect=200)
    inv = api("POST", f"/people/{gid}/invite", "admin", expect=200).json()
    token = inv["testLink"].rsplit("/", 1)[1]
    assert api.c.get(f"/invite/{token}").status_code == 200
    r = api.c.post(f"/invite/{token}", data={"login": "guardian.b", "password": "Strong-Pass-2026", "channel": "email",
                                             "contact": "b@example.kz"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?msg=")
    r = api.c.post("/recovery", data={"login": "guardian.b"})
    assert r.status_code == 200
    tok = re.search(r'/recovery/([A-Za-z0-9_\-]+)"', r.text).group(1)
    r = api.c.post(f"/recovery/{tok}", data={"password": "Another-Pass-2026"}, follow_redirects=False)
    assert r.status_code == 303
    r = api.c.post("/login", data={"login": "guardian.b", "password": "Another-Pass-2026"}, follow_redirects=False)
    assert r.headers["location"] == "/"


def test_test_mode_tools_hidden_in_production(api, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "app_mode", "production")
    assert api.c.post("/login/test", data={"personId": str(api.ids["admin"])}).status_code == 404
    assert api.c.post("/api/v1/test/clock", json={}).status_code == 404
    assert api.c.post("/api/v1/test/gate/event", json={"deviceId": "T1"}).status_code == 404
