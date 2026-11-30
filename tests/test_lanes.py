"""Two job lanes (D-042): a sign-in never waits behind another account's harvest; never two sign-ins at
once; a job and a sign-in for the same account never overlap; a held-back sign-in gives up after a while.

Jobs here are plain functions that wait on events, so each test controls exactly what runs when.
"""

import threading
import time

from nlh import server

TOKEN = "k"


def wait_for(cond, timeout=5.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def held(started: threading.Event, release: threading.Event):
    """A job body that says it started, then waits to be released."""

    def fn(job):
        started.set()
        release.wait(10)

    return fn


def test_lane_of():
    assert server.lane_of("signin") == server.lane_of("add") == server.lane_of("check") == "session"
    for kind in ("harvest", "refresh", "scan", "studio-ask"):
        assert server.lane_of(kind) == "work"


def test_sign_in_for_another_account_runs_during_a_harvest():
    w = server.Worker()
    h_started, h_release = threading.Event(), threading.Event()
    s_started, s_release = threading.Event(), threading.Event()
    harvest = w.submit("harvest", "Harvest A", held(h_started, h_release), 1)
    assert h_started.wait(2)
    signin = w.submit("signin", "Sign in B", held(s_started, s_release), 2)
    assert s_started.wait(1.0)  # starts at once, not after the harvest
    assert harvest.state == "running" and signin.state == "running"
    s_release.set()
    h_release.set()
    assert wait_for(lambda: harvest.state == "done" and signin.state == "done")


def test_work_lane_still_runs_one_job_at_a_time():
    w = server.Worker()
    a_started, a_release = threading.Event(), threading.Event()
    b_started, b_release = threading.Event(), threading.Event()
    w.submit("harvest", "A", held(a_started, a_release), 1)
    w.submit("refresh", "B", held(b_started, b_release), 2)
    assert a_started.wait(2)
    assert not b_started.wait(0.5)  # a second work job waits, even for another account
    a_release.set()
    assert b_started.wait(2)
    b_release.set()


def test_never_two_sign_ins_at_once():
    w = server.Worker()
    a_started, a_release = threading.Event(), threading.Event()
    b_started, b_release = threading.Event(), threading.Event()
    w.submit("signin", "A", held(a_started, a_release), 1)
    w.submit("signin", "B", held(b_started, b_release), 2)
    assert a_started.wait(2)
    assert not b_started.wait(0.5)
    a_release.set()
    assert b_started.wait(2)
    b_release.set()


def test_sign_in_waits_for_its_own_accounts_harvest_and_says_so():
    w = server.Worker()
    h_started, h_release = threading.Event(), threading.Event()
    s_started, s_release = threading.Event(), threading.Event()
    w.submit("harvest", "Harvest A", held(h_started, h_release), None, accounts=[1, 3])  # across accounts
    assert h_started.wait(2)
    signin = w.submit("signin", "Sign in A", held(s_started, s_release), 3)
    assert wait_for(lambda: signin.message == "Waiting for the harvest of this account to finish")
    assert signin.state == "queued" and not s_started.is_set()
    h_release.set()
    assert s_started.wait(2)
    assert signin.state == "running" and signin.message == ""
    s_release.set()


def test_work_job_waits_for_its_own_accounts_sign_in_and_says_so():
    w = server.Worker()
    s_started, s_release = threading.Event(), threading.Event()
    r_started, r_release = threading.Event(), threading.Event()
    w.submit("signin", "Sign in A", held(s_started, s_release), 1)
    assert s_started.wait(2)
    refresh = w.submit("refresh", "Read A", held(r_started, r_release), 1)
    assert wait_for(lambda: refresh.message == "Waiting for the sign-in of this account to finish")
    assert not r_started.is_set()
    s_release.set()
    assert r_started.wait(2)
    r_release.set()


def test_held_back_sign_in_cancels_itself_instead_of_opening_late():
    w = server.Worker(signin_wait_s=0.3)  # 5 minutes in the app; a short clock here
    h_started, h_release = threading.Event(), threading.Event()
    called = threading.Event()
    w.submit("harvest", "Harvest A", held(h_started, h_release), 1)
    assert h_started.wait(2)
    signin = w.submit("signin", "Sign in A", lambda job: called.set(), 1)
    assert wait_for(lambda: signin.state == "cancelled", timeout=4)
    assert signin.message == server.SIGNIN_GAVE_UP
    assert "Press Sign in again when you are ready" in signin.message
    h_release.set()
    time.sleep(0.4)
    assert not called.is_set()  # no window was ever opened


def test_a_sign_in_that_starts_at_once_never_times_out():
    w = server.Worker(signin_wait_s=0.0)
    done = threading.Event()

    def slow(job):
        time.sleep(0.3)
        done.set()

    signin = w.submit("signin", "Sign in A", slow, 1)
    assert done.wait(2) and wait_for(lambda: signin.state == "done")


def test_cancel_while_waiting():
    w = server.Worker()
    h_started, h_release = threading.Event(), threading.Event()
    w.submit("harvest", "Harvest A", held(h_started, h_release), 1)
    assert h_started.wait(2)
    signin = w.submit("signin", "Sign in A", lambda job: None, 1)
    assert wait_for(lambda: signin.message.startswith("Waiting for"))
    signin.cancel.set()
    assert wait_for(lambda: signin.state == "cancelled")
    h_release.set()


def test_busy_covers_both_lanes_so_quit_is_refused(ledger):
    app = server.create_app(TOKEN, ledger)
    app.testing = True
    w = app.config["WORKER"]
    s_started, s_release = threading.Event(), threading.Event()
    w.submit("signin", "Sign in A", held(s_started, s_release), 1)
    assert s_started.wait(2)
    r = app.test_client().post("/api/quit", headers={"X-NLH-Token": TOKEN}, json={})
    assert r.status_code == 400 and "still running" in r.get_json()["error"]
    s_release.set()


def test_ledger_writes_from_both_lanes_lose_nothing(ledger):
    """A sign-in (session lane) writing while a harvest (work lane) writes: every row arrives."""
    w = server.Worker()
    a = ledger.add_account("p1", "A")
    b = ledger.add_account("p2", "B")
    n = 150

    def harvest(job):
        for i in range(n):
            ledger.record_attempt(a.id, f"art-a-{i}", "saved", "ok", 1.0, 2.0)

    def signin(job):
        for i in range(n):
            ledger.record_attempt(b.id, f"art-b-{i}", "failed", "x", None, None)
            ledger.update_account(b.id, last_status="ok" if i % 2 else "needs_sign_in")

    h = w.submit("harvest", "Harvest A", harvest, a.id)
    s = w.submit("signin", "Sign in B", signin, b.id)
    assert wait_for(lambda: h.state == "done" and s.state == "done", timeout=30), (
        h.state,
        s.state,
        h.message,
    )
    count = ledger.conn.execute("SELECT COUNT(*) FROM attempts").fetchone()[0]
    assert count == 2 * n
    assert ledger.conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
