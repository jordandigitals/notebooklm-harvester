"""Sign-in checks while the app is open (D-050): who and when, one at a time, never in a job's way, two reads
before a card flips, no answer is no verdict, a slow-down stops them, the switch, and what the page is told.
The reads are fakes: nothing is sent.
"""

import asyncio
import json
import threading
import time
from datetime import UTC, datetime

import httpx
import pytest

from nlh import accounts as acc
from nlh import adapter, server
from nlh import lookout as lo
from nlh import settings as app_settings
from nlh.adapter import AdapterError

TOKEN = "k"
SIGNED_OUT = "This account's Google sign-in has expired. Use Sign in again."


class Clock:
    def __init__(self):
        self.t = 1_800_000_000.0

    def __call__(self):
        return self.t


class Rig:
    """A Lookout over fakes: answers holds what the passive read says per account (default: it works)."""

    def __init__(self, ledger, enabled=True):
        self.led, self.clock, self.worker = ledger, Clock(), server.Worker()
        self.answers, self.opens, self.looked, self.opened = {}, {}, [], []
        self.enabled = enabled
        self.k = lo.Lookout(ledger, self.worker, self._look, self._open, lambda: self.enabled, self.clock)

    def _look(self, a):
        self.looked.append((a.id, self.clock.t))
        got = self.answers.get(a.id, True)
        if isinstance(got, Exception):
            raise got
        return got

    def _open(self, a):
        self.opened.append(a.id)
        got = self.opens.get(a.id, False)
        if isinstance(got, Exception):
            raise got
        at = lo._iso(self.clock.t)
        self.led.update_account(a.id, last_status="ok" if got else "needs_sign_in", last_checked=at)
        return got, False

    def run(self, seconds, step=1.0):
        end = self.clock.t + seconds
        while self.clock.t < end:
            self.k.tick()
            self.clock.t += step

    def ids(self):
        return [i for i, _t in self.looked]


def own(ledger, name, status="ok", chrome=None):
    a = ledger.add_account(f"p-{name}", name, None, chrome)
    ledger.update_account(a.id, last_status=status)
    return ledger.account(a.id)


@pytest.fixture
def rig(ledger):
    return Rig(ledger)


# ---------------------------------------------------------------- who and when


def test_only_signed_in_own_window_accounts_are_checked(ledger, rig, monkeypatch):
    a = own(ledger, "own")
    own(ledger, "out", "needs_sign_in")
    own(ledger, "unknown", "unknown")
    own(ledger, "chrome", chrome="Profile 2")  # Mac: renewed by its own next read, so never judged here
    monkeypatch.setattr(adapter, "chrome_route_available", lambda: True)
    rig.run(3600, 5)
    assert set(rig.ids()) == {a.id}


def test_once_at_the_start_five_seconds_apart_then_every_ten_minutes(ledger, rig):
    for n in "abc":
        own(ledger, n)
    rig.run(3600)
    start = rig.looked[0][1]
    first = [t for _i, t in rig.looked[:3]]
    assert len({i for i, _t in rig.looked[:3]}) == 3 and start == 1_800_000_000.0
    gaps = [b - a for a, b in zip(first, first[1:], strict=False)]
    assert all(g >= lo.GAP_S for g in gaps) and first[-1] - first[0] <= 15
    for acct in ledger.accounts():
        times = [t for i, t in rig.looked if i == acct.id]
        assert all(b - a >= 600 for a, b in zip(times, times[1:], strict=False))
        assert len(times) == 6  # about 6 an hour


def test_any_good_read_counts_as_a_check(ledger, rig):
    a = own(ledger, "a")
    rig.run(2)
    rig.clock.t += 540
    ledger.update_account(a.id, last_checked=lo._iso(rig.clock.t))  # a notebook refresh worked
    rig.run(590)
    assert len(rig.looked) == 1
    rig.run(20)
    assert len(rig.looked) == 2


def test_a_read_from_before_this_start_is_not_shown_as_a_check(ledger, rig):
    a = own(ledger, "a")
    ledger.update_account(a.id, last_checked=lo._iso(rig.clock.t - 60))
    rig.k._thread = threading.current_thread()
    assert rig.k.view(ledger.account(a.id)) == {"state": "not_yet", "at": None}
    rig.k.tick()
    assert rig.k.view(ledger.account(a.id)) == {"state": "checked", "at": lo._iso(rig.clock.t)}


def test_coming_to_the_front_starts_one_round_at_most_every_five_minutes(ledger, rig):
    own(ledger, "a")
    own(ledger, "b")
    rig.k._thread = threading.current_thread()  # running
    rig.run(20)
    assert len(rig.looked) == 2
    for _ in range(50):  # clicking in and out of the window
        rig.k.front()
        rig.run(4)
    assert len(rig.looked) == 2
    rig.run(100)
    for _ in range(50):
        rig.k.front()
        rig.run(1)
    assert len(rig.looked) == 4


# ---------------------------------------------------------------- never in the way


def test_an_account_with_a_job_or_any_sign_in_is_left_alone(ledger, rig):
    a, b = own(ledger, "a"), own(ledger, "b")
    gate, started = threading.Event(), threading.Event()

    def work(job):
        started.set()
        gate.wait(20)

    job = rig.worker.submit("harvest", "H", work, a.id)
    assert started.wait(5)
    rig.run(1300)
    assert set(rig.ids()) == {b.id}
    signin = rig.worker.submit("signin", "S", lambda j: None, a.id)  # waits for the harvest of a
    n = len(rig.looked)
    rig.run(1300)
    assert len(rig.looked) == n  # not even b while a sign-in waits
    gate.set()
    end = time.time() + 10
    while {job.state, signin.state} != {"done"} and time.time() < end:
        time.sleep(0.05)
    rig.run(20)
    assert set(rig.ids()[n:]) == {a.id, b.id}


def test_the_confirming_open_is_skipped_when_a_job_came_in_between(ledger, rig):
    a = own(ledger, "a")
    gate = threading.Event()

    def look(acct):
        rig.worker.submit("refresh", "R", lambda j: gate.wait(10), a.id)
        return False

    rig.k.look = look
    assert rig.k.tick() == "put off"
    gate.set()
    assert rig.opened == [] and ledger.account(a.id).last_status == "ok"


def test_a_check_is_not_a_job_so_quit_and_the_page_never_see_it(ledger, rig):
    own(ledger, "a")
    seen = []
    rig.k.look = lambda acct: seen.append((rig.worker.busy(), rig.worker.active())) or True
    rig.k.tick()
    assert seen == [(False, [])]


# ---------------------------------------------------------------- the verdict


def test_an_ended_sign_in_is_marked_after_two_reads_agree(ledger, rig):
    a, b = own(ledger, "a"), own(ledger, "b")
    rig.answers[a.id] = False
    rig.run(1300)
    assert ledger.account(a.id).last_status == "needs_sign_in" and rig.opened == [a.id]
    assert rig.ids().count(a.id) == 1  # marked: never checked again
    assert rig.ids().count(b.id) == 3 and ledger.account(b.id).last_status == "ok"
    assert rig.k.view(ledger.account(a.id))["state"] == "ended"
    ledger.update_account(a.id, last_status="ok", last_checked=lo._iso(rig.clock.t))  # signed in again
    assert rig.k.view(ledger.account(a.id))["state"] == "checked"


def test_a_false_alarm_flips_nothing_and_the_log_has_ids_only(ledger, rig, caplog):
    a = own(ledger, "Jane")
    ledger.update_account(a.id, email="jane@example.com")
    rig.answers[a.id], rig.opens[a.id] = False, True
    with caplog.at_level("INFO", logger=lo.log.name):
        lo.log.addHandler(caplog.handler)
        try:
            assert rig.k.tick() == "ok"
        finally:
            lo.log.removeHandler(caplog.handler)
    assert ledger.account(a.id).last_status == "ok" and rig.opened == [a.id]
    assert f"account {a.id}: passive read said ended, ordinary open worked" in caplog.text
    assert "Jane" not in caplog.text and "jane@" not in caplog.text


@pytest.mark.parametrize("where", ["look", "open"])
def test_no_connection_marks_nothing_and_is_tried_again_later(ledger, rig, where):
    a = own(ledger, "a")
    err = AdapterError("Could not reach NotebookLM.", "no_connection")
    rig.answers[a.id] = err if where == "look" else False
    rig.opens[a.id] = err
    assert rig.k.tick() == "no_connection"
    assert ledger.account(a.id).last_status == "ok"
    assert rig.k.view(ledger.account(a.id)) == {"state": "no_connection", "at": lo._iso(rig.clock.t)}
    rig.run(590)
    assert len(rig.looked) == 1
    rig.run(20)
    assert len(rig.looked) == 2


@pytest.mark.parametrize("where", ["look", "open"])
def test_a_slow_down_stops_every_check_until_the_app_is_opened_again(ledger, rig, where):
    a = own(ledger, "a")
    own(ledger, "b")
    err = AdapterError("limited", "limit")
    rig.answers[a.id] = err if where == "look" else False
    rig.opens[a.id] = err
    rig.k._thread = threading.current_thread()
    rig.run(7200, 5)
    rig.k.front()
    rig.run(60)
    assert len(rig.looked) == 1 and ledger.account(a.id).last_status == "ok"
    st = rig.k.status()
    assert st["note"] == lo.SLOW_NOTE and st["soon"] is False and "stopped" in rig.k.summary()
    assert Rig(ledger).k.status()["note"] == ""  # opened again


# ---------------------------------------------------------------- the switch


def test_off_means_no_thread_and_no_request(ledger):
    rig = Rig(ledger, enabled=False)
    own(ledger, "a")
    rig.k.tick_s = 0.01
    rig.k.start()
    rig.k.front()
    rig.run(1300, 5)
    assert rig.k._thread is None and rig.looked == [] and rig.k.summary() == "off"
    rig.enabled = True
    rig.k.switch(True)
    end = time.time() + 5
    while not rig.looked and time.time() < end:
        time.sleep(0.01)
    assert len(rig.looked) == 1
    thread = rig.k._thread
    rig.enabled = False
    rig.k.switch(False)
    thread.join(5)
    assert not thread.is_alive() and rig.k._thread is None


def test_the_setting_is_on_by_default_and_checked(ledger):
    assert app_settings.load()["signin_check"] is True
    with pytest.raises(app_settings.SettingsError):
        app_settings.save({"signin_check": "yes"})


# ---------------------------------------------------------------- through the app


def test_the_page_sees_the_flip_without_a_button(ledger, monkeypatch):
    a = own(ledger, "a")
    monkeypatch.setattr(adapter, "look", lambda p: False)
    monkeypatch.setattr(adapter, "freshness", lambda p: b"same")

    def ended(p):
        raise AdapterError(SIGNED_OUT, "needs_sign_in")

    monkeypatch.setattr(adapter, "open_session", ended)
    app = server.create_app(TOKEN, ledger)
    c, h = app.test_client(), {"X-NLH-Token": TOKEN}
    k = app.config["LOOKOUT"]
    assert k._thread is None  # built, but started only by serve()
    before = c.get("/api/signins", headers=h).get_json()["accounts"][str(a.id)]
    assert before["status"] == "ok"
    assert k.tick() == "ended"
    after = c.post("/api/signins/look", headers=h).get_json()
    assert after["accounts"][str(a.id)]["status"] == "needs_sign_in"
    assert after["accounts"][str(a.id)]["state"] == "ended"
    view = c.get("/api/state", headers=h).get_json()["accounts"][0]
    assert view["status"] == "needs_sign_in" and view["look"]["state"] == "ended"
    assert "Sign-in checks: on, 2 requests" in c.get("/api/diagnostics", headers=h).get_json()["text"]
    assert c.post("/api/settings", json={"signin_check": False}, headers=h).status_code == 200
    assert "Sign-in checks: off" in c.get("/api/diagnostics", headers=h).get_json()["text"]


def test_phones_cannot_start_or_see_checks():
    assert not {"look_at_signins", "signins"} & server.PHONE_ENDPOINTS
    assert server.phone_scrub({"look": {"state": "checked"}, "label": "x"}) == {"label": "x"}


# ---------------------------------------------------------------- the passive read itself


def fake_read(monkeypatch, exc=None):
    import notebooklm.auth as auth

    calls = []

    async def passive(path=None, profile=None):
        calls.append(path)
        if exc:
            raise exc
        return "csrf", "session"

    monkeypatch.setattr(auth, "fetch_tokens_passive", passive)
    return calls


def http_error(status):
    req = httpx.Request("GET", "https://notebooklm.google.com/")
    return httpx.HTTPStatusError("x", request=req, response=httpx.Response(status, request=req))


def test_look_reads_once_and_leaves_the_session_file_alone(ledger, monkeypatch):
    from nlh import paths

    f = paths.storage_path("p-a")
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"cookies": []}), encoding="utf-8")
    before = (f.read_bytes(), f.stat().st_mtime_ns)
    calls = fake_read(monkeypatch)
    assert adapter.look("p-a") is True
    assert calls == [f] and (f.read_bytes(), f.stat().st_mtime_ns) == before


@pytest.mark.parametrize(
    "exc", [ValueError("Authentication expired or invalid."), FileNotFoundError("no session file")]
)
def test_look_says_ended(monkeypatch, exc):
    fake_read(monkeypatch, exc)
    assert adapter.look("p-a") is False


@pytest.mark.parametrize(
    ("exc", "state"),
    [
        (httpx.ConnectError("offline"), "no_connection"),
        (http_error(503), "no_connection"),
        (http_error(429), "limit"),
        (TimeoutError(), "no_connection"),
    ],
)
def test_look_never_takes_no_answer_for_ended(monkeypatch, exc, state):
    fake_read(monkeypatch, exc)
    with pytest.raises(AdapterError) as got:
        adapter.look("p-a")
    assert got.value.state == state


def test_look_gives_up_after_its_time_limit(monkeypatch):
    import notebooklm.auth as auth

    async def slow(path=None, profile=None):
        await asyncio.sleep(30)

    monkeypatch.setattr(auth, "fetch_tokens_passive", slow)
    monkeypatch.setattr(adapter, "LOOK_TIMEOUT_S", 0.05)
    with pytest.raises(AdapterError) as got:
        adapter.look("p-a")
    assert got.value.state == "no_connection"


def test_the_confirming_open_offline_is_no_verdict(ledger, monkeypatch):
    a = own(ledger, "a")

    class Offline:
        async def __aenter__(self):
            raise httpx.ConnectError("offline")

        async def __aexit__(self, *exc):
            return None

    monkeypatch.setattr(adapter, "_client", lambda p: Offline())
    with pytest.raises(AdapterError) as got:
        acc.with_session(ledger, a, lambda: adapter.open_session(a.profile_name))
    assert got.value.state == "no_connection" and ledger.account(a.id).last_status == "ok"


def test_times_round_trip():
    now = datetime.now(UTC).replace(microsecond=0)
    assert lo._epoch(now.isoformat()) == now.timestamp() and lo._epoch(None) == lo._epoch("x") == 0
