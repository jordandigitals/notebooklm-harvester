"""Local web server: token, host check, endpoints, a harvest through the API (fake download)."""

import shutil
import time

import pytest
from conftest import needs_ffmpeg

from nlh import adapter, harvest, server
from nlh.adapter import AudioOverview, Notebook

TOKEN = "test-token"
H = {"X-NLH-Token": TOKEN}


@pytest.fixture
def client(ledger):
    app = server.create_app(TOKEN, ledger)
    app.testing = True
    return app, app.test_client()


def _wait(c, job_id, timeout=60):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/jobs/{job_id}", headers=H).get_json()
        if j["state"] not in ("queued", "running"):
            return j
        time.sleep(0.1)
    raise AssertionError("job did not finish")


def test_token_required(client):
    _, c = client
    assert c.get("/").status_code == 403
    assert c.get("/api/state").status_code == 403
    assert c.get("/api/state", headers={"X-NLH-Token": "wrong"}).status_code == 403
    assert c.get("/api/state", headers=H).status_code == 200


def test_key_moves_from_url_to_httponly_cookie(client):
    _, c = client
    r = c.get(f"/?t={TOKEN}&view=history")
    assert r.status_code == 302 and r.headers["Location"] == "/?view=history"
    cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=Strict" in cookie and TOKEN in cookie
    page = c.get("/?view=history")  # the test client keeps the cookie
    assert page.status_code == 200 and TOKEN.encode() not in page.data
    assert c.get("/api/state").status_code == 200  # cookie works for API reads


def test_cookie_only_write_needs_page_header(client, ledger):
    _, c = client
    c.get(f"/?t={TOKEN}")
    assert c.post("/api/settings", json={"theme": "dark"}).status_code == 403
    assert c.post("/api/settings", json={"theme": "dark"}, headers={"X-NLH-Req": "1"}).status_code == 200


def test_foreign_host_refused(client):
    _, c = client
    assert c.get("/api/state", headers={**H, "Host": "evil.example:80"}).status_code == 403


def test_page_has_app_name_and_csp(client):
    _, c = client
    c.get(f"/?t={TOKEN}")
    r = c.get("/")
    assert b"NotebookLM Harvester" in r.data and b"{{APP_NAME}}" not in r.data
    assert "default-src 'self'" in r.headers["Content-Security-Policy"]


def test_state_lists_accounts(client, ledger):
    ledger.add_account("p1", "One", "one@example.com")
    _, c = client
    data = c.get("/api/state", headers=H).get_json()
    assert [a["label"] for a in data["accounts"]] == ["One"]


def test_label_and_output(client, ledger, tmp_path):
    a = ledger.add_account("p1", "One")
    _, c = client
    assert c.post(f"/api/accounts/{a.id}/label", json={"label": "Two"}, headers=H).status_code == 200
    assert (
        c.post(f"/api/accounts/{a.id}/output", json={"path": str(tmp_path / "x")}, headers=H).status_code
        == 400
    )
    assert c.post(f"/api/accounts/{a.id}/output", json={"path": str(tmp_path)}, headers=H).status_code == 200
    b = ledger.account(a.id)
    assert b.label == "Two" and b.output_dir == str(tmp_path.resolve())


def test_harvest_needs_folder_and_listing(client, ledger, tmp_path):
    a = ledger.add_account("p1", "One")
    _, c = client
    r = c.post(f"/api/accounts/{a.id}/harvest", json={"all_new": True}, headers=H)
    assert r.status_code == 400 and "folder" in r.get_json()["error"]
    ledger.update_account(a.id, output_dir=str(tmp_path))
    r = c.post(f"/api/accounts/{a.id}/harvest", json={"all_new": True}, headers=H)
    assert r.status_code == 400 and "Refresh" in r.get_json()["error"]


def test_browse_and_open_restricted(client, ledger, tmp_path):
    (tmp_path / "sub").mkdir()
    _, c = client
    data = c.get(f"/api/browse?path={tmp_path}", headers=H).get_json()
    assert str(tmp_path / "sub") in data["dirs"]
    r = c.post("/api/open", json={"path": str(tmp_path)}, headers=H)
    assert r.status_code == 400  # not an account folder, so it is refused


@needs_ffmpeg
def test_refresh_then_harvest_all_new_via_api(client, ledger, tmp_path, sample_m4a, monkeypatch):
    a = ledger.add_account("p1", "One")
    out = tmp_path / "out"
    out.mkdir()
    ledger.update_account(a.id, output_dir=str(out))
    nb = Notebook("nb-1", "Notebook", None)
    ovs = [
        AudioOverview("a1", "First Overview", "nb-1", "Notebook", None, "completed"),
        AudioOverview("a2", "Still Working", "nb-1", "Notebook", None, "in_progress"),
    ]
    monkeypatch.setattr(server.accounts, "check", lambda led, acct, **k: adapter.SessionStatus("ok", "ok"))
    monkeypatch.setattr(adapter, "list_library", lambda profile, progress=None: [(nb, ovs)])

    def fake_download(profile, ov, dest):
        shutil.copyfile(sample_m4a, dest)
        return dest

    monkeypatch.setattr(adapter, "download_overview", fake_download)
    _, c = client
    j = _wait(c, c.post(f"/api/accounts/{a.id}/refresh", headers=H).get_json()["id"])
    assert j["state"] == "done"
    lib = c.get(f"/api/accounts/{a.id}/library", headers=H).get_json()
    assert [o["status"] for o in lib["notebooks"][0]["overviews"]] == ["new", "in_progress"]

    j = _wait(c, c.post(f"/api/accounts/{a.id}/harvest", json={"all_new": True}, headers=H).get_json()["id"])
    assert j["state"] == "done" and j["message"].startswith("Saved 1")
    assert (out / "Notebook" / "First Overview.mp3").exists()
    assert ledger.harvest("a1").saved_path == str(out / "Notebook" / "First Overview.mp3")
    lib = c.get(f"/api/accounts/{a.id}/library", headers=H).get_json()
    assert lib["notebooks"][0]["overviews"][0]["status"] == harvest.SAVED
    # Second "all new" finds nothing to do.
    r = c.post(f"/api/accounts/{a.id}/harvest", json={"all_new": True}, headers=H)
    assert r.status_code == 400
    hist = c.get("/api/history", headers=H).get_json()
    assert len(hist) == 1 and hist[0]["present"]
    assert c.post("/api/open", json={"path": "/definitely/not/allowed"}, headers=H).status_code == 400


def test_make_folder(client, tmp_path):
    _, c = client
    r = c.post("/api/mkdir", json={"parent": str(tmp_path), "name": "Audio Overviews"}, headers=H)
    assert r.status_code == 200 and (tmp_path / "Audio Overviews").is_dir()
    assert (
        c.post("/api/mkdir", json={"parent": str(tmp_path), "name": "Audio Overviews"}, headers=H).status_code
        == 400
    )
    assert c.post("/api/mkdir", json={"parent": str(tmp_path), "name": "a/b"}, headers=H).status_code == 400
    assert c.post("/api/mkdir", json={"parent": str(tmp_path), "name": ".."}, headers=H).status_code == 400
    assert (
        c.post("/api/mkdir", json={"parent": str(tmp_path / "nope"), "name": "x"}, headers=H).status_code
        == 400
    )
    assert not (tmp_path / "a").exists()


def test_stale_key_gets_explanation_page(client):
    _, c = client
    r = c.get("/?t=old-key")
    assert r.status_code == 403 and b"old one" in r.data
    assert c.get("/favicon.ico").status_code == 204
    assert c.get("/api/state").get_json()["error"].startswith("This page's key")


def test_server_settings_persist(home, monkeypatch):
    monkeypatch.delenv("NLH_PORT", raising=False)
    p1, t1 = server._server_settings()
    p2, t2 = server._server_settings()
    assert (p1, t1) == (p2, t2)
    assert oct((home / "server.json").stat().st_mode & 0o777) in ("0o600",) or server.sys.platform == "win32"


def test_listing_cached_across_restart(ledger, monkeypatch):
    a = ledger.add_account("p1", "One")
    nb = Notebook("nb-1", "Notebook", None)
    ovs = [AudioOverview("a1", "First", "nb-1", "Notebook", None, "completed")]
    monkeypatch.setattr(adapter, "list_library", lambda profile, progress=None: [(nb, ovs)])
    app = server.create_app(TOKEN, ledger)
    c = app.test_client()
    _wait(c, c.post(f"/api/accounts/{a.id}/refresh", headers=H).get_json()["id"])
    fresh = c.get(f"/api/accounts/{a.id}/library", headers=H).get_json()
    assert fresh["loaded"] and fresh["cached_at"] is None
    # A new app (restart) shows the saved listing at once, marked as cached.
    c2 = server.create_app(TOKEN, ledger).test_client()
    again = c2.get(f"/api/accounts/{a.id}/library", headers=H).get_json()
    assert again["loaded"] and again["cached_at"]
    assert again["notebooks"][0]["overviews"][0]["title"] == "First"


def test_quit_and_state_flags(client):
    app, c = client
    stopped = []
    app.config["stop"] = lambda: stopped.append(1)
    state = c.get("/api/state", headers=H).get_json()
    assert "interactive" in state and "portable" in state
    assert c.post("/api/quit", headers=H).status_code == 200
    time.sleep(0.6)
    assert stopped == [1]


def test_quit_in_the_browser_stops_the_server_and_says_so(client):
    """Browser mode is unchanged: the server stops and the page shows its stopped message."""
    app, c = client
    stopped = []
    app.config["stop"] = lambda: stopped.append(1)
    app.config["close_window"] = None
    r = c.post("/api/quit", headers=H)
    assert r.status_code == 200 and r.get_json() == {"ok": True, "window": False}
    time.sleep(0.6)
    assert stopped == [1]


def test_quit_in_the_app_window_closes_the_window(client):
    """Window mode: Quit closes the window (which ends the server and the process); no extra stop."""
    app, c = client
    stopped, closed = [], []
    app.config["stop"] = lambda: stopped.append(1)
    app.config["close_window"] = lambda: closed.append(1) or True
    r = c.post("/api/quit", headers=H)
    assert r.status_code == 200 and r.get_json() == {"ok": True, "window": True}
    time.sleep(0.6)
    assert closed == [1] and stopped == []


def test_quit_in_the_app_window_stops_the_server_if_the_window_cannot_close(client):
    app, c = client
    stopped = []
    app.config["stop"] = lambda: stopped.append(1)
    app.config["close_window"] = lambda: False
    assert c.post("/api/quit", headers=H).get_json()["window"] is True  # page: "close this window"
    time.sleep(0.6)
    assert stopped == [1]


def test_quit_is_refused_while_a_job_runs_in_both_modes(client, monkeypatch):
    app, c = client
    stopped, closed = [], []
    app.config["stop"] = lambda: stopped.append(1)
    monkeypatch.setattr(app.config["worker"], "busy", lambda: True)
    for close in (None, lambda: closed.append(1) or True):
        app.config["close_window"] = close
        r = c.post("/api/quit", headers=H)
        assert r.status_code == 400
        assert r.get_json()["error"] == "A job is still running. Wait for it to finish, then quit."
    time.sleep(0.6)
    assert stopped == [] and closed == []


def test_no_running_instance_without_settings(home):
    assert server._running_url() is None


def test_state_and_account_flags_for_windows(client, ledger, monkeypatch, tmp_path):
    """The page learns it runs on Windows, and gets the long-folder warning flag (D-022, D-023)."""
    from nlh import paths

    _, c = client
    acct = ledger.add_account("p1", "L")
    deep = tmp_path / ("d" * 160)
    deep.mkdir()
    ledger.update_account(acct.id, output_dir=str(deep))
    monkeypatch.setattr(paths, "is_windows", lambda: True)
    data = c.get("/api/state", headers=H).get_json()
    assert data["windows"] is True and data["accounts"][0]["long_folder"] is True
    monkeypatch.setattr(paths, "is_windows", lambda: False)
    data = c.get("/api/state", headers=H).get_json()
    assert data["windows"] is False and data["accounts"][0]["long_folder"] is False


def test_request_log_is_quiet():
    """The web server library must not print request lines (they carry the page key)."""
    import logging

    from nlh import server as srv

    logging.getLogger("werkzeug").setLevel(logging.NOTSET)
    srv.quiet_request_log()
    assert not logging.getLogger("werkzeug").isEnabledFor(logging.INFO)
    assert logging.getLogger("werkzeug").isEnabledFor(logging.WARNING)


# ------------------------------------------------- D-030: Chrome profile list

PROFILES = [
    adapter.ChromeProfile("Profile 2", "Work", "j@example.com"),
    adapter.ChromeProfile("Profile 5", "Home", "h@example.com"),
]


@pytest.fixture
def chrome_route(monkeypatch):
    """The Chrome-profile route as on a Mac, whatever system runs the tests (D-047)."""
    monkeypatch.setattr(adapter, "chrome_route_available", lambda: True)


def test_chrome_list_marks_added(client, chrome_route, ledger, monkeypatch, tmp_path):
    monkeypatch.setattr(adapter, "list_chrome_profiles", lambda *a: PROFILES)
    monkeypatch.setattr(adapter, "chrome_local_state", lambda: tmp_path / "Local State")
    ledger.add_account("p1", "Work", "J@example.com", "Profile 2")
    _, c = client
    data = c.get("/api/chrome", headers=H).get_json()
    assert data["chrome"] is True
    assert [(p["folder"], p["email"], p["name"], p["added"]) for p in data["profiles"]] == [
        ("Profile 2", "j@example.com", "Work", True),
        ("Profile 5", "h@example.com", "Home", False),
    ]


def test_chrome_list_empty_and_no_chrome(client, chrome_route, monkeypatch):
    monkeypatch.setattr(adapter, "list_chrome_profiles", lambda *a: [])
    monkeypatch.setattr(adapter, "chrome_local_state", lambda: None)
    _, c = client
    assert c.get("/api/chrome", headers=H).get_json() == {"chrome": False, "profiles": []}


def test_pick_runs_the_copy(client, chrome_route, ledger, monkeypatch):
    calls = []
    monkeypatch.setattr(adapter, "list_chrome_profiles", lambda *a: PROFILES)
    monkeypatch.setattr(adapter, "chrome_running", lambda: False)

    def login_from_chrome(name, folder, email, verify=True):
        calls.append((folder, email))
        return adapter.SessionStatus("ok", "Signed in.", email)

    monkeypatch.setattr(adapter, "login_from_chrome", login_from_chrome)
    _, c = client
    r = c.post("/api/accounts/chrome", headers=H, json={"folder": "Profile 5"})
    assert _wait(c, r.get_json()["id"])["state"] == "done"
    assert calls == [("Profile 5", "h@example.com")]
    assert ledger.accounts()[0].chrome_profile == "Profile 5"


def test_chrome_add_tries_are_rate_limited(client, chrome_route, monkeypatch):
    monkeypatch.setattr(adapter, "list_chrome_profiles", lambda *a: [])
    app, c = client
    app.config["CHROME_TRIES"].limit = 2
    codes = [
        c.post("/api/accounts/chrome", headers=H, json={"folder": "Profile 9"}).status_code for _ in range(4)
    ]
    assert codes == [200, 200, 429, 429]


def test_try_limit_window_expires(monkeypatch):
    lim = server.TryLimit(limit=2, window_s=10)
    now = [100.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: now[0])
    assert lim.allow() and lim.allow() and not lim.allow()
    now[0] += 11
    assert lim.allow()


# ------------------------------------------------- D-029: Continue with Google needs Chrome or Edge


def test_continue_with_google_without_a_browser_says_so_at_once(client, ledger, monkeypatch):
    monkeypatch.setattr(adapter, "signin_browser", lambda: None)
    monkeypatch.setattr(adapter, "login_interactive", lambda *a, **k: pytest.fail("window started"))
    app, c = client
    r = c.post("/api/accounts/signin", headers=H, json={"label": "x"})
    assert r.status_code == 400 and r.get_json()["error"] == adapter.NO_BROWSER_MESSAGE
    acct = ledger.add_account("p1", "One", "one@example.com")  # signed in directly: own window
    r = c.post(f"/api/accounts/{acct.id}/signin", headers=H)
    assert r.status_code == 400 and "Chrome or Microsoft Edge" in r.get_json()["error"]
    assert not ledger.accounts()[0].last_status or ledger.accounts()[0].last_status != "ok"


def test_continue_with_google_starts_a_job_with_a_browser(client, ledger, monkeypatch):
    monkeypatch.setattr(adapter, "signin_browser", lambda: "msedge")
    monkeypatch.setattr(
        adapter,
        "login_interactive",
        lambda name, *a, **k: adapter.SessionStatus("ok", "Signed in.", "n@example.com"),
    )
    _, c = client
    r = c.post("/api/accounts/signin", headers=H, json={})
    assert r.status_code == 200
    job = _wait(c, r.get_json()["id"])
    assert job["state"] == "done" and any("Google window" in ln for ln in job["lines"])


def test_sign_in_again_on_chrome_account_without_a_browser_says_so(client, ledger, monkeypatch):
    """Chat ruling 2026-11-16: a Chrome account moves to the own window; with no Chrome or Edge, say so."""
    monkeypatch.setattr(adapter, "interactive_available", lambda: True)
    monkeypatch.setattr(adapter, "signin_browser", lambda: None)
    monkeypatch.setattr(adapter, "login_from_chrome", lambda *a, **k: pytest.fail("Chrome re-read"))
    acct = ledger.add_account("p1", "One", "one@example.com", "Profile 2")
    _, c = client
    r = c.post(f"/api/accounts/{acct.id}/signin", headers=H)
    assert r.status_code == 400 and r.get_json()["error"] == adapter.NO_BROWSER_MESSAGE


def test_page_did_not_load_reaches_the_job_text(client, ledger, monkeypatch):
    """D-034: when Google's page fails twice, the person reads a plain line in the job, then it is cleared."""
    monkeypatch.setattr(adapter, "signin_browser", lambda: "chrome")

    def window(name, *a, **k):
        adapter._note(adapter.PAGE_DID_NOT_LOAD)
        return adapter.SessionStatus("needs_sign_in", "Google sign-in was not finished.")

    monkeypatch.setattr(adapter, "login_interactive", window)
    _, c = client
    r = c.post("/api/accounts/signin", headers=H, json={})
    job = _wait(c, r.get_json()["id"])
    assert job["state"] == "failed"
    assert adapter.PAGE_DID_NOT_LOAD in job["lines"]
    assert adapter._signin_note is None  # the hook never outlives the job
