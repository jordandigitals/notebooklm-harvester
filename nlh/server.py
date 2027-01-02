"""Local web page (D-015, D-016): Flask on 127.0.0.1 with a per-launch token (R8).

All slow work (listing, harvesting, sign-ins) runs in background lanes (Worker): one job at a time
per account, never two sign-ins at once, and at most two downloads across accounts (nlh.places, D-049).
"""

from __future__ import annotations

import dataclasses
import hmac
import json
import logging
import math
import os
import queue
import re
import secrets
import socket
import string
import sys
import threading
import time
import uuid
import webbrowser
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path

from flask import Flask, Response, abort, g, jsonify, redirect, request, send_file, send_from_directory

from nlh import (
    APP_NAME,
    __version__,
    accounts,
    adapter,
    demo,
    harvest,
    media,
    naming,
    paths,
    phone,
    places,
    procs,
    studio_routes,
)
from nlh import keepalive as keepalive_mod
from nlh import lookout as lookout_mod
from nlh import settings as app_settings
from nlh.ledger import Ledger
from nlh.log import get_logger

log = get_logger()
STATIC = Path(__file__).parent / "static"

PHONE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{{APP_NAME}}</title>
<link rel="stylesheet" href="/static/app.css"></head><body><main class="layout phone-page">
<section class="panel"><h1 class="brand">{{APP_NAME}}</h1>{{BODY}}</section></main></body></html>"""

# Phone requests may only read and stream (D-026). Everything not listed is refused, whatever the method.
PHONE_ENDPOINTS = frozenset(
    {
        "index",
        "static_file",
        "state",
        "get_settings",
        "whole_library",
        "history_page",
        "history_notebooks",
        "item_details",
        "stats",
        "play",
        "get_position",
    }
)
# The one write a paired phone may make (D-037): save its listening position. Nothing else.
PHONE_WRITE_ENDPOINTS = frozenset({"save_position"})
PHONE_OPEN_ENDPOINTS = frozenset({"phone_pair_page", "phone_pair_post"})  # before a phone is paired
# What a phone does not need and must not see over plain HTTP: account emails, Chrome profiles,
# folders and settings are dropped; full paths are cut to the file or folder name.
PHONE_DROP_KEYS = frozenset(
    {
        "email",
        "chrome_profile",
        "output_dir",
        "long_folder",
        "look",
        "default_output",
        "naming_template",
        "studio_shared_accounts",
        "studio_ask_warned",
        "phone_enabled",
        "phone_port",
        "sha256",
    }
)
PHONE_NAME_KEYS = frozenset({"saved_path", "path", "folder"})


def phone_scrub(value):
    """Remove what a phone must not see from a JSON answer (see PHONE_DROP_KEYS)."""
    if isinstance(value, dict):
        out = {}
        for k, v in value.items():
            if k in PHONE_DROP_KEYS:
                continue
            if k in PHONE_NAME_KEYS and isinstance(v, str):
                v = Path(v.replace("\\", "/")).name
            out[k] = phone_scrub(v)
        return out
    if isinstance(value, list):
        return [phone_scrub(v) for v in value]
    return value


class _PhoneStream:
    """A phone response body that stops once the phone is removed or listening is off, and
    always closes the file underneath (also when it is never read, as for HEAD)."""

    def __init__(self, inner, still_ok):
        self.inner, self.still_ok = inner, still_ok

    def __iter__(self):
        for chunk in self.inner:
            if not self.still_ok():
                break
            yield chunk

    def close(self):
        """Close the wrapped file or iterator."""
        close = getattr(self.inner, "close", None)
        if close:
            close()


# Static files a phone may load without the pairing cookie (browsers often fetch the manifest and
# icons without credentials). None of them holds any data.
PHONE_OPEN_STATIC = frozenset(
    {
        "app.css",
        "favicon.svg",
        "manifest.webmanifest",
        "icons/icon-192.png",
        "icons/icon-512.png",
        "icons/icon-maskable-512.png",
        "icons/apple-touch-icon.png",
    }
)

STALE_PAGE = """<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1"><title>{{APP_NAME}}</title>
<link rel="stylesheet" href="/static/app.css"></head><body><main class="layout">
<section class="panel"><h1 class="brand">{{APP_NAME}}</h1>
<p>This page was opened without the app's private key, or with an old one.</p>
<p>Close this tab and use the tab the app opened, or start the app again
(double-click the launcher). It opens the right page for you.</p></section></main></body></html>"""


# ---------------------------------------------------------------- jobs


@dataclass
class Job:
    """One unit of background work and its visible progress."""

    id: str
    kind: str
    account_id: int | None
    title: str
    state: str = "queued"  # queued | running | done | failed
    lines: list[str] = field(default_factory=list)
    items: dict[str, dict] = field(default_factory=dict)
    message: str = ""
    pct: float | None = None  # overall fraction for harvests
    total: int = 0
    current: str | None = None
    cancel: threading.Event = field(default_factory=threading.Event)
    started_at: float | None = None
    finished_at: float | None = None
    result: dict | None = None  # a job's answer for the page (Studio plan), memory only
    accounts: frozenset = frozenset()  # every account this job works on (the same-account guard, D-042)

    def view(self) -> dict:
        """JSON view for the page."""
        return {
            "id": self.id,
            "kind": self.kind,
            "account_id": self.account_id,
            "title": self.title,
            "state": self.state,
            "lines": self.lines[-50:],
            "items": self.items,
            "message": self.message,
            "pct": self.pct,
            "total": self.total,
            "current": self.current,
            "cancelling": self.cancel.is_set() and self.state in ("queued", "running"),
            # No download place yet: the words for the line, "" while it is working (D-049).
            "waiting": step
            if (step := (self.items.get(self.current) or {}).get("step")) in places.WAITS
            else "",
            # A plain line for the panel while Google has asked for one download at a time (D-049).
            "note": places.SLOW_NOTE
            if self.kind == "harvest" and self.state == "running" and places.PLACES.slowed
            else "",
            "result": self.result,
            "elapsed_s": round((self.finished_at or time.time()) - self.started_at, 1)
            if self.started_at
            else 0,
        }


class TryLimit:
    """A simple sliding-window limit on tries (D-030: rate-limits adding from Chrome)."""

    def __init__(self, limit: int = 10, window_s: float = 600.0):
        self.limit, self.window_s = limit, window_s
        self.times: list[float] = []
        self.lock = threading.Lock()

    def allow(self) -> bool:
        """Count one try; False once the window already holds the limit."""
        now = time.monotonic()
        with self.lock:
            self.times = [t for t in self.times if now - t < self.window_s]
            if len(self.times) >= self.limit:
                return False
            self.times.append(now)
            return True


SESSION_KINDS = frozenset({"add", "signin", "check"})  # the session lane (D-042); everything else is work
READERS = 2  # accounts whose notebook lists are read at once (D-049)
READ_WAIT = "Waiting for another account's list refresh to finish"
SIGNIN_WAIT_S = 300.0  # a sign-in kept waiting longer than this cancels itself (D-042, condition B)
SIGNIN_GAVE_UP = "This sign-in waited too long and was not started. Press Sign in again when you are ready."
_WAIT_NAMES = {
    "harvest": "harvest",
    "refresh": "list refresh",
    "scan": "folder scan",
    "studio-ask": "Studio request",
    "signin": "sign-in",
    "add": "sign-in",
    "check": "session check",
    "keepalive": "sign-in refresh",
    "look": "sign-in check",
    "studio-save": "Studio save",
}


def lane_of(kind: str, account_id: int | None = None) -> str:
    """Which lane a job runs in: "session" (sign-ins and checks), or the work lane of its account."""
    return "session" if kind in SESSION_KINDS else f"work-{account_id or 0}"


class Worker:
    """Background jobs in lanes, each lane one job at a time (D-042, D-049).

    Every account has its own work lane for harvests, list refreshes, folder scans and Studio
    requests: jobs of one account run in order, jobs of different accounts run side by side. How many
    download at once is not decided here but by nlh.places. The session lane runs sign-ins and
    session checks: never two sign-ins at once. A job and a sign-in for the same account never
    overlap, in either direction: the later one waits and says so. A sign-in that waited longer than
    SIGNIN_WAIT_S cancels itself instead of opening a window nobody is waiting at. At most READERS
    accounts read their notebook lists at once.
    """

    def __init__(self, signin_wait_s: float | None = None):
        self.jobs: dict[str, Job] = {}
        self.order: list[str] = []
        self.queues: dict[str, queue.Queue] = {}  # lane -> its jobs; a lane starts with its first job
        self.running: dict[str, Job] = {}  # lane -> its running job
        self.read_line: list[str] = []  # refreshes waiting for a turn to read, first come first
        self.cond = threading.Condition()
        self.signin_wait_s = SIGNIN_WAIT_S if signin_wait_s is None else signin_wait_s

    def submit(self, kind: str, title: str, fn, account_id: int | None = None, accounts=None) -> Job:
        """Queue a job; fn receives the Job to report progress. accounts: every account it works on
        (defaults to account_id)."""
        job = Job(uuid.uuid4().hex[:12], kind, account_id, title)
        ids = accounts if accounts is not None else ([account_id] if account_id is not None else [])
        job.accounts = frozenset(ids)
        lane = lane_of(kind, account_id)
        with self.cond:
            self.jobs[job.id] = job
            self.order.append(job.id)
            if lane not in self.queues:
                self.queues[lane] = queue.Queue()
                threading.Thread(target=self._loop, args=(lane,), daemon=True, name=f"nlh-{lane}").start()
            self.queues[lane].put((job, fn))
        return job

    def active(self, kind: str | None = None) -> list[Job]:
        """Jobs queued or running in any lane, oldest first (only this kind, if given)."""
        jobs = [self.jobs[j] for j in list(self.order)]
        return [j for j in jobs if j.state in ("queued", "running") and kind in (None, j.kind)]

    def busy(self) -> bool:
        """True while any job is queued or running, in any lane."""
        return bool(self.active())

    def _blocker(self, job: Job, lane: str) -> Job | None:
        """A running job on the other side (session or work) that uses one of this job's accounts."""
        for other_lane, other in self.running.items():
            if (other_lane == "session") != (lane == "session") and job.accounts & other.accounts:
                return other
        return None

    def _must_wait_to_read(self, job: Job) -> bool:
        """A refresh waits while READERS others read, or while others were waiting before it."""
        if job.kind != "refresh":
            return False
        if job.id not in self.read_line:
            self.read_line.append(job.id)
        reading = sum(j.kind == "refresh" for j in self.running.values())
        return self.read_line.index(job.id) >= READERS - reading

    def _start(self, job: Job, lane: str) -> bool:
        """Wait for the same-account guard, then mark the job running. False: it will not run."""
        waited = None
        with self.cond:
            try:
                while True:
                    if job.cancel.is_set():
                        job.state, job.message = "cancelled", "Cancelled before it started."
                        job.finished_at = time.time()
                        return False
                    holder = self.running.get(lane)
                    if holder is not None:  # a sign-in refresh (D-043) or a Studio save holds the lane
                        job.message = (
                            f"Waiting a moment for a {_WAIT_NAMES.get(holder.kind, holder.kind)} to finish"
                        )
                        self.cond.wait(0.5)
                        continue
                    other = self._blocker(job, lane)
                    if other is not None and job.id in self.read_line:
                        self.read_line.remove(job.id)  # waiting for its own sign-in: let others read
                    if other is None:
                        if self._must_wait_to_read(job):
                            job.message = READ_WAIT
                            self.cond.wait(0.5)
                            continue
                        self.running[lane] = job
                        job.state, job.message = "running", ""
                        job.started_at = time.time()
                        return True
                    if waited is None:
                        waited = time.monotonic()
                    job.message = (
                        f"Waiting for the {_WAIT_NAMES.get(other.kind, other.kind)} of this account to finish"
                    )
                    if job.kind == "signin" and time.monotonic() - waited > self.signin_wait_s:
                        job.state, job.message = "cancelled", SIGNIN_GAVE_UP
                        job.finished_at = time.time()
                        return False
                    self.cond.wait(0.5)
            finally:
                if job.id in self.read_line:
                    self.read_line.remove(job.id)

    def _done(self, lane: str) -> None:
        with self.cond:
            self.running.pop(lane, None)
            self.cond.notify_all()

    def run_hidden(self, kind: str, accounts, fn):
        """Run fn in the session lane without making it a visible job (the keepalive, D-043).

        Returns fn's result, or None without running it when the session lane is busy (a sign-in or
        check runs) or a job for one of these accounts runs: the caller tries again later rather than
        waiting. It is not a job: the page does not show it and Quit is not refused by it.
        """
        hidden = Job("hidden-" + uuid.uuid4().hex[:8], kind, None, kind)
        hidden.accounts = frozenset(accounts)
        with self.cond:
            if self.running.get("session") is not None or self._blocker(hidden, "session") is not None:
                return None
            if any(j.kind in SESSION_KINDS and j.state == "queued" for j in self.active()):
                return None  # a sign-in is about to start: let it go first
            self.running["session"] = hidden
        try:
            return fn()
        finally:
            self._done("session")

    @contextmanager
    def hold(self, account_id: int, kind: str = "studio-save"):
        """Hold an account's work lane for a moment, waiting for its running job first (a Studio save)."""
        hidden = Job("hidden-" + uuid.uuid4().hex[:8], kind, account_id, kind)
        hidden.accounts = frozenset([account_id])
        lane = lane_of(kind, account_id)
        with self.cond:
            while self.running.get(lane) is not None or self._blocker(hidden, lane) is not None:
                self.cond.wait(0.5)
            self.running[lane] = hidden
        try:
            yield
        finally:
            self._done(lane)

    def _loop(self, lane: str):
        while True:
            job, fn = self.queues[lane].get()
            if not self._start(job, lane):
                self._end_round()
                continue
            try:
                fn(job)
                if job.state == "running":
                    job.state = "done"
            except (accounts.AccountError, adapter.AdapterError) as exc:
                job.state, job.message = "failed", getattr(exc, "message", str(exc))
            except Exception as exc:  # last resort: plain message, detail in the log
                log.exception("job %s failed: %s", job.kind, type(exc).__name__)
                job.state, job.message = "failed", "Something went wrong. Details are in the log."
            finally:
                job.finished_at = time.time()
                self._done(lane)
                self._end_round()

    def _end_round(self) -> None:
        """Once no harvest runs or waits, a slow-down asked for by Google is over (D-049)."""
        with self.cond:
            if not self.active("harvest"):
                places.PLACES.new_round()


# ---------------------------------------------------------------- app


def create_app(token: str, ledger: Ledger | None = None) -> Flask:
    """Build the Flask app. Every request needs the launch token and a local Host."""
    app = Flask(__name__, static_folder=None)
    led = ledger or Ledger()
    # NLH_SIGNIN_WAIT_S: tests only, a short wait before a held-back sign-in cancels itself (D-042).
    wait = os.environ.get("NLH_SIGNIN_WAIT_S")
    worker = Worker(float(wait) if wait else None)
    app.config["WORKER"] = worker
    # Session keepalive (D-043): built here so diagnostics can show it; started only by serve(), so tests and
    # other uses of create_app never poke anything on their own.
    app.config["KEEPALIVE"] = keepalive_mod.Keepalive(
        led,
        worker,
        poke=lambda acct: accounts.with_session(led, acct, lambda: adapter.keepalive_poke(acct.profile_name)),
        enabled=lambda: bool(app_settings.load()["signin_refresh"]),
        # NLH_KEEPALIVE_TICK_S: tests only, so a screen test does not wait half a minute for the first poke.
        tick_s=float(os.environ.get("NLH_KEEPALIVE_TICK_S") or keepalive_mod.TICK_S),
    )

    def confirm_ended(acct) -> tuple[bool, bool]:
        """The ordinary open after a passive read said "ended" (D-050): (it works, a cookie was renewed)."""
        before = adapter.freshness(acct.profile_name)
        try:
            accounts.with_session(led, acct, lambda: adapter.open_session(acct.profile_name))
            works = True
        except adapter.AdapterError as exc:
            if exc.state != "needs_sign_in":
                raise
            works = False
        return works, adapter.freshness(acct.profile_name) not in (None, before)

    # Sign-in checks (D-050), started only by serve() as well. NLH_LOOK_*: tests only, shorter waits.
    app.config["LOOKOUT"] = lookout_mod.Lookout(
        led,
        worker,
        look=lambda acct: adapter.look(acct.profile_name),
        confirm=confirm_ended,
        enabled=lambda: bool(app_settings.load()["signin_check"]),
        interval_s=float(os.environ.get("NLH_LOOK_INTERVAL_S") or lookout_mod.INTERVAL_S),
        front_s=float(os.environ.get("NLH_LOOK_FRONT_S") or lookout_mod.FRONT_S),
        gap_s=float(os.environ.get("NLH_LOOK_GAP_S") or lookout_mod.GAP_S),
        tick_s=float(os.environ.get("NLH_LOOK_TICK_S") or lookout_mod.TICK_S),
    )
    chrome_tries = TryLimit()
    app.config["CHROME_TRIES"] = chrome_tries
    phones = phone.PhoneState()
    phones.load()
    app.config["PHONES"] = phones
    library: dict[int, list] = {}  # account id -> [(Notebook, [AudioOverview])]
    cached_at: dict[int, str] = {}  # account id -> when a cached listing was read

    cookie_name = "nlh_key"

    @app.before_request
    def guard():
        """Host check, then the page key from the URL (first open), a header or the cookie."""
        if request.environ.get(phone.ENV_MARK):
            return phone_guard()
        host = (request.host or "").split(":")[0]
        if host not in ("127.0.0.1", "localhost"):
            abort(403)
        if request.path.startswith("/static/"):
            return None
        if request.path == "/favicon.ico":
            return "", 204
        url_key = request.args.get("t") or ""
        header_key = request.headers.get("X-NLH-Token") or ""
        cookie_key = request.cookies.get(cookie_name) or ""
        given = url_key or header_key or cookie_key
        if not given or not hmac.compare_digest(given, token):
            if request.path.startswith("/api/"):
                return jsonify(error="This page's key is out of date. Reopen the app's page."), 403
            return STALE_PAGE.replace("{{APP_NAME}}", APP_NAME), 403
        if url_key and request.method == "GET" and request.path == "/":
            # Move the key out of the address bar into an HttpOnly cookie, keep any view state.
            rest = request.args.to_dict(flat=True)
            rest.pop("t", None)
            query = "&".join(f"{k}={v}" for k, v in rest.items())
            resp = redirect("/" + (f"?{query}" if query else ""), code=302)
            resp.set_cookie(
                cookie_name, token, max_age=30 * 86400, httponly=True, samesite="Strict", path="/"
            )
            return resp
        if request.method not in ("GET", "HEAD") and not header_key:
            # Cookie-only writes must also carry the page's own header (cross-site forms cannot).
            if request.headers.get("X-NLH-Req") != "1":
                return jsonify(error="Refused: missing request header."), 403
        return None

    def phone_page(body: str, status: int = 200):
        """A small page for the phone (not paired, pairing, refused)."""
        return PHONE_PAGE.replace("{{APP_NAME}}", APP_NAME).replace("{{BODY}}", body), status

    def phone_guard():
        """Requests from the phone listener (D-026): exact Host, paired device, read-only routes."""
        g.phone = True
        if not phones.listening or request.host != f"{phones.address}:{phones.port}":
            return "Refused.", 403  # stops DNS rebinding and a stopped listener
        if request.path == "/favicon.ico":
            return "", 204
        if request.endpoint in PHONE_OPEN_ENDPOINTS:
            return None
        if request.endpoint == "static_file" and (request.view_args or {}).get("name") in PHONE_OPEN_STATIC:
            return None
        dev = phones.device_for(request.cookies.get(phone.COOKIE))
        if dev is None:
            if request.path.startswith("/api/"):
                return jsonify(error="This phone is not paired."), 403
            return phone_page(
                "<p>This phone is not paired with the laptop.</p>"
                "<p>On the laptop, open Settings, then Phone, and press Pair a phone."
                " Open the link or scan the code with this phone.</p>",
                403,
            )
        phone_write = request.method == "POST" and request.endpoint in PHONE_WRITE_ENDPOINTS
        if phone_write and request.headers.get("X-NLH-Req") != "1":
            return jsonify(error="Refused: missing request header."), 403  # cross-site forms cannot set it
        if not phone_write and (
            request.method not in ("GET", "HEAD") or request.endpoint not in PHONE_ENDPOINTS
        ):
            if request.path.startswith("/api/"):
                return jsonify(error="The phone can only browse and play. Use the laptop for this."), 403
            return phone_page("<p>The phone can only browse and play. Use the laptop for this.</p>", 403)
        g.phone_token = request.cookies.get(phone.COOKIE)
        phones.touch(dev)
        return None

    @app.after_request
    def phone_responses(resp):
        """Phone answers: JSON is scrubbed (no emails or full paths); streams stop on Remove or off."""
        token = g.get("phone_token")
        if not token:
            return resp
        if resp.mimetype == "application/json" and not resp.direct_passthrough:
            data = resp.get_json(silent=True)
            if data is not None:
                resp.set_data(json.dumps(phone_scrub(data)))
        elif resp.direct_passthrough or resp.is_streamed:
            resp.response = _PhoneStream(
                resp.response, lambda: phones.listening and phones.device_for(token) is not None
            )
            resp.direct_passthrough = False
        return resp

    @app.after_request
    def headers(resp):
        resp.headers["Cache-Control"] = "no-store"
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Content-Security-Policy"] = (
            "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:"
        )
        return resp

    def body() -> dict:
        return request.get_json(silent=True) or {}

    def get_account(account_id: int):
        acct = led.account(account_id)
        if not acct:
            abort(404)
        return acct

    def account_view(a) -> dict:
        saved = led.harvests(a.id)
        return {
            "id": a.id,
            "label": a.label,
            "email": a.email,
            "chrome_profile": a.chrome_profile,
            "output_dir": a.output_dir,
            "folder_ok": bool(a.output_dir and Path(a.output_dir).is_dir()),
            # D-023: warn on Windows when the output folder itself is long.
            "long_folder": paths.is_windows() and len(a.output_dir or "") > naming.LONG_FOLDER_WARNING_CHARS,
            "status": a.last_status or "unknown",
            "not_fresh": app.config["KEEPALIVE"].is_not_fresh(a),  # D-045, D-048
            "last_checked": a.last_checked,
            "look": app.config["LOOKOUT"].view(a),  # D-050
            "saved_count": len(saved),
        }

    # ------------------------------------------------------------ page

    def initial_banners() -> str:
        """Banners known before any script runs, so they never push the page down later."""
        out = []
        missing = [k for k, ok in media.tools_available().items() if not ok]
        if missing:
            out.append(
                (
                    "bad",
                    f"Missing {' and '.join(missing)}. Install it (see INSTALL.md), then restart the app.",
                )
            )
        if demo.enabled():
            out.append(
                (
                    "info",
                    "Demo mode: made-up accounts and notebooks. Nothing here touches a real Google account.",
                )
            )
        icon_for = {"bad": "alert", "info": "info"}
        return "".join(
            f'<div class="notice notice-{k}">'
            f'<svg class="icon" aria-hidden="true"><use href="#i-{icon_for[k]}"/></svg>'
            f'<span class="grow">{t}</span></div>'
            for k, t in out
        )

    @app.get("/")
    def index():
        html = (STATIC / "index.html").read_text(encoding="utf-8")
        return (
            html.replace("{{APP_NAME}}", APP_NAME)
            .replace("{{VERSION}}", __version__)
            .replace("{{BANNERS}}", initial_banners())
        )

    @app.get("/static/<path:name>")
    def static_file(name):
        """App files (the page's code, styles, icons and the home-screen manifest)."""
        if name == "manifest.webmanifest":
            return send_from_directory(STATIC, name, mimetype="application/manifest+json")
        return send_from_directory(STATIC, name)

    # ------------------------------------------------------------ state

    @app.get("/api/state")
    def state():
        # The last 20 jobs, and every job still queued or running however long ago it started.
        recent = set(worker.order[-20:]) | {j.id for j in worker.active()}
        current = [worker.jobs[j].view() for j in list(worker.order) if j in recent]
        portable = paths.portable_home() is not None and not os.environ.get("NLH_HOME")
        try:
            notebook_base = adapter.notebooklm_url()
        except Exception:  # library missing or changed: the page hides the link
            notebook_base = ""
        return jsonify(
            notebook_base=notebook_base,
            demo=demo.enabled(),
            interactive=adapter.interactive_available(),
            windows=paths.is_windows(),
            chrome_route=adapter.chrome_route_available(),  # D-047: not on Windows
            window_capable=sys.platform in ("win32", "darwin"),  # D-035: the app window exists here
            portable=portable,
            portable_ack=(paths.app_home() / ".portable-ack").exists(),
            app_name=APP_NAME,
            version=__version__,
            tools=media.tools_available(),
            accounts=[account_view(a) for a in led.accounts()],
            jobs=current,
            role="phone" if g.get("phone") else "laptop",
            app_window=bool(app.config.get("APP_WINDOW")),  # D-035: the page is shown in the app window
            window_note=app.config.get("WINDOW_NOTE", ""),  # D-035: one plain line when it fell back
        )

    @app.post("/api/quit")
    def quit_app():
        """Stop the app (a packaged app has no terminal window to close)."""
        stopper = app.config.get("stop")
        if worker.busy():
            return jsonify(error="A job is still running. Wait for it to finish, then quit."), 400
        phones.stop()  # the phone connection closes at once
        close = app.config.get("close_window")
        if close:
            # Window mode: end the app the way closing the window does; the window's close ends the
            # server and the process. If the window cannot close, stop the server as in a browser.
            def _close_or_stop():
                if not close() and stopper:
                    stopper()

            threading.Timer(0.3, _close_or_stop).start()
            return jsonify(ok=True, window=True)
        if stopper:
            threading.Timer(0.3, stopper).start()
        return jsonify(ok=True, window=False)

    @app.post("/api/focus")
    def focus_window():
        """Bring the app window to the front (a second start asks this; D-035). 409 without a window."""
        focus = app.config.get("focus")
        if not focus:
            return jsonify(error="The app is open in a browser, not in its own window."), 409
        return jsonify(ok=bool(focus()))

    @app.get("/api/trash")
    def trash_list():
        """Folders moved to the trash by failed or refused sign-ins (FINDING-3)."""
        return jsonify(accounts.trash_entries())

    @app.post("/api/trash/clear")
    def trash_clear():
        """Remove the trash folders; the page asks first and sends confirm=true."""
        if body().get("confirm") is not True:
            return jsonify(error="Confirm first."), 400
        return jsonify(ok=True, removed=accounts.clear_trash())

    @app.post("/api/portable-ack")
    def portable_ack():
        """Remember that the user read the portable-mode warning."""
        (paths.app_home() / ".portable-ack").write_text("read\n", encoding="utf-8")
        return jsonify(ok=True)

    @app.get("/api/jobs")
    def active_jobs():
        """Every work job queued or running, plus the finished ones the page names (?ids=a,b)."""
        asked = set((request.args.get("ids") or "").split(","))
        wanted = asked | {j.id for j in worker.active() if j.kind not in SESSION_KINDS}
        return jsonify([worker.jobs[j].view() for j in list(worker.order) if j in wanted])

    @app.get("/api/jobs/<job_id>")
    def job(job_id):
        j = worker.jobs.get(job_id)
        if not j:
            abort(404)
        return jsonify(j.view())

    # ------------------------------------------------------------ accounts

    @app.get("/api/chrome")
    def chrome():
        """Chrome profiles on this computer, read from Local State only (D-030; never logged)."""
        if not adapter.chrome_route_available():
            abort(404)  # D-047
        return jsonify(
            chrome=adapter.chrome_local_state() is not None,
            profiles=[
                {"folder": p.folder, "name": p.name, "email": p.email, "added": added}
                for p, added in accounts.chrome_candidates(led)
            ],
        )

    @app.post("/api/accounts/chrome")
    def add_chrome():
        if not adapter.chrome_route_available():
            abort(404)  # D-047
        folder = str(body().get("folder", ""))[:80]
        if not chrome_tries.allow():
            return jsonify(error="Too many tries. Wait a few minutes, then try again."), 429

        def run(job):
            acct, _ = accounts.add_from_chrome(led, folder)
            job.account_id = acct.id
            job.message = f"Added {acct.label}."

        return jsonify(worker.submit("add", f"Adding {folder}", run).view())

    @app.post("/api/accounts/signin")
    def add_signin():
        label = str(body().get("label", "")).strip()[:80] or None
        if adapter.signin_browser() is None:  # D-029: say so at once, nothing is created
            return jsonify(error=adapter.NO_BROWSER_MESSAGE), 400

        def run(job):
            job.lines.append("A Google window is opening. Sign in there.")
            adapter.set_signin_note(job.lines.append)  # D-034: "Google's page did not load..."
            try:
                acct, _ = accounts.add_interactive(led, label)
            finally:
                adapter.set_signin_note(None)
            job.account_id = acct.id
            job.message = f"Added {acct.label}."

        return jsonify(worker.submit("add", "Adding an account by sign-in", run).view())

    @app.post("/api/accounts/<int:account_id>/check")
    def check(account_id):
        acct = get_account(account_id)

        def run(job):
            st = accounts.check(led, acct)
            job.message = st.message
            if not st.ok:
                job.state = "failed"

        return jsonify(worker.submit("check", f"Checking {acct.label}", run, acct.id).view())

    @app.post("/api/accounts/<int:account_id>/signin")
    def signin(account_id):
        acct = get_account(account_id)
        if accounts.uses_own_signin(acct) and adapter.signin_browser() is None:
            return jsonify(error=adapter.NO_BROWSER_MESSAGE), 400

        def run(job):
            if accounts.uses_own_signin(acct):
                job.lines.append("A Google window is opening. Sign in there.")
            adapter.set_signin_note(job.lines.append)  # D-034: "Google's page did not load..."
            try:
                st = accounts.sign_in_again(led, acct)
            finally:
                adapter.set_signin_note(None)
            job.message = st.message
            if not st.ok:
                job.state = "failed"

        return jsonify(worker.submit("signin", f"Signing in {acct.label}", run, acct.id).view())

    @app.post("/api/accounts/<int:account_id>/label")
    def label(account_id):
        try:
            accounts.set_label(led, get_account(account_id), str(body().get("label", "")))
        except accounts.AccountError as exc:
            return jsonify(error=str(exc)), 400
        return jsonify(ok=True)

    @app.post("/api/accounts/<int:account_id>/output")
    def output(account_id):
        try:
            path = accounts.set_output_dir(led, get_account(account_id), str(body().get("path", "")))
        except accounts.AccountError as exc:
            return jsonify(error=str(exc)), 400
        app_settings.remember_folder(str(path))  # D-033: remembered for one-click picks
        return jsonify(ok=True, path=str(path), also_used_by=folder_users(str(path), account_id))

    def folder_users(path: str, except_id: int | None = None) -> list[str]:
        """Labels of the accounts (other than except_id) whose output folder is this folder."""
        key = app_settings.folder_key(path)
        return [
            a.label
            for a in led.accounts()
            if a.id != except_id and a.output_dir and app_settings.folder_key(a.output_dir) == key
        ]

    @app.get("/api/folders")
    def remembered_folders():
        """Remembered folders (D-033): availability is checked now; missing ones are never created."""
        return jsonify(
            [
                {"path": p, "available": Path(p).is_dir(), "used_by": folder_users(p)}
                for p in app_settings.load()["recent_folders"]
                if isinstance(p, str)
            ]
        )

    @app.post("/api/folders/forget")
    def forget_folder():
        """Forget a remembered folder. Only the list changes; nothing on disk is touched."""
        path = str(body().get("path", ""))
        if not path:
            return jsonify(error="No folder given."), 400
        return jsonify(ok=True, folders=app_settings.forget_folder(path))

    # ------------------------------------------------------------ notebooks

    @app.post("/api/accounts/<int:account_id>/refresh")
    def refresh(account_id):
        acct = get_account(account_id)

        def run(job):
            with adapter.on_rate_limit(lambda: places.PLACES.rate_limited(acct.id)):
                fresh = accounts.with_session(
                    led, acct, lambda: adapter.list_library(acct.profile_name, job.lines.append)
                )
            library[acct.id] = fresh
            cached_at.pop(acct.id, None)
            led.save_listing(acct.id, _dump_listing(fresh))
            led.assign_numbers(fresh)  # D-041: new overviews get their numbers on a fresh read
            n = sum(len(o) for _nb, o in fresh)
            job.message = f"{len(fresh)} notebooks, {n} audio overviews."

        return jsonify(worker.submit("refresh", f"Reading {acct.label}", run, acct.id).view())

    def account_listing(account_id: int):
        """The account's notebook listing (memory, else the cached copy), or None."""
        if account_id not in library:
            saved = led.load_listing(account_id)
            if not saved:
                return None
            library[account_id] = _load_listing(saved[0])
            cached_at[account_id] = saved[1]
        return library[account_id]

    @app.get("/api/accounts/<int:account_id>/library")
    def get_library(account_id):
        get_account(account_id)
        if account_listing(account_id) is None:
            return jsonify(loaded=False, notebooks=[])
        out = []
        for nb, ovs in library[account_id]:
            items = []
            for ov in ovs:
                row = led.harvest(ov.artifact_id)
                items.append(
                    {
                        "artifact_id": ov.artifact_id,
                        "title": ov.title,
                        "created_at": ov.created_at,
                        "status": harvest.overview_status(led, ov),
                        "saved_path": row.saved_path if row else None,
                    }
                )
            out.append({"id": nb.id, "title": nb.title, "created_at": nb.created_at, "overviews": items})
        return jsonify(loaded=True, cached_at=cached_at.get(account_id), notebooks=out)

    @app.post("/api/accounts/<int:account_id>/harvest")
    def do_harvest(account_id):
        acct = get_account(account_id)
        data = body()
        if not acct.output_dir or not Path(acct.output_dir).is_dir():
            return jsonify(error="Choose an output folder first."), 400
        if account_id not in library:
            return jsonify(error="Refresh the notebook list first."), 400
        all_ovs = [ov for _nb, ovs in library[account_id] for ov in ovs]
        wanted = set(data.get("artifact_ids") or [])
        redo = set(data.get("redownload") or [])
        if data.get("all_new"):
            # Other people's notebooks are never harvested in bulk unless asked (P2-B).
            include_shared = data.get("include_shared") is True
            chosen = [
                ov
                for ov in all_ovs
                if harvest.overview_status(led, ov) == harvest.NEW and (include_shared or not ov.shared)
            ]
        else:
            chosen = [ov for ov in all_ovs if ov.artifact_id in wanted | redo]
        if not chosen:
            return jsonify(error="Nothing to harvest."), 400
        jobs, err = start_harvest([(account_id, ov.artifact_id) for ov in chosen], redo)
        if not jobs:
            return jsonify(error=err), 400
        return jsonify(jobs[0].view())

    @app.post("/api/accounts/<int:account_id>/scan")
    def scan(account_id):
        acct = get_account(account_id)
        if not acct.output_dir or not Path(acct.output_dir).is_dir():
            return jsonify(error="Choose an output folder first."), 400

        def run(job):
            if account_id not in library:
                saved = led.load_listing(account_id)
                if saved:
                    library[account_id] = _load_listing(saved[0])
                else:
                    job.lines.append("Reading notebooks first")
                    library[account_id] = accounts.with_session(
                        led, acct, lambda: adapter.list_library(acct.profile_name, job.lines.append)
                    )
                    led.save_listing(account_id, _dump_listing(library[account_id]))
                    led.assign_numbers(library[account_id])
            known = {ov.artifact_id: ov for _nb, ovs in library[account_id] for ov in ovs}
            r = harvest.scan_folder(led, acct, Path(acct.output_dir), known, job.lines.append)
            job.message = (
                f"Found {r.added} new and {r.relinked} moved files from this account; "
                f"{r.already} already known; {r.ignored} other files left alone."
            )

        return jsonify(worker.submit("scan", f"Scanning folder for {acct.label}", run, acct.id).view())

    # ------------------------------------------------------------ whole library (U1)

    def ensure_listing(account_id: int) -> bool:
        """Load an account's cached listing into memory; False if it was never refreshed."""
        if account_id in library:
            return True
        saved = led.load_listing(account_id)
        if not saved:
            return False
        library[account_id] = _load_listing(saved[0])
        cached_at[account_id] = saved[1]
        return True

    @app.get("/api/library")
    def whole_library():
        """One flat row per overview across all accounts (client-side search and filters)."""
        accts = led.accounts()
        harvested = {h.artifact_id: h for h in led.harvests()}
        attempts = led.last_attempts()
        positions = led.positions()  # resume playback (P2-J): valid, non-zero positions only
        nums = led.numbers()  # overview numbering (D-041)
        rows, never = [], []
        for a in accts:
            if not ensure_listing(a.id):
                never.append(a.id)
                continue
            for nb, ovs in library[a.id]:
                multi = len(ovs) > 1
                for ov in ovs:
                    h = harvested.get(ov.artifact_id)
                    status = _row_status(ov, h, a, attempts.get(ov.artifact_id))
                    rows.append(
                        {
                            "account_id": a.id,
                            "notebook_id": nb.id,
                            "notebook": nb.title,
                            "role": nb.role,
                            "shared": nb.shared,
                            "artifact_id": ov.artifact_id,
                            "title": ov.title,
                            "created_at": ov.created_at,
                            "status": status,
                            "multi": multi,
                            "harvest_id": h.id if h else None,
                            "saved_path": h.saved_path if h else None,
                            "file_name": Path(h.saved_path).name if h else None,
                            "saved_at": h.saved_at if h else None,
                            "size_bytes": h.size_bytes if h else None,
                            "duration_s": h.duration_s if h else None,
                            "position_s": positions.get(h.id, 0.0) if h else 0.0,
                            "number": (nums.get(ov.artifact_id) or {}).get("number"),
                            "number_guessed": bool((nums.get(ov.artifact_id) or {}).get("guessed")),
                            "origin": h.origin if h else None,
                            "clash": bool(h and _CLASH.search(Path(h.saved_path).stem)),
                            "last_error": (attempts.get(ov.artifact_id) or {}).get("message")
                            if status == "failed"
                            else None,
                        }
                    )
        return jsonify(
            accounts=[account_view(a) for a in accts],
            never_refreshed=never,
            listed_at={str(k): v for k, v in cached_at.items()},
            rows=rows,
        )

    def start_harvest(items: list[tuple[int, str]], redo: set[str]) -> tuple[list[Job], str]:
        """Start one job per account for the given (account id, artifact id) pairs (D-049).

        Returns the jobs, and in plain words what was not started ("" when everything was). With no
        job at all, the words say why.
        """
        by_account: dict[int, list] = {}
        problems = []
        skipped_count = 0
        for account_id, artifact_id in items:
            acct = led.account(account_id)
            if not acct or not ensure_listing(account_id):
                problems.append("an account was not found or never refreshed")
                continue
            if not acct.output_dir or not Path(acct.output_dir).is_dir():
                problems.append(f"{acct.label} has no reachable output folder")
                skipped_count += 1
                continue
            ov = next(
                (o for _nb, ovs in library[account_id] for o in ovs if o.artifact_id == artifact_id), None
            )
            if ov:
                by_account.setdefault(account_id, []).append(ov)
        why = "; ".join(sorted(set(problems)))
        if not by_account:
            return [], "Nothing to harvest." + (f" ({why})" if why else "")
        left_out = f"Not started: {skipped_count} ({why})." if skipped_count else ""
        jobs = [
            # The note about what was left out goes with the first job's result, once.
            start_account_harvest(led.account(account_id), ovs, redo, left_out if n == 0 else "")
            for n, (account_id, ovs) in enumerate(by_account.items())
        ]
        return jobs, left_out

    def start_account_harvest(acct, ovs: list, redo: set[str], left_out: str) -> Job:
        """Queue one account's harvest in that account's lane."""

        def run(job):
            job.total = len(ovs)
            job.items = {
                ov.artifact_id: {
                    "title": ov.title,
                    "step": "Waiting",
                    "outcome": None,
                    "pct": 0.0,
                    "account_id": acct.id,
                    "redo": ov.artifact_id in redo,
                }
                for ov in ovs
            }

            def on_item(i, n, ov, msg, pct=None):
                item = job.items[ov.artifact_id]
                item["step"], item["pct"] = msg, pct
                total_pct = sum((it["pct"] or 0) for it in job.items.values())
                job.pct = min(1.0, total_pct / max(1, job.total))
                job.current = ov.artifact_id
                if not msg.startswith(("Downloading ", "Converting to MP3 ")):
                    job.lines.append(f"[{i + 1}/{job.total}] {ov.title}: {msg}")

            def on_done(r):
                # Count an item as done the moment it finishes, so "N of M done" moves during the job.
                job.items[r.artifact_id].update(outcome=r.outcome, step=r.message, pct=1.0)

            def download(profile, ov, dest):
                with adapter.on_rate_limit(lambda: places.PLACES.rate_limited(acct.id)):
                    return accounts.with_session(
                        led, acct, lambda: adapter.download_overview(profile, ov, dest)
                    )

            results = harvest.harvest_many(
                led,
                acct,
                ovs,
                Path(acct.output_dir),
                redownload_ids=redo,
                downloader=download,
                on_item=on_item,
                on_done=on_done,
                cancel=job.cancel,
                template=app_settings.load().get("naming_template"),
            )
            for r in results:
                on_done(r)
            job.pct, job.current = 1.0, None
            counts = {k: sum(r.outcome == k for r in results) for k in ("saved", "failed", "cancelled")}
            skipped = len(results) - sum(counts.values())
            job.message = (
                f"Saved {counts['saved']}, skipped {skipped}, failed {counts['failed']}"
                + (f", cancelled {counts['cancelled']}" if counts["cancelled"] else "")
                + "."
                + (f" {left_out}" if left_out else "")
            )
            if job.cancel.is_set():
                job.state = "cancelled"
            elif counts["failed"]:
                job.state = "failed"

        return worker.submit("harvest", f"Harvesting {len(ovs)} for {acct.label}", run, acct.id)

    @app.post("/api/harvest")
    def harvest_items():
        """Harvest exactly the listed items (the page sends its filtered selection): one job per account."""
        data = body()
        items = []
        for it in data.get("items") or []:
            try:
                items.append((int(it["account_id"]), str(it["artifact_id"])))
            except (KeyError, TypeError, ValueError):
                return jsonify(error="An item in the request is not valid."), 400
        jobs, err = start_harvest(items, {str(a) for a in data.get("redownload") or []})
        if not jobs:
            return jsonify(error=err), 400
        return jsonify(jobs=[j.view() for j in jobs], not_started=err)

    @app.post("/api/jobs/<job_id>/cancel")
    def cancel_job(job_id):
        """Ask a job to stop after its current safe step (FLAG-P2)."""
        j = worker.jobs.get(job_id)
        if not j:
            abort(404)
        j.cancel.set()
        return jsonify(j.view())

    @app.post("/api/naming/preview")
    def naming_preview():
        """Live preview of a naming template with a sample title (Settings)."""
        template = str(body().get("template") or naming.DEFAULT_TEMPLATE)
        try:
            template = app_settings.validate_template(template)
        except app_settings.SettingsError as exc:
            return jsonify(error=str(exc)), 400
        sample = {
            "notebook": "Garden Planning: Spring/Summer",
            "title": "Why Raised Beds Warm Up Faster?",
            "date": "2026-11-14",
            "account": "Work account",
            "number": 7,
        }
        folder, stem = naming.render_template(template, **sample)
        return jsonify(path=(f"{folder}/" if folder else "") + stem + ".mp3", sample=sample)

    @app.get("/api/diagnostics")
    def diagnostics():
        """Facts for a support message: versions and paths, redacted, no account details."""
        import platform

        from nlh.log import redact

        try:
            from importlib.metadata import version as pkg_version

            lib_version = pkg_version("notebooklm-py")
        except Exception:
            lib_version = "unknown"
        statuses = ", ".join(sorted({a.last_status or "unknown" for a in led.accounts()}))
        lines = [
            f"{APP_NAME} {__version__}",
            f"System: {platform.system()} {platform.release()} ({platform.machine()})",
            f"Python: {platform.python_version()}",
            f"notebooklm-py: {lib_version}",
            f"ffmpeg found: {media.tools_available()}",
            f"Packaged app: {bool(getattr(sys, 'frozen', False))}",
            f"Demo mode: {demo.enabled()}",
            f"App home: {paths.app_home()}",
            f"Log file: {paths.log_dir() / 'nlh.log'}",
            f"Accounts: {len(led.accounts())} (status: {statuses})",
            f"Saved files in ledger: {len(led.harvests())}",
            f"Ledger schema: {led.conn.execute('PRAGMA user_version').fetchone()[0]}",
            f"Resume playback: {'on' if led.positions_ok else 'off (the copy before the upgrade failed)'}",
        ]
        ka = app.config["KEEPALIVE"]
        lines.append(f"Background sign-in refresh: {ka.summary()}")
        lines.append(f"Sign-in checks: {app.config['LOOKOUT'].summary()}")
        for s in ka.status() if ka.enabled() else []:
            lines.append(
                f"  account {s['id']}: {s['state']}"
            )  # ids only: diagnostics carry no account details
        ns = led.number_stats()
        if ns["available"]:
            lines.append(
                f"Overview numbers: {ns['numbered']} in {ns['notebooks']} notebooks "
                f"(order guessed inside a batch: {ns['guessed']}; "
                f"found late, out of order: {ns['out_of_order']})"
            )
        else:
            lines.append("Overview numbers: off (the copy before the upgrade failed)")
        if led.backup_path().exists():
            lines.append(
                f"Ledger copy from before the v5 upgrade: {led.backup_path()} "
                "(safe to delete by hand once you are happy with this version)"
            )
        if led.backup_v6_path().exists():
            lines.append(
                f"Ledger copy from before the v6 upgrade: {led.backup_v6_path()} "
                "(safe to delete by hand once you are happy with this version)"
            )
        return jsonify(text=redact("\n".join(lines)))

    @app.get("/api/item/<path:artifact_id>")
    def item_details(artifact_id):
        """Everything known about one overview for the details drawer (tags read from the file)."""
        h = led.harvest(artifact_id)
        attempts = led.conn.execute(
            "SELECT started_at, outcome, message, download_s FROM attempts WHERE artifact_id = ? "
            "ORDER BY id DESC LIMIT 10",
            (artifact_id,),
        ).fetchall()
        out = {"artifact_id": artifact_id, "attempts": [dict(r) for r in attempts], "saved": None}
        out["number"] = led.numbers().get(artifact_id)  # D-041: number, guessed, out_of_order
        if h:
            out["saved"] = history_row(h, {a.id: a for a in led.accounts()})
            if h.file_present:
                try:
                    out["tags"] = media.probe(Path(h.saved_path)).tags
                except media.MediaError:
                    out["tags"] = {}
        return jsonify(out)

    # ------------------------------------------------------------ settings and views

    @app.get("/api/signins")
    def signins():
        """How each sign-in is (D-050), and which are not being kept fresh (D-045, D-048); ids only."""
        return jsonify(not_fresh=app.config["KEEPALIVE"].not_fresh(), **app.config["LOOKOUT"].status())

    @app.post("/api/signins/look")
    def look_at_signins():
        """The window came to the front: check the sign-ins that were not checked for a while (D-050)."""
        app.config["LOOKOUT"].front()
        return signins()

    @app.get("/api/settings")
    def get_settings():
        return jsonify(app_settings.load())

    @app.post("/api/settings")
    def put_settings():
        """Save settings from the page. Phone listening is changed only through /api/phone/enable."""
        data = body()
        if isinstance(data, dict) and set(data) & app_settings.SERVER_ONLY:
            return jsonify(error="Use Settings, Phone to change phone listening."), 400
        try:
            saved = app_settings.save(data)
        except app_settings.SettingsError as exc:
            return jsonify(error=str(exc)), 400
        if "signin_refresh" in data:  # D-048: takes effect at once
            app.config["KEEPALIVE"].switch(saved["signin_refresh"])
        if "signin_check" in data:  # D-050: takes effect at once
            app.config["LOOKOUT"].switch(saved["signin_check"])
        if data.get("default_output"):  # the Suggested folder is remembered too (D-033)
            saved = {**saved, "recent_folders": app_settings.remember_folder(data["default_output"])}
        return jsonify(saved)

    # ------------------------------------------------------------ history and folders

    @app.get("/api/history")
    def history():
        account_id = request.args.get("account", type=int)
        labels = {a.id: a.label for a in led.accounts()}
        outputs = {a.id: a.output_dir for a in led.accounts()}
        return jsonify(
            [
                {
                    "account": labels.get(h.account_id, "?"),
                    "title": h.overview_title,
                    "notebook": h.notebook_title,
                    "saved_at": h.saved_at,
                    "path": h.saved_path,
                    "folder": str(Path(h.saved_path).parent),
                    "duration_s": h.duration_s,
                    "size_bytes": h.size_bytes,
                    "present": h.file_present,
                    "reachable": h.file_present
                    or harvest.folder_reachable(h.saved_path, outputs.get(h.account_id)),
                }
                for h in led.harvests(account_id)
            ]
        )

    # ------------------------------------------------------------ history pages, export, stats, player (U2)

    def history_filters() -> dict:
        """History filters from the query string (all bound as SQL parameters later)."""
        a = request.args
        f = {
            "accounts": [int(x) for x in a.get("accounts", "").split(",") if x.strip().isdigit()],
            "notebooks": [x for x in a.getlist("notebook") if x],
            "q": a.get("q", "")[:200],
        }
        for key in ("saved_from", "saved_to"):
            v = a.get(key, "")
            if re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
                f[key] = v
        for key in ("size_min", "size_max", "length_min", "length_max"):
            try:
                if a.get(key, "") != "":
                    f[key] = float(a[key])
            except ValueError:
                pass
        return f

    def playable(h, acct) -> tuple[bool, str]:
        """May the player stream this row? Only a ledger path inside the account's output folder."""
        if not acct or not acct.output_dir:
            return False, "No output folder is set for this account."
        try:
            path = Path(h.saved_path).resolve(strict=True)
            out = Path(acct.output_dir).resolve(strict=True)
        except (OSError, RuntimeError):
            return False, "The file is not there."
        if path.suffix.lower() != ".mp3" or not path.is_file():
            return False, "Only saved MP3 files can be played."
        if not path.is_relative_to(out):
            return False, "This file is outside the account's current output folder. Use Show in folder."
        return True, ""

    def notebook_roles() -> dict[str, str]:
        """Notebook id to role, from every account's cached listing (the ledger keeps no role)."""
        roles: dict[str, str] = {}
        for a in led.accounts():
            if ensure_listing(a.id):
                for nb, _ovs in library[a.id]:
                    roles[nb.id] = nb.role
        return roles

    def history_row(h, accts: dict, roles: dict | None = None, nums: dict | None = None) -> dict:
        acct = accts.get(h.account_id)
        role = (roles or {}).get(h.notebook_id, "unknown")
        num = (nums if nums is not None else led.numbers()).get(h.artifact_id) or {}
        present = h.file_present
        ok, why = playable(h, acct) if present else (False, "")
        return {
            "id": h.id,
            "account_id": h.account_id,
            "account": acct.label if acct else "?",
            "title": h.overview_title,
            "notebook": h.notebook_title,
            "notebook_id": h.notebook_id,
            "role": role,
            "shared": role in adapter.SHARED_ROLES,
            "artifact_id": h.artifact_id,
            "created_at": h.created_at,
            "saved_at": h.saved_at,
            "path": h.saved_path,
            "file_name": Path(h.saved_path).name,
            "folder": str(Path(h.saved_path).parent),
            "duration_s": h.duration_s,
            "size_bytes": h.size_bytes,
            "origin": h.origin,
            "present": present,
            "reachable": present or harvest.folder_reachable(h.saved_path, acct.output_dir if acct else None),
            "playable": ok,
            "play_reason": why,
            "sha256": h.sha256,
            "position_s": led.position(h) if present else 0.0,  # resume playback (P2-J)
            "number": num.get("number"),  # overview numbering (D-041)
            "number_guessed": bool(num.get("guessed")),
        }

    @app.get("/api/history/page")
    def history_page():
        """One page of history, filtered and sorted by the server (pagination ruling 2)."""
        accts = {a.id: a for a in led.accounts()}
        sort = request.args.get("sort", "saved_desc")
        page = request.args.get("page", 1, type=int)
        size = request.args.get("size", 50, type=int)
        if size not in app_settings.PAGE_SIZES:
            size = 50
        roles = notebook_roles()
        f = history_filters()
        shared_ids = sorted(k for k, v in roles.items() if v in adapter.SHARED_ROLES)
        counts = {
            "owner": led.history_count({**f, "shared_ids": shared_ids, "shared": "no"}),
            "shared": led.history_count({**f, "shared_ids": shared_ids, "shared": "yes"}),
        }
        if request.args.get("shared") in ("yes", "no"):
            f.update(shared_ids=shared_ids, shared=request.args["shared"])
        rows, total = led.history_page(f, sort, page, size)
        nums = led.numbers()
        return jsonify(
            total=total,
            page=page,
            size=size,
            shared_counts=counts,
            rows=[history_row(h, accts, roles, nums) for h in rows],
        )

    @app.get("/api/history/notebooks")
    def history_notebooks():
        """Notebook names in the ledger with counts (for the history filter picker)."""
        counts: dict[str, int] = {}
        for h in led.harvests():
            counts[h.notebook_title] = counts.get(h.notebook_title, 0) + 1
        return jsonify(
            sorted(
                ({"name": k, "count": v} for k, v in counts.items()), key=lambda x: (-x["count"], x["name"])
            )
        )

    EXPORT_COLUMNS = [
        "id",
        "account_id",
        "notebook_id",
        "artifact_id",
        "overview_title",
        "notebook_title",
        "created_at",
        "saved_path",
        "size_bytes",
        "duration_s",
        "sha256",
        "saved_at",
        "origin",
    ]

    @app.get("/api/export.<fmt>")
    def export(fmt):
        """The whole filtered ledger as CSV or JSON: ledger columns only, never session data."""
        rows = led.history_all(history_filters(), request.args.get("sort", "saved_desc"))
        records = []
        for h in rows:
            full = dataclasses.asdict(h)
            records.append({c: full[c] for c in EXPORT_COLUMNS})
        stamp = time.strftime("%Y%m%d-%H%M%S")
        if fmt == "json":
            body_text = json.dumps(records, ensure_ascii=False, indent=2)
            mime = "application/json"
        elif fmt == "csv":
            import csv
            import io

            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=EXPORT_COLUMNS)
            w.writeheader()
            w.writerows(records)
            # The byte-order mark makes Excel on Windows read the file as UTF-8; without it,
            # accented and emoji titles show as garbage. Other spreadsheet apps ignore it.
            body_text = "\ufeff" + buf.getvalue()
            mime = "text/csv"
        else:
            abort(404)
        return Response(
            body_text,
            mimetype=mime,
            headers={"Content-Disposition": f'attachment; filename="notebooklm-harvest-{stamp}.{fmt}"'},
        )

    @app.get("/api/stats")
    def stats():
        """Totals and breakdowns over the whole filtered ledger, plus attempt statistics."""
        f = history_filters()
        rows = led.history_all(f)
        accts = {a.id: a.label for a in led.accounts()}
        by_account: dict[str, dict] = {}
        by_notebook: dict[str, dict] = {}
        by_month: dict[str, dict] = {}
        for h in rows:
            for bucket, key in (
                (by_account, accts.get(h.account_id, "?")),
                (by_notebook, h.notebook_title),
                (by_month, (h.saved_at or "")[:7]),
            ):
                b = bucket.setdefault(key, {"files": 0, "hours": 0.0, "bytes": 0})
                b["files"] += 1
                b["hours"] += (h.duration_s or 0) / 3600
                b["bytes"] += h.size_bytes or 0
        att = led.attempt_stats(f.get("accounts") or None)
        done = att["saved"] + att["failed"]
        return jsonify(
            totals={
                "files": len(rows),
                "hours": round(sum((h.duration_s or 0) for h in rows) / 3600, 2),
                "bytes": sum(h.size_bytes or 0 for h in rows),
            },
            by_account=sorted(({"name": k, **v} for k, v in by_account.items()), key=lambda x: -x["files"]),
            by_notebook=sorted(({"name": k, **v} for k, v in by_notebook.items()), key=lambda x: -x["files"])[
                :10
            ],
            by_month=sorted(({"name": k, **v} for k, v in by_month.items()), key=lambda x: x["name"]),
            success_rate=round(att["saved"] / done, 4) if done else None,
            attempts={"saved": att["saved"], "failed": att["failed"]},
            avg_download_s=round(att["avg_download_s"], 1) if att["avg_download_s"] else None,
        )

    @app.get("/api/play/<int:harvest_id>")
    def play(harvest_id):
        """Stream a saved MP3 (HTTP Range supported). No path ever comes from the page."""
        h = led.harvest_by_id(harvest_id)
        if not h:
            abort(404)
        ok, why = playable(h, led.account(h.account_id))
        if not ok:
            return jsonify(error=why or "That file cannot be played."), 403
        resp = send_file(Path(h.saved_path).resolve(), mimetype="audio/mpeg", conditional=True, max_age=0)
        resp.headers["Cache-Control"] = "no-store"
        return resp

    # ------------------------------------------------------------ resume playback (P2-J, D-037)

    position_writes: dict[tuple[int, bool], float] = {}  # (harvest id, final) -> last accepted write
    saved_final = threading.Event()  # set when the page's last save before close arrives
    playing = {"until": 0.0}  # the laptop page reported playing until this time (monotonic)
    app.config["position_saved"] = saved_final
    app.config["laptop_playing"] = lambda: time.monotonic() < playing["until"]

    @app.get("/api/position/<int:harvest_id>")
    def get_position(harvest_id):
        """Where the listener left this file (0 = start). Stale positions read as 0."""
        h = led.harvest_by_id(harvest_id)
        if not h:
            abort(404)
        return jsonify(position_s=led.position(h) if h.file_present else 0.0, available=led.positions_ok)

    @app.post("/api/position/<int:harvest_id>")
    def save_position(harvest_id):
        """Save the listening position: one number, kept apart from files, tags and harvest rows."""
        h = led.harvest_by_id(harvest_id)
        if not h:
            abort(404)
        data = request.get_json(silent=True)
        data = data if isinstance(data, dict) else {}
        pos = data.get("position_s")
        final = data.get("final") is True
        is_number = isinstance(pos, (int, float)) and not isinstance(pos, bool)
        if not is_number or not math.isfinite(pos) or pos < 0 or pos > float(h.duration_s) + 1:
            return jsonify(error="That position is not valid for this file."), 400
        if final:
            saved_final.set()  # the window may close now; the save below still happens
        if not g.get("phone"):
            playing["until"] = time.monotonic() + 12 if data.get("playing") is True else 0.0
        if not led.positions_ok:
            return jsonify(saved=False, reason="unavailable")
        ok, _why = playable(h, led.account(h.account_id)) if h.file_present else (False, "")
        if not ok:
            return jsonify(saved=False, reason="not playable")
        key = (h.id, final)
        last = position_writes.get(key, 0.0)
        now_m = time.monotonic()
        if (
            now_m - last < 1.0
        ):  # at most one accepted write per second per file, so a stuck page cannot hammer the ledger
            return jsonify(saved=False, reason="too soon")
        position_writes[key] = now_m
        kept = led.set_position(h, float(pos), "phone" if g.get("phone") else "laptop")
        return jsonify(saved=True, position_s=kept)

    @app.post("/api/history/<int:harvest_id>/redownload")
    def redownload(harvest_id):
        """Download a missing file again: only when its folder is reachable (FINDING-1)."""
        h = led.harvest_by_id(harvest_id)
        if not h:
            abort(404)
        acct = led.account(h.account_id)
        if h.file_present:
            return jsonify(error="The file is already there."), 400
        if not harvest.folder_reachable(h.saved_path, acct.output_dir if acct else None):
            return jsonify(
                error="The folder that holds this file is not reachable. Plug in the drive first."
            ), 400
        jobs, err = start_harvest([(h.account_id, h.artifact_id)], {h.artifact_id})
        if not jobs:
            return jsonify(error=err), 400
        return jsonify(jobs[0].view())

    def allowed_folders() -> set[str]:
        """Folders the page may open: account output folders and folders of saved files."""
        out = {a.output_dir for a in led.accounts() if a.output_dir}
        out |= {str(Path(h.saved_path).parent) for h in led.harvests()}
        return out

    @app.post("/api/open")
    def open_folder():
        path = str(body().get("path", ""))
        if path not in allowed_folders() or not Path(path).is_dir():
            return jsonify(error="That folder cannot be opened."), 400
        open_in_file_manager(Path(path))
        return jsonify(ok=True)

    @app.get("/api/browse")
    def browse():
        raw = request.args.get("path") or ""
        if not raw:
            if sys.platform == "win32":
                drives = [f"{d}:\\" for d in string.ascii_uppercase if Path(f"{d}:\\").exists()]
                return jsonify(path="", parent=None, dirs=drives, home=str(Path.home()))
            raw = str(Path.home())
        p = Path(raw).expanduser()
        if not p.is_dir():
            return jsonify(error="That folder does not exist."), 400
        try:
            dirs = sorted(
                (str(c) for c in p.iterdir() if c.is_dir() and not c.name.startswith(".")),
                key=str.lower,
            )
        except PermissionError:
            dirs = []
        parent = str(p.parent) if p.parent != p else ("" if sys.platform == "win32" else None)
        # D-033: which other accounts already save here (only when the picker is for an account).
        account = request.args.get("account", type=int)
        used_by = folder_users(str(p), account) if account else []
        return jsonify(path=str(p), parent=parent, dirs=dirs, home=str(Path.home()), used_by=used_by)

    @app.post("/api/mkdir")
    def make_folder():
        """Create a new folder inside the folder being browsed (folder picker)."""
        data = body()
        parent = Path(str(data.get("parent", ""))).expanduser()
        name = str(data.get("name", "")).strip()
        if not parent.is_dir():
            return jsonify(error="Open a folder first, then make the new folder inside it."), 400
        if not name or name in (".", "..") or naming.safe_stem(name) != name:
            return jsonify(error='Use a folder name without / \\ : * ? " < > | characters.'), 400
        target = parent / name
        if target.exists():
            return jsonify(error="A folder with that name already exists here."), 400
        try:
            target.mkdir()
        except OSError:
            return jsonify(error="Could not make the folder here."), 400
        log.info("made folder %s", target)
        return jsonify(ok=True, path=str(target))

    app.config["worker"] = worker
    app.config["library"] = library
    studio_routes.register(app, led, worker, get_account, body, account_listing)
    register_phone_routes(app, phones, phone_page)
    return app


def register_phone_routes(app, phones, phone_page) -> None:
    """Laptop-side phone settings (refused to phones by the guard) and the phone's pairing page."""
    import html as _html

    def phone_view() -> dict:
        """The laptop's Phone card state."""
        s = app_settings.load()
        return {
            "enabled": s["phone_enabled"],
            "stopped_reason": phones.stopped_reason,
            "listening": phones.listening,
            "url": phones.url(),
            "address": phone.lan_address(),
            "devices": phones.list_devices(),
            "code_left_s": phones.code_left_s(),
        }

    @app.get("/api/phone")
    def phone_state():
        """Laptop only: listening state, address, paired phones."""
        return jsonify(phone_view())

    @app.post("/api/phone/enable")
    def phone_enable():
        """Laptop only: turn phone listening on or off (takes effect at once)."""
        on = (request.get_json(silent=True) or {}).get("on") is True
        if on:
            port = app_settings.load()["phone_port"] or 0
            err = phones.start(app, port)
            if err:
                return jsonify(error=err, **phone_view()), 409
            app_settings.save(
                {"phone_enabled": True, "phone_port": phones.port, "phone_address": phones.address}
            )
        else:
            phones.stop()
            app_settings.save({"phone_enabled": False})
        return jsonify(phone_view())

    @app.post("/api/phone/pair")
    def phone_new_code():
        """Laptop only: a new single-use pairing link and its QR code."""
        if not phones.listening:
            return jsonify(error="Turn on phone listening first."), 409
        code, ttl = phones.new_code()
        link = f"{phones.url()}/pair/{code}"
        return jsonify(link=link, qr_svg=phone.qr_svg(link), expires_s=ttl, **phone_view())

    @app.post("/api/phone/devices/<device_id>/revoke")
    def phone_revoke(device_id):
        """Laptop only: remove a paired phone; its next request and any stream stop."""
        if not phones.revoke(device_id):
            abort(404)
        return jsonify(phone_view())

    def pair_form(code: str, note: str = "") -> str:
        """The phone's "name this phone" form."""
        return (
            "<p>Pair this phone with the laptop so you can browse and play your saved overviews here.</p>"
            + (f'<p class="error">{_html.escape(note)}</p>' if note else "")
            + f'<form method="post" action="/pair/{_html.escape(code)}" class="pair-form">'
            '<label class="field">Name for this phone<input class="input" name="name" maxlength="40" '
            'value="My phone" autocomplete="off"></label>'
            '<button class="btn btn-primary" type="submit">Pair this phone</button></form>'
            '<p class="hint">Works only while the laptop is on and the app is running, on the same Wi-Fi. '
            "The connection is plain HTTP on your home network.</p>"
        )

    expired = (
        "<p>This pairing link has expired or was already used.</p>"
        "<p>On the laptop, press Pair a phone again for a new link.</p>"
    )

    @app.get("/pair/<code>")
    def phone_pair_page(code):
        if not request.environ.get(phone.ENV_MARK):
            abort(404)  # pairing happens only through the phone connection
        if not phones.allow_attempt(request.remote_addr or "?"):
            return phone_page("<p>Too many tries. Wait a minute, then try again.</p>", 429)
        if not phones.code_valid(code):
            phones.note_failure(request.remote_addr or "?")
            return phone_page(expired, 410)
        return phone_page(pair_form(code))

    @app.post("/pair/<code>")
    def phone_pair_post(code):
        if not request.environ.get(phone.ENV_MARK):
            abort(404)
        if not phones.allow_attempt(request.remote_addr or "?"):
            return phone_page("<p>Too many tries. Wait a minute, then try again.</p>", 429)
        token = phones.pair(code, request.form.get("name", ""))
        if token is None:
            phones.note_failure(request.remote_addr or "?")
            return phone_page(expired, 410)
        resp = redirect("/", code=303)
        # Lax, not Strict: a home-screen shortcut or a link from another app opens the page as a
        # navigation from outside, and Strict cookies are not sent then (the phone would look unpaired).
        # Phone requests are read-only GETs and refused otherwise, so Lax opens nothing more.
        resp.set_cookie(phone.COOKIE, token, max_age=400 * 86400, httponly=True, samesite="Lax", path="/")
        return resp


_CLASH = re.compile(r" \(\d+\)$")


def _row_status(ov, h, acct, attempt: dict | None) -> str:
    """Status of one overview for the library view (U1): saved file, gaps, failures."""
    if not ov.completed:
        return harvest.IN_PROGRESS
    if h is None:
        return "failed" if attempt and attempt.get("outcome") == "failed" else harvest.NEW
    if Path(h.saved_path).exists():
        return harvest.SAVED
    return harvest.MISSING if harvest.folder_reachable(h.saved_path, acct.output_dir) else harvest.UNREACHABLE


def _dump_listing(lib) -> str:
    """Serialize a listing (titles and ids only, no secrets) for the cache."""
    return json.dumps(
        [{"nb": dataclasses.asdict(nb), "ovs": [dataclasses.asdict(o) for o in ovs]} for nb, ovs in lib]
    )


def _load_listing(text: str):
    """Rebuild a cached listing into adapter types."""
    return [
        (adapter.Notebook(**row["nb"]), [adapter.AudioOverview(**o) for o in row["ovs"]])
        for row in json.loads(text)
    ]


def open_in_file_manager(path: Path) -> None:
    """Show a folder in Finder or Explorer."""
    if sys.platform == "win32":
        os.startfile(str(path))  # noqa: S606
    elif sys.platform == "darwin":
        procs.run(["open", str(path)], check=False)
    else:
        procs.run(["xdg-open", str(path)], check=False)


def _free_port() -> int:
    """Ask the OS for a free local port."""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_free(port: int) -> bool:
    """True if nothing is listening on this local port."""
    with socket.socket() as s:
        try:
            s.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def _server_settings() -> tuple[int, str]:
    """Port and page key, kept in the app home (owner-only) so open tabs survive a restart."""
    settings = paths.app_home() / "server.json"
    data = {}
    if settings.exists():
        try:
            data = json.loads(settings.read_text(encoding="utf-8"))
        except ValueError:
            data = {}
    token = data.get("token") or secrets.token_urlsafe(24)
    port = int(os.environ.get("NLH_PORT") or data.get("port") or _free_port())
    if not _port_free(port):
        port = _free_port()
    settings.write_text(json.dumps({"port": port, "token": token}), encoding="utf-8")
    if sys.platform != "win32":
        os.chmod(settings, 0o600)
    return port, token


def _say(message: str) -> None:
    """Print to the launcher window if there is one (a double-clicked app has none)."""
    if sys.stdout is not None:
        try:
            print(message, flush=True)
        except OSError:
            pass


def _running_url() -> str | None:
    """Address of an app instance that is already running for this app home, if any."""
    import urllib.request

    settings = paths.app_home() / "server.json"
    if not settings.exists():
        return None
    try:
        cfg = json.loads(settings.read_text(encoding="utf-8"))
        req = urllib.request.Request(
            f"http://127.0.0.1:{cfg['port']}/api/state", headers={"X-NLH-Token": cfg["token"]}
        )
        with urllib.request.urlopen(req, timeout=2) as resp:
            if resp.status == 200:
                return f"http://127.0.0.1:{cfg['port']}/?t={cfg['token']}"
    except (OSError, ValueError, KeyError):
        return None
    return None


def quiet_request_log() -> None:
    """Stop the web server library writing one line per request to stderr.

    Those lines carry the page address with its key (?t=...), so they must not be
    printed; and when stderr is a pipe nobody reads (a Windows pipe holds about 4 KB)
    the server blocks once it fills. Warnings and errors still go through.
    """
    logging.getLogger("werkzeug").setLevel(logging.WARNING)


def serve(open_browser: bool = True) -> int:
    """Start the local server and show it: in the app window (D-035) or the default browser.

    open_browser False (tests, NLH_NO_BROWSER=1) shows nothing: no window and no browser.
    """
    from werkzeug.serving import make_server

    from nlh import window

    quiet_request_log()
    if demo.enabled():
        demo.prepare()  # synthetic data in a temporary app home; never the real one
    lock = paths.AppLock()
    if not lock.acquire():
        # Another process owns this app home (FINDING-2): bring its window forward, else show its page.
        running = _running_url()
        _say(f"{APP_NAME} is already running.")
        if running and open_browser:
            if not _focus_running():
                webbrowser.open(running)
        elif not running and open_browser:
            window.message_box(f"{APP_NAME} is starting or stopping. Try again in a few seconds.")
        elif not running:
            _say("Another copy is starting or stopping. Try again in a few seconds.")
        return 0
    # Only the lock holder may clear temp folders: a second process must never remove
    # the first one's download in progress.
    left = harvest.sweep_leftovers()  # the lock is held and no job runs yet: nothing live is touched
    if left:
        log.info("removed %d unfinished file(s) left by an interrupted run", left)
    port, token = _server_settings()
    app = create_app(token)
    server = make_server("127.0.0.1", port, app, threaded=True)
    app.config["stop"] = server.shutdown
    cfg = app_settings.load()
    # Stays on across restarts until turned off (D-026), but only on the network it was turned on
    # in: on another network (a cafe, a VPN) the person turns it on again themselves.
    if cfg["phone_enabled"] and phone.lan_address() and phone.lan_address() == cfg["phone_address"]:
        phones = app.config["PHONES"]
        err = phones.start(app, cfg["phone_port"] or 0)
        if err:
            _say(f"Phone listening is on but could not start: {err}")
        else:
            app_settings.save({"phone_port": phones.port})
    url = f"http://127.0.0.1:{port}/?t={token}"
    log.info("server started on 127.0.0.1:%d", port)
    _say(f"{APP_NAME} is running. If the page did not open, use the address in your browser:")
    _say(url)
    _say("Close this window (or press Ctrl+C) to stop, or use Quit on the page.")
    # The server runs in its own thread: a native window needs the main thread (D-035).
    server_thread = threading.Thread(target=server.serve_forever, name="nlh-server", daemon=True)
    server_thread.start()
    app.config["KEEPALIVE"].start()  # D-043, D-048: only if switched on, and only while the app is open
    app.config["LOOKOUT"].start()  # D-050
    try:
        if open_browser:
            _show(app, cfg, url, port)
        while server_thread.is_alive() and not app.config.get("WINDOW_CLOSED"):
            server_thread.join(0.5)  # browser mode: until Quit (or Ctrl+C)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            app.config["PHONES"].stop()
        except Exception:
            pass
        server.shutdown()
        server_thread.join(5)
        lock.release()
    return 0


def _show(app: Flask, cfg: dict, url: str, port: int) -> None:
    """Open the app window and wait until it closes; or, when it cannot or must not, the browser."""
    from nlh import window

    forced = window.forced_browser(sys.argv[1:], dict(os.environ), cfg.get("open_in", "window"))
    runtime = None if forced else window.runtime_version()
    reason = window.decide(platform=sys.platform, forced=forced, runtime=runtime, importable=True)
    webview = None
    if reason is None:
        webview = window.load_webview()
        if webview is None:
            reason = "no_library"
    if reason is None:
        nw = window.NativeWindow(
            webview,
            url,
            port,
            app.config["worker"],
            cfg.get("window_bounds"),
            lambda b: app_settings.save({"window_bounds": b}),
        )
        app.config["APP_WINDOW"] = True
        app.config["focus"] = nw.focus
        app.config["close_window"] = nw.close_from_page  # the page's Quit closes the window
        nw.playing = app.config["laptop_playing"]  # resume playback (P2-J): save before closing
        nw.position_saved = app.config["position_saved"]
        if nw.run():
            log.info("app window closed; stopping")
            app.config["WINDOW_CLOSED"] = True
            return
        reason = "failed"
        app.config["APP_WINDOW"] = False
        app.config["focus"] = None
        app.config["close_window"] = None
    log.info("opening in the browser (%s)", reason)
    if window.is_fallback(reason):
        app.config["WINDOW_NOTE"] = window.FALLBACK_NOTE
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()


def _focus_running() -> bool:
    """Ask the running app to bring its window to the front (D-035). False if it has none or fails."""
    import urllib.request

    from nlh import window

    settings = paths.app_home() / "server.json"
    try:
        cfg = json.loads(settings.read_text(encoding="utf-8"))
        window.allow_focus_from_other_process()
        req = urllib.request.Request(
            f"http://127.0.0.1:{cfg['port']}/api/focus",
            data=b"{}",
            method="POST",
            headers={"X-NLH-Token": cfg["token"], "Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            return bool(json.loads(resp.read()).get("ok"))
    except Exception:  # no window (browser mode), gone, or not answering: open the page instead
        return False
