"""Session keepalive (D-043): who is poked, when, one at a time, the skip guards, backoff and the stop after
three failures, Quit never refused by a poke, the log lines, UTC log times. The poke is a fake: nothing
is sent.
"""

import json
import logging
import threading
import time

import pytest

from nlh import keepalive as ka
from nlh import server
from nlh.adapter import AdapterError

TOKEN = "k"


class Clock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t


def make(ledger, poke, enabled=True):
    clock = Clock()
    w = server.Worker()
    k = ka.Keepalive(ledger, w, poke, lambda: enabled, clock=clock)
    return k, w, clock


def accounts(ledger):
    own = ledger.add_account("p-own", "Own")
    ledger.update_account(own.id, last_status="ok")
    chrome = ledger.add_account("p-chrome", "Chrome", None, "Profile 2")
    ledger.update_account(chrome.id, last_status="ok")
    out = ledger.add_account("p-out", "Signed out")
    ledger.update_account(out.id, last_status="needs_sign_in")
    return own, chrome, out


# ---------------------------------------------------------------- who (condition A)


def test_only_own_window_signed_in_accounts_are_poked(ledger):
    own, chrome, out = accounts(ledger)
    poked = []
    k, _w, clock = make(ledger, lambda a: poked.append(a.id))
    for _ in range(4):
        k.tick()
        clock.t += 31
    assert poked == [own.id]  # never the Chrome-profile account, never a signed-out one
    states = {s["id"]: s["state"] for s in k.status()}
    assert states[chrome.id] == "not included (signed in from Chrome)"
    assert states[out.id] == "waiting for Sign in again"


def test_switch_off_pokes_nothing(ledger):
    accounts(ledger)
    poked = []
    k, _w, _c = make(ledger, lambda a: poked.append(a.id), enabled=False)
    assert k.tick() is None and poked == []


# ---------------------------------------------------------------- when (condition B)


def test_staggered_one_per_tick_then_every_20_minutes(ledger):
    a = ledger.add_account("p1", "A")
    b = ledger.add_account("p2", "B")
    for x in (a, b):
        ledger.update_account(x.id, last_status="ok")
    poked = []
    k, _w, clock = make(ledger, lambda acct: poked.append((round(clock.t), acct.id)))
    k.tick()
    k.tick()  # one poke per tick: the second account goes on the next tick
    assert [p[1] for p in poked] == [a.id, b.id]
    poked.clear()
    clock.t += 19 * 60
    assert k.tick() is None  # not due yet
    clock.t += 61
    k.tick()
    k.tick()
    assert sorted(p[1] for p in poked) == [a.id, b.id]


def test_one_poke_at_a_time():
    """run_hidden holds the session lane: a second hidden run is refused while the first runs."""
    w = server.Worker()
    inside, release = threading.Event(), threading.Event()
    results = []
    t = threading.Thread(
        target=lambda: results.append(w.run_hidden("keepalive", [1], lambda: (inside.set(), release.wait(5))))
    )
    t.start()
    assert inside.wait(2)
    assert w.run_hidden("keepalive", [2], lambda: "second") is None
    release.set()
    t.join(5)
    assert w.run_hidden("keepalive", [2], lambda: "second") == "second"


# ---------------------------------------------------------------- skip guards (condition B)


def held(started, release):
    def fn(job):
        started.set()
        release.wait(10)

    return fn


def test_skipped_while_a_job_for_that_account_runs(ledger):
    own, _c, _o = accounts(ledger)
    poked = []
    k, w, _clock = make(ledger, lambda a: poked.append(a.id))
    started, release = threading.Event(), threading.Event()
    w.submit("harvest", "Harvest", held(started, release), own.id)
    assert started.wait(2)
    assert k.tick() == "skipped" and poked == []
    release.set()


def test_skipped_while_a_sign_in_runs(ledger):
    own, _c, _o = accounts(ledger)
    poked = []
    k, w, _clock = make(ledger, lambda a: poked.append(a.id))
    started, release = threading.Event(), threading.Event()
    w.submit("signin", "Sign in other", held(started, release), 99)
    assert started.wait(2)
    assert k.tick() == "skipped" and poked == []
    release.set()


def test_a_sign_in_pressed_during_a_poke_waits_a_moment_then_runs():
    w = server.Worker()
    inside, release = threading.Event(), threading.Event()
    t = threading.Thread(
        target=lambda: w.run_hidden("keepalive", [1], lambda: (inside.set(), release.wait(5)))
    )
    t.start()
    assert inside.wait(2)
    ran = threading.Event()
    job = w.submit("signin", "Sign in", lambda j: ran.set(), 2)
    time.sleep(0.6)
    assert job.state == "queued" and "sign-in refresh" in job.message
    release.set()
    assert ran.wait(3)
    t.join(5)


# ---------------------------------------------------------------- failures (condition C)


def test_backoff_20_then_40_then_stop_after_three(ledger, caplog):
    own, _c, _o = accounts(ledger)
    calls = []

    def fail(a):
        calls.append(a.id)
        raise AdapterError("Could not reach Google.", "network")

    k, _w, clock = make(ledger, fail)
    assert k.tick() == "failed"
    clock.t += 19 * 60
    assert k.tick() is None  # waits 20 minutes
    clock.t += 61
    assert k.tick() == "failed"
    clock.t += 39 * 60
    assert k.tick() is None  # then 40 minutes
    clock.t += 61
    assert k.tick() == "stopped"
    assert len(calls) == 3
    assert ledger.account(own.id).last_status == "needs_sign_in"  # shows Sign in again
    clock.t += 10 * 3600
    assert k.tick() is None and len(calls) == 3  # never pokes again on its own
    # After a new sign-in poking starts over.
    ledger.update_account(own.id, last_status="ok", last_checked="2026-12-01T00:00:00+00:00")
    k.poke = lambda a: calls.append(a.id)
    assert k.tick() == "not refreshed" and len(calls) == 4


def test_a_success_resets_the_failure_count(ledger):
    accounts(ledger)
    outcomes = iter([AdapterError("x", "network"), None, AdapterError("x", "network")])

    def poke(a):
        o = next(outcomes)
        if o:
            raise o

    k, _w, clock = make(ledger, poke)
    assert k.tick() == "failed"
    clock.t += 21 * 60
    assert k.tick() == "not refreshed"
    clock.t += 21 * 60
    assert k.tick() == "failed"
    assert next(iter(k.states.values())).failures == 1


def test_expired_session_stops_at_once(ledger):
    own, _c, _o = accounts(ledger)
    calls = []

    def expired(a):
        calls.append(1)
        ledger.update_account(a.id, last_status="needs_sign_in")  # as the read path does
        raise AdapterError("This account's Google sign-in has expired. Use Sign in again.", "needs_sign_in")

    k, _w, clock = make(ledger, expired)
    assert k.tick() == "expired"
    clock.t += 5 * 3600
    assert k.tick() is None and len(calls) == 1


def test_an_unexpected_error_counts_as_a_failure_and_never_crashes(ledger):
    accounts(ledger)
    k, _w, _clock = make(ledger, lambda a: 1 / 0)
    assert k.tick() == "failed"


# ---------------------------------------------------------------- Quit (condition D)


def test_quit_is_not_refused_by_a_poke(ledger):
    app = server.create_app(TOKEN, ledger)
    app.testing = True
    w = app.config["WORKER"]
    inside, release = threading.Event(), threading.Event()
    t = threading.Thread(
        target=lambda: w.run_hidden("keepalive", [1], lambda: (inside.set(), release.wait(5)))
    )
    t.start()
    assert inside.wait(2)
    assert not w.busy()  # the poke is not a job
    r = app.test_client().post("/api/quit", headers={"X-NLH-Token": TOKEN}, json={})
    assert r.status_code == 200
    release.set()
    t.join(5)


def test_create_app_never_starts_the_schedule(ledger):
    app = server.create_app(TOKEN, ledger)
    assert app.config["KEEPALIVE"]._thread is None  # only serve() starts it


# ---------------------------------------------------------------- logs (conditions G and H)


def test_poke_log_lines_have_ids_only(ledger, caplog):
    own, _c, _o = accounts(ledger)
    k, _w, _clock = make(ledger, lambda a: True)
    with caplog.at_level(logging.INFO, logger="nlh"):
        k.tick()
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs == [f"keepalive account {own.id}: refreshed"]


def test_expired_and_signed_in_lines(ledger, caplog, monkeypatch):
    from nlh import accounts as acc

    a = ledger.add_account("p9", "A")
    ledger.update_account(a.id, last_status="ok", last_checked="2026-11-30T10:04:00+00:00")
    a = ledger.account(a.id)

    def expired():
        raise AdapterError("expired", "needs_sign_in")

    with caplog.at_level(logging.INFO, logger="nlh"):
        try:
            acc.with_session(ledger, a, expired)
        except AdapterError:
            pass
    msgs = [r.getMessage() for r in caplog.records]
    assert f"account {a.id} session expired; last good read at 2026-11-30T10:04:00+00:00" in msgs
    # Seen again while already marked: no second line.
    caplog.clear()
    with caplog.at_level(logging.INFO, logger="nlh"):
        try:
            acc.with_session(ledger, ledger.account(a.id), expired)
        except AdapterError:
            pass
    assert not [r for r in caplog.records if "session expired" in r.getMessage()]
    monkeypatch.setattr(
        acc.adapter, "login_interactive", lambda *x, **k: acc.SessionStatus("ok", "Signed in.", None)
    )
    with caplog.at_level(logging.INFO, logger="nlh"):
        acc.sign_in_again(ledger, ledger.account(a.id))
    assert f"account {a.id} signed in" in [r.getMessage() for r in caplog.records]


def test_log_times_are_utc_with_z():
    from nlh.log import utc_formatter

    rec = logging.LogRecord("nlh", logging.INFO, "x.py", 1, "hello", (), None)
    rec.created = 0.0  # 1970-01-01 00:00:00 UTC
    rec.msecs = 0.0
    line = utc_formatter().format(rec)
    assert line.startswith("1970-01-01T00:00:00.000Z INFO hello"), line


def test_poke_only_opens_and_closes_the_library_client(monkeypatch, tmp_path):
    """Option B: the poke is the library's own open and close (rotation, token read, its atomic save);
    the app's code writes nothing to the session file itself."""
    from nlh import adapter

    seen = []

    class FakeCtx:
        async def __aenter__(self):
            seen.append("open")
            return object()

        async def __aexit__(self, *exc):
            seen.append("close")
            return False

    monkeypatch.setattr(adapter, "_client", lambda name: FakeCtx())
    session = tmp_path / "storage_state.json"
    session.write_text("{}", encoding="utf-8")
    monkeypatch.setattr(adapter.paths, "storage_path", lambda name: session)
    before = session.stat().st_mtime_ns
    adapter.keepalive_poke("p1")
    assert seen == ["open", "close"]
    assert session.stat().st_mtime_ns == before


def test_a_poke_runs_while_another_accounts_job_runs(ledger):
    """D-043a check a: only a job for the same account holds a poke back."""
    own, _c, _o = accounts(ledger)
    poked = []
    k, w, _clock = make(ledger, lambda a: poked.append(a.id))
    started, release = threading.Event(), threading.Event()
    w.submit("harvest", "Harvest of another account", held(started, release), own.id + 100)
    assert started.wait(2)
    assert k.tick() == "not refreshed" and poked == [own.id]
    release.set()


def test_an_expired_poke_is_logged_once_and_not_counted_as_a_failure(ledger, caplog):
    """D-043a check b: one expiry line (from the read path), Sign in again, poking stops, no backoff count."""
    from nlh import accounts as acc

    own, _c, _o = accounts(ledger)

    def expired_through_read_path(a):
        acc.with_session(ledger, a, lambda: (_ for _ in ()).throw(AdapterError("expired", "needs_sign_in")))

    k, _w, _clock = make(ledger, expired_through_read_path)
    with caplog.at_level(logging.INFO, logger="nlh"):
        assert k.tick() == "expired"
    lines = [r.getMessage() for r in caplog.records if "expired" in r.getMessage()]
    assert len(lines) == 1 and lines[0].startswith(f"account {own.id} session expired")
    assert ledger.account(own.id).last_status == "needs_sign_in"
    assert k.states[own.id].failures == 0 and k.states[own.id].stopped


# ---------------------------------------------------------------- honest results (D-045)


def test_opened_but_not_refreshed_is_said_and_is_not_a_failure(ledger, caplog):
    own, _c, _o = accounts(ledger)
    result = [False]
    k, _w, clock = make(ledger, lambda a: result[0])
    with caplog.at_level(logging.INFO, logger="nlh"):
        for n in range(1, 5):  # more than STOP_AFTER: it never stops or backs off
            assert k.tick() == "not refreshed"
            assert k.not_fresh() == [own.id]
            state = next(s["state"] for s in k.status() if s["id"] == own.id)
            assert f"opened, not refreshed ({n} in a row), next in about 20 min" in state
            clock.t += ka.INTERVAL_S + 1
        assert ledger.account(own.id).last_status == "ok" and k.states[own.id].failures == 0
        result[0] = True
        assert k.tick() == "refreshed"
    assert k.not_fresh() == []
    assert " refreshed, next in about 20 min" in next(s["state"] for s in k.status() if s["id"] == own.id)
    msgs = [r.getMessage() for r in caplog.records]
    assert msgs == [
        f"keepalive account {own.id}: opened, not refreshed ({n} in a row)" for n in range(1, 5)
    ] + [f"keepalive account {own.id}: refreshed"]


def test_no_verdict_is_carried_over_to_a_new_sign_in(ledger):
    own, _c, _o = accounts(ledger)
    k, _w, _clock = make(ledger, lambda a: False)
    k.tick()
    ledger.update_account(own.id, last_status="needs_sign_in")  # a read found it expired
    assert k.not_fresh() == []
    k.tick()
    ledger.update_account(own.id, last_status="ok")
    assert k.not_fresh() == []  # not known yet for the new session


def test_switched_off_reports_nothing(ledger):
    accounts(ledger)
    k, _w, _clock = make(ledger, lambda a: False)
    k.tick()
    k.enabled = lambda: False
    assert k.not_fresh() == []


def _fake_session(value, extra="x"):
    """A made-up session file: no real cookie is ever used in a test."""
    names = ("__Secure-1PSIDTS", "__Secure-3PSIDTS")
    cookies = [{"name": n, "domain": ".example.test", "path": "/", "value": value} for n in names]
    return json.dumps({"cookies": [*cookies, {"name": "OTHER", "domain": "d", "path": "/", "value": extra}]})


@pytest.mark.parametrize(
    "before,after,expected",
    [
        (_fake_session("fake-a"), _fake_session("fake-b"), True),
        (_fake_session("fake-a"), _fake_session("fake-a"), False),
        (_fake_session("fake-a"), _fake_session("fake-a", "changed"), False),  # another cookie does not count
        (_fake_session("fake-a"), '{"cookies": []}', False),
        ("{}", _fake_session("fake-a"), True),
        ("not json", "not json", False),
        ("[]", "[]", False),
    ],
    ids=["renewed", "same", "other-cookie", "gone", "appeared", "unreadable", "odd-shape"],
)
def test_a_poke_reports_whether_the_saved_cookies_changed(
    monkeypatch, tmp_path, caplog, before, after, expected
):
    from nlh import adapter

    session = tmp_path / "storage_state.json"
    session.write_text(before, encoding="utf-8")

    class FakeCtx:
        async def __aenter__(self):
            return object()

        async def __aexit__(self, *exc):
            session.write_text(after, encoding="utf-8")  # as the library's own save would
            return False

    monkeypatch.setattr(adapter, "_client", lambda name: FakeCtx())
    monkeypatch.setattr(adapter.paths, "storage_path", lambda name: session)
    with caplog.at_level(logging.DEBUG):
        assert adapter.keepalive_poke("p1") is expected
    assert "fake-" not in caplog.text  # values never reach a log
