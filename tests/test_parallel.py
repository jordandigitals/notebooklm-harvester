"""Two accounts harvesting at once (D-049, project rule 7): at most one download per account and two across
accounts, a slow-down when Google asks for one, and nothing overwritten, lost or saved twice."""

import asyncio
import shutil
import threading
import time
from pathlib import Path

import pytest
from conftest import needs_ffmpeg

from nlh import accounts, adapter, harvest, media, naming, paths, places, server
from nlh.adapter import AdapterError, AudioOverview, Notebook, SessionStatus

TOKEN = "k"
H = {"X-NLH-Token": TOKEN}


def wait_for(cond, timeout=10.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def _ov(aid, title="Same title", notebook="Same notebook"):
    return AudioOverview(aid, title, "nb-" + aid, notebook, "2026-11-12T09:00:00+00:00", "completed")


def _threads(*fns):
    """Run these together; an error in any of them fails the test."""
    errors = []

    def guard(fn):
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)

    ts = [threading.Thread(target=guard, args=(fn,), daemon=True) for fn in fns]
    for t in ts:
        t.start()
    for t in ts:
        t.join(120)
    assert not any(t.is_alive() for t in ts)
    assert not errors, errors


# ---------------------------------------------------------------- places


def test_two_places_one_per_account_first_come_first_served():
    p = places.Places()
    a, b = p.take(1), p.take(2)
    got = []

    def waiter(acct):
        ticket = p.take(acct)
        got.append(acct)
        p.give_back(ticket)

    first = threading.Thread(target=waiter, args=(3,), daemon=True)
    first.start()
    assert wait_for(lambda: len(p.line) == 1)
    second = threading.Thread(target=waiter, args=(1,), daemon=True)
    second.start()
    assert wait_for(lambda: len(p.line) == 2)
    time.sleep(0.3)
    assert not got  # both places taken
    p.give_back(b)
    first.join(5)
    time.sleep(0.3)
    assert got == [3]  # a place is free now, but account 1 already holds one
    p.give_back(a)
    second.join(5)
    assert got == [3, 1] and not p.active and not p.line


def test_stop_ends_a_wait_for_a_place_at_once_and_says_why_it_waited():
    p = places.Places()
    held = [p.take(1), p.take(2)]
    cancel, said, out = threading.Event(), [], []
    t = threading.Thread(target=lambda: out.append(p.take(3, cancel, said.append)), daemon=True)
    t.start()
    assert wait_for(lambda: said == [places.WAITING_PLACE])
    cancel.set()
    t.join(1)
    assert out == [None] and not p.line
    for h in held:
        p.give_back(h)


def test_rate_limit_drops_to_one_place_without_cutting_off_a_download_and_goes_back(caplog):
    p = places.Places()
    a, b = p.take(4), p.take(9)
    with caplog.at_level("INFO"):
        p.rate_limited(9)
        p.rate_limited(4)  # both are told; one line in the log
    assert p.limit == 1 and len(p.active) == 2  # the two in progress carry on
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["rate limit while accounts 4, 9 were running: one download at a time for this round"]
    p.give_back(a)
    got, said = [], []
    t = threading.Thread(target=lambda: got.append(p.take(4, None, said.append)), daemon=True)
    t.start()
    assert wait_for(lambda: said == [places.WAITING_PLACE_SLOW]) and not got  # one still runs
    p.give_back(b)
    t.join(5)
    assert got
    p.new_round()
    assert p.limit == 2
    other = p.take(9)
    assert len(p.active) == 2
    p.give_back(other)
    p.give_back(got[0])


def test_rate_limit_on_one_account_alone_changes_nothing():
    p = places.Places()
    t = p.take(1)
    p.rate_limited(1)
    assert p.limit == 2
    p.give_back(t)


def test_adapter_tells_only_the_listener_of_the_account_that_was_limited(monkeypatch):
    class Limited(Exception):
        pass

    monkeypatch.setattr(adapter, "_is_rate_limit", lambda exc: isinstance(exc, Limited))

    async def no_sleep(_s):
        return None

    told = {1: 0, 2: 0}

    def work(acct, failures):
        left = [failures]

        async def call():
            if left[0]:
                left[0] -= 1
                raise Limited
            return "ok"

        def listener():
            told[acct] += 1

        with adapter.on_rate_limit(listener):
            assert asyncio.run(adapter._with_backoff(call, sleep=no_sleep)) == "ok"

    _threads(lambda: work(1, 2), lambda: work(2, 0))
    assert told == {1: 2, 2: 0}
    adapter.tell_rate_limit()  # nobody listens any more
    assert told == {1: 2, 2: 0}


# ---------------------------------------------------------------- names and leftovers


def test_two_saves_racing_for_one_name_never_overwrite(home, tmp_path):
    """The step that picks and creates the file, raced 200 times (condition B)."""
    out = tmp_path / "out"
    out.mkdir()
    for n in range(200):
        start = threading.Barrier(2)

        def save(who, n=n, start=start):
            work = tmp_path / f"w-{who}"
            work.mkdir(exist_ok=True)
            start.wait(10)
            final, part = harvest._reserve(lambda: naming.unique_path(out, f"Name {n}"), work)
            part.write_text(who)
            harvest._place(part, final)

        _threads(lambda: save("a"), lambda: save("b"))
        both = [out / f"Name {n}.mp3", out / f"Name {n} (2).mp3"]
        assert sorted(f.read_text() for f in both) == ["a", "b"]
    assert len(list(out.iterdir())) == 400  # no third file, no .part left


@needs_ffmpeg
def test_two_accounts_one_folder_same_titles_every_row_and_every_file(ledger, tmp_path, sample_m4a):
    """Conditions B and C: the rows in the ledger and the files on disk agree exactly."""
    out = tmp_path / "out"
    out.mkdir()
    a, b = ledger.add_account("p1", "A"), ledger.add_account("p2", "B")
    most, now_running, lock = [0], [0], threading.Lock()

    def dl(_profile, _ov, dest):
        with lock:
            now_running[0] += 1
            most[0] = max(most[0], now_running[0])
        time.sleep(0.05)
        shutil.copyfile(sample_m4a, dest)
        with lock:
            now_running[0] -= 1
        return dest

    def run(acct, prefix):
        res = harvest.harvest_many(ledger, acct, [_ov(f"{prefix}{i}") for i in range(6)], out, downloader=dl)
        assert [r.outcome for r in res] == ["saved"] * 6

    _threads(lambda: run(a, "a"), lambda: run(b, "b"))
    assert most[0] == 2  # they really ran side by side
    rows = ledger.harvests()
    files = sorted(str(f) for f in out.rglob("*") if f.is_file())
    assert len(rows) == 12 and sorted(r.saved_path for r in rows) == files
    for r in rows:
        assert media.sha256(Path(r.saved_path)) == r.sha256
        assert f"artifact:{r.artifact_id}" in media.probe(Path(r.saved_path)).tags["comment"]
    assert not places.PLACES.active and not places.CLAIMS.held


def test_leftover_part_of_a_crash_is_swept_and_a_strangers_is_not(home, tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    ours, theirs = out / "Ours.mp3.part", out / "Theirs.mp3.part"
    theirs.write_text("another program's")
    work = paths.temp_dir() / "item-crashed"
    work.mkdir()
    _final, part = harvest._reserve(lambda: naming.unique_path(out, "Ours"), work)
    assert part == ours and ours.exists()
    (paths.temp_dir() / "item-old").mkdir()  # left by a version that wrote no note
    assert naming.unique_path(out, "Ours").name == "Ours (2).mp3"  # it blocks the name until swept
    assert harvest.sweep_leftovers() == 1
    assert not ours.exists() and theirs.read_text() == "another program's"
    assert not list(paths.temp_dir().glob("item-*"))
    assert naming.unique_path(out, "Ours").name == "Ours.mp3"


# ---------------------------------------------------------------- one overview, two accounts


@needs_ffmpeg
@pytest.mark.parametrize("first_works", [True, False])
def test_overview_shared_by_both_accounts_is_saved_once(ledger, tmp_path, sample_m4a, first_works):
    """The second account waits: then the file is already there, or it takes over after a failure."""
    a, b = ledger.add_account("p1", "A"), ledger.add_account("p2", "B")
    out_a, out_b = tmp_path / "a", tmp_path / "b"
    out_a.mkdir()
    out_b.mkdir()
    in_first, release, calls, said, res = threading.Event(), threading.Event(), [], [], {}

    def dl(profile, _ov, dest):
        calls.append(profile)
        if profile == "p1":
            in_first.set()
            release.wait(10)
            if not first_works:
                raise AdapterError("Could not reach NotebookLM.")
        shutil.copyfile(sample_m4a, dest)
        return dest

    def first():
        (res["a"],) = harvest.harvest_many(ledger, a, [_ov("shared")], out_a, downloader=dl)

    def second():
        assert in_first.wait(10)
        (res["b"],) = harvest.harvest_many(
            ledger, b, [_ov("shared")], out_b, downloader=dl, on_item=lambda *x: said.append(x[3])
        )

    def let_go():
        assert wait_for(lambda: places.WAITING_CLAIM in said)
        release.set()

    _threads(first, second, let_go)
    files = [f for f in tmp_path.rglob("*.mp3")]
    rows = ledger.harvests()
    assert len(files) == 1 and len(rows) == 1 and rows[0].saved_path == str(files[0])
    if first_works:
        assert calls == ["p1"] and res["a"].outcome == "saved" and res["b"].outcome == "skipped"
        assert rows[0].account_id == a.id
    else:
        assert calls == ["p1", "p2"] and res["a"].outcome == "failed" and res["b"].outcome == "saved"
        assert rows[0].account_id == b.id


@needs_ffmpeg
def test_scan_never_takes_a_row_a_harvest_saved_meanwhile(ledger, tmp_path, sample_m4a, monkeypatch):
    a, b = ledger.add_account("p1", "A"), ledger.add_account("p2", "B")
    out = tmp_path / "out"
    out.mkdir()
    ov = _ov("x")
    (r,) = harvest.harvest_many(
        ledger, a, [ov], out, downloader=lambda p, o, d: shutil.copyfile(sample_m4a, d)
    )
    row = ledger.harvest("x")
    ledger.conn.execute("DELETE FROM harvests")  # the scan starts before the harvest recorded it
    ledger.conn.commit()
    real = media.sha256

    def saved_during_the_hash(path):
        with ledger.transaction() as c:
            ledger.record(
                c,
                account_id=a.id,
                notebook_id=ov.notebook_id,
                artifact_id="x",
                overview_title=ov.title,
                notebook_title=ov.notebook_title,
                created_at=ov.created_at,
                saved_path=row.saved_path,
                size_bytes=row.size_bytes,
                duration_s=row.duration_s,
                sha256=row.sha256,
                origin="harvest",
            )
        return real(path)

    monkeypatch.setattr(media, "sha256", saved_during_the_hash)
    found = harvest.scan_folder(ledger, b, out, {"x": ov}, lambda _m: None)
    assert found.added == found.relinked == 0 and found.already == 1
    assert ledger.harvest("x").account_id == a.id


# ---------------------------------------------------------------- sign-ins


def test_two_stale_chrome_accounts_are_reread_one_after_the_other(ledger, monkeypatch):
    """Both sessions go stale during a two-account run: neither harvest fails for it (condition D)."""
    monkeypatch.setattr(accounts, "uses_own_signin", lambda a: False)
    a = ledger.add_account("p1", "A", "a@example.com", "Profile 2")
    b = ledger.add_account("p2", "B", "b@example.com", "Profile 5")
    fresh, running, most, order = set(), [0], [0], []

    def reread(name, _folder, _email, _verify=True):
        running[0] += 1
        most[0] = max(most[0], running[0])
        order.append(name)
        time.sleep(0.2)
        fresh.add(name)
        running[0] -= 1
        return SessionStatus("ok", "Signed in.", None)

    monkeypatch.setattr(adapter, "login_from_chrome", reread)
    start, out = threading.Barrier(2), {}

    def go(acct):
        start.wait(10)

        def call():
            if acct.profile_name not in fresh:
                raise AdapterError("Sign in again.", "needs_sign_in")
            return acct.profile_name

        out[acct.id] = accounts.with_session(ledger, acct, call)

    _threads(lambda: go(a), lambda: go(b))
    assert out == {a.id: "p1", b.id: "p2"}
    assert sorted(order) == ["p1", "p2"] and most[0] == 1  # each once, never together


# ---------------------------------------------------------------- the whole app


@pytest.fixture
def two(ledger, tmp_path, sample_m4a, monkeypatch):
    """The app with two accounts of four overviews each, and a gate on every download."""
    accts = []
    for n, name in enumerate(("A", "B"), 1):
        acct = ledger.add_account(f"p{n}", name)
        out = tmp_path / name
        out.mkdir()
        ledger.update_account(acct.id, output_dir=str(out), last_status="ok")
        nb = Notebook(f"nb{n}", f"Notebook {name}", "2026-11-12T09:00:00+00:00", "owner")
        ovs = [
            AudioOverview(
                f"{name}{i}", f"Title {i}", nb.id, nb.title, "2026-11-12T09:00:00+00:00", "completed"
            )
            for i in range(4)
        ]
        ledger.save_listing(acct.id, server._dump_listing([(nb, ovs)]))
        accts.append(ledger.account(acct.id))
    gates = {"p1": threading.Semaphore(0), "p2": threading.Semaphore(0)}
    started, limited = [], set()

    def dl(profile, ov, dest):
        started.append(ov.artifact_id)
        assert gates[profile].acquire(timeout=30)
        if ov.artifact_id in limited:
            adapter.tell_rate_limit()
        shutil.copyfile(sample_m4a, dest)
        return dest

    monkeypatch.setattr(adapter, "download_overview", dl)
    app = server.create_app(TOKEN, ledger)
    app.testing = True
    c = app.test_client()
    c.worker, c.accts, c.gates, c.started, c.limited = app.config["WORKER"], accts, gates, started, limited
    yield c
    for g in gates.values():
        g.release(20)


def _harvest_both(c, n=4):
    a, b = c.accts
    items = [{"account_id": a.id, "artifact_id": f"A{i}"} for i in range(n)]
    items += [{"account_id": b.id, "artifact_id": f"B{i}"} for i in range(n)]
    r = c.post("/api/harvest", json={"items": items}, headers=H).get_json()
    assert r["not_started"] == "" and [j["account_id"] for j in r["jobs"]] == [a.id, b.id]
    return [c.worker.jobs[j["id"]] for j in r["jobs"]]


@needs_ffmpeg
def test_stop_one_account_leaves_the_other_running_and_whole(two, ledger):
    """Conditions C, F, G and H through the app's own routes."""
    job_a, job_b = _harvest_both(two)
    assert wait_for(lambda: sorted(two.started) == ["A0", "B0"])  # both at work, one file each
    active = two.get("/api/jobs", headers=H).get_json()
    assert [j["id"] for j in active] == [job_a.id, job_b.id]
    r = two.post("/api/quit", headers=H, json={})
    assert r.status_code == 400 and "still running" in r.get_json()["error"]
    two.gates["p1"].release()
    assert wait_for(lambda: "A1" in two.started)
    two.post(f"/api/jobs/{job_a.id}/cancel", headers=H)
    two.gates["p1"].release()  # the download in hand ends; then it stops
    assert wait_for(lambda: job_a.state == "cancelled")
    assert job_b.state == "running"
    assert two.post("/api/quit", headers=H, json={}).status_code == 400
    two.gates["p2"].release(4)
    assert wait_for(lambda: job_b.state == "done", 30)
    rows = ledger.harvests()
    assert sorted(r.artifact_id for r in rows) == ["A0", "B0", "B1", "B2", "B3"]
    files = sorted(str(f) for a in two.accts for f in Path(a.output_dir).rglob("*") if f.is_file())
    assert sorted(r.saved_path for r in rows) == files  # nothing half-saved, nothing unrecorded
    assert all(media.sha256(Path(r.saved_path)) == r.sha256 for r in rows)
    ended = two.get(f"/api/jobs?ids={job_a.id}", headers=H).get_json()
    assert [j["state"] for j in ended] == ["cancelled"]  # the page can read how it ended


@needs_ffmpeg
def test_slow_down_is_shown_logged_once_and_over_after_the_round(two, caplog):
    """Condition L: the panel's sentence, the one log line, and two at once again afterwards."""
    two.limited.add("B0")
    with caplog.at_level("INFO"):
        job_a, job_b = _harvest_both(two, 2)
        assert wait_for(lambda: len(two.started) == 2)
        view = {j["id"]: j for j in two.get("/api/jobs", headers=H).get_json()}
        assert all(v["note"] == "" and v["waiting"] == "" for v in view.values())
        two.gates["p2"].release()  # B0 meets the rate limit, then is saved; A0 is still downloading
        assert wait_for(lambda: job_b.view()["waiting"] == places.WAITING_PLACE_SLOW)
        assert job_a.state == "running" and sorted(two.started) == ["A0", "B0"]  # A0 not cut off
        view = [j["note"] for j in two.get("/api/jobs", headers=H).get_json()]
        assert view == [places.SLOW_NOTE] * 2
        assert places.SLOW_NOTE == "Google asked us to slow down, so downloads run one at a time for now."
        two.gates["p1"].release(2)
        two.gates["p2"].release(1)
        assert wait_for(lambda: job_a.state == job_b.state == "done", 30)
    ids = ", ".join(str(a.id) for a in two.accts)
    said = [r.getMessage() for r in caplog.records if "rate limit" in r.getMessage()]
    assert said == [f"rate limit while accounts {ids} were running: one download at a time for this round"]
    assert wait_for(lambda: places.PLACES.limit == 2)
    assert job_a.view()["note"] == ""


@needs_ffmpeg
def test_a_sign_in_that_ends_fails_that_account_only(two, ledger, monkeypatch):
    """A harvest whose sign-in has ended says so on its own line; the other account saves everything."""
    monkeypatch.setattr(accounts, "uses_own_signin", lambda a: True)
    good = adapter.download_overview

    def dl(profile, ov, dest):
        if profile == "p1":
            raise AdapterError("Use Sign in again.", "needs_sign_in")
        return good(profile, ov, dest)

    monkeypatch.setattr(adapter, "download_overview", dl)
    two.gates["p2"].release(4)
    job_a, job_b = _harvest_both(two)
    assert wait_for(lambda: job_a.state == "failed" and job_b.state == "done", 30)
    assert job_a.message == "Saved 0, skipped 0, failed 4." and job_b.message.startswith("Saved 4,")
    assert all("Sign in again" in i["step"] for i in job_a.items.values())
    assert [ledger.account(a.id).last_status for a in two.accts] == ["needs_sign_in", "ok"]
    assert sorted(r.artifact_id for r in ledger.harvests()) == ["B0", "B1", "B2", "B3"]


def test_an_old_running_job_stays_in_the_page_state(two):
    release = threading.Event()
    old = two.worker.submit("harvest", "Long one", lambda job: release.wait(20), two.accts[0].id)
    later = [two.worker.submit("refresh", str(n), lambda job: None, two.accts[1].id) for n in range(25)]
    assert wait_for(lambda: all(j.state == "done" for j in later))
    listed = [j["id"] for j in two.get("/api/state", headers=H).get_json()["jobs"]]
    assert old.id in listed and len(listed) == 21
    release.set()


def test_accounts_that_cannot_harvest_are_named_and_the_rest_start(two, ledger, tmp_path):
    a, b = two.accts
    ledger.update_account(b.id, output_dir=str(tmp_path / "gone"))
    items = [{"account_id": a.id, "artifact_id": "A0"}, {"account_id": b.id, "artifact_id": "B0"}]
    r = two.post("/api/harvest", json={"items": items}, headers=H).get_json()
    assert [j["account_id"] for j in r["jobs"]] == [a.id]
    assert r["not_started"] == "Not started: 1 (B has no reachable output folder)."
