def test_health_and_me(api):
    r = api.c.get("/healthz")
    assert r.json()["ok"]
    me = api("GET", "/me", "deputy", expect=200).json()
    assert "deputy" in me["roles"]
    assert api("GET", "/me").status_code == 401
