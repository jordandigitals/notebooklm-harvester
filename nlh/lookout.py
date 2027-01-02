"""Sign-in checks while the app is open (D-050): find out that a Google sign-in has ended without a button.

It only looks; it is not a keepalive (that is nlh.keepalive, off by default). One check is the library's
passive read of NotebookLM's home page (adapter.look): no cookie is renewed and the session file is not
written. If that says the sign-in has ended, ONE ordinary open of the session (what every refresh does
first) has to agree before the account is marked "Sign in again", so a card never flips on a false alarm.

Rules (Chat conditions A to F):
- Who: accounts signed in through the app's own window and marked "ok". Never one already marked, and never
  one added from Chrome: the next read renews those by itself, so "ended" would be wrong for them.
- When: once when the app opens, then INTERVAL_S after the account's last check (any successful read
  counts), and when the window comes to the front if the last check is FRONT_S old. One check at a time
  over all accounts, GAP_S apart.
- Never while a job or sign-in of that account runs or waits, or while any sign-in or check runs. A check
  that finds the way blocked is dropped and looked at again later; it never queues.
- Google asks to slow down: no more checks until the app is opened again. No connection: nothing is marked.
- Log lines carry account ids only.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from nlh.log import get_logger

log = get_logger()

INTERVAL_S = 10 * 60  # from one check of an account to its next
FRONT_S = 5 * 60  # the window came to the front: only accounts last checked this long ago
GAP_S = 5.0  # between two checks of different accounts
TICK_S = 1.0  # how often the schedule is looked at (local work only)

SLOW_NOTE = (
    "Google asked us to slow down, so the app stopped checking sign-ins. "
    "It starts again the next time you open the app."
)


def _epoch(iso: str | None) -> float:
    """A stored UTC time as seconds; 0 when there is none."""
    try:
        return datetime.fromisoformat(iso).timestamp() if iso else 0.0
    except ValueError:
        return 0.0


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, UTC).replace(microsecond=0).isoformat()


@dataclass
class LookState:
    """What is known about one account's checks since the app started (memory only)."""

    tried_at: float = 0.0  # the last check, whatever came of it
    wanted: bool = False  # the window came to the front: check at the next chance
    result: str = ""  # ok | ended | no_connection


class Lookout:
    """The schedule. tick() does at most one check; start() runs ticks on a daemon thread.

    look(acct) -> True while the sign-in works, False when it seems to have ended.
    confirm(acct) -> (works, renewed): the ordinary open; it marks the account when the sign-in has ended.
    Both raise AdapterError: state "limit" when Google asks to slow down, anything else means no answer.
    """

    def __init__(
        self,
        ledger,
        worker,
        look,
        confirm,
        enabled,
        clock=time.time,
        interval_s=INTERVAL_S,
        front_s=FRONT_S,
        gap_s=GAP_S,
        tick_s=TICK_S,
    ):
        self.led, self.worker, self.look, self.confirm, self.enabled = ledger, worker, look, confirm, enabled
        self.clock, self.interval_s, self.front_s, self.gap_s, self.tick_s = (
            clock,
            interval_s,
            front_s,
            gap_s,
            tick_s,
        )
        self.states: dict[int, LookState] = {}
        self.checking: int | None = None  # the account being checked right now
        self.slowed = False  # Google asked to slow down: nothing more until the app is opened again
        self.requests = 0  # checks and confirming opens since the app started, for diagnostics
        self._last_end = 0.0
        self._opened_at = clock()
        self._lock = threading.Lock()
        self._started = False
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ who and when

    @staticmethod
    def eligible(acct) -> bool:
        return not acct.chrome_profile and acct.last_status == "ok"

    def _state(self, acct) -> LookState:
        return self.states.setdefault(acct.id, LookState())

    def _read_at(self, acct) -> float:
        """When a read or check last told how this account's sign-in is; 0 if not since the app opened."""
        at = _epoch(acct.last_checked)
        return at if at >= int(self._opened_at) else 0.0

    def _since(self, acct) -> float:
        return self.clock() - max(self._state(acct).tried_at, self._read_at(acct))

    def _busy(self, acct) -> bool:
        """A job of this account runs or waits, or a sign-in or check of any account does."""
        kinds = {"add", "signin", "check"}
        return any(acct.id in j.accounts or j.kind in kinds for j in self.worker.active())

    def due(self) -> list:
        """Accounts whose check is due and not in anyone's way, the longest-waiting first."""
        out = []
        for acct in self.led.accounts():
            if not self.eligible(acct):
                continue
            since = self._since(acct)
            if (since >= self.interval_s or self._state(acct).wanted) and not self._busy(acct):
                out.append((-since, acct.id, acct))
        return [a for _s, _i, a in sorted(out, key=lambda t: (t[0], t[1]))]

    def front(self) -> None:
        """The window came to the front: one round, for accounts last checked FRONT_S ago or longer."""
        if not self.running():
            return
        for acct in self.led.accounts():
            if self.eligible(acct) and self._since(acct) >= self.front_s:
                self._state(acct).wanted = True

    def tick(self) -> str | None:
        """Check at most one due account. Returns what happened (for tests), or None."""
        if self.slowed or not self.enabled() or self.clock() - self._last_end < self.gap_s:
            return None
        due = self.due()
        if not due:
            return None
        outcome = self.worker.run_hidden("look", [due[0].id], lambda: self._check(due[0]))
        return outcome or "skipped"  # None: a sign-in or a job got there first; the next tick looks again

    # ------------------------------------------------------------ one check

    def _check(self, acct) -> str:
        st = self._state(acct)
        self.checking, st.wanted = acct.id, False
        try:
            outcome = self._ask(acct)
        except Exception as exc:  # no answer is never a verdict, and never takes the schedule down
            outcome = "limit" if getattr(exc, "state", "") == "limit" else "no_connection"
        finally:
            self._last_end = st.tried_at = self.clock()
            self.checking = None
        if outcome == "limit":
            self.slowed = True
            log.info("sign-in checks stopped until the app is opened again: Google asked to slow down")
        elif outcome != "put off":
            st.result = outcome
        return outcome

    def _ask(self, acct) -> str:
        self.requests += 1
        if self.look(acct):
            self.led.update_account(acct.id, last_status="ok", last_checked=_iso(self.clock()))
            return "ok"
        if self._busy(acct):  # a job of this account started to wait meanwhile: its own read will tell
            return "put off"
        self.requests += 1
        works, renewed = self.confirm(acct)
        log.info(
            "sign-in check account %d: passive read said ended, ordinary open %s (freshness cookie %s)",
            acct.id,
            "worked" if works else "agreed",
            "renewed" if renewed else "not renewed",
        )
        return "ok" if works else "ended"

    # ------------------------------------------------------------ run and show

    def running(self) -> bool:
        return self._thread is not None and not self.slowed

    def start(self) -> None:
        """The app has started: run the schedule if the switch is on."""
        with self._lock:
            self._started = True
        self.switch(self.enabled())

    def switch(self, on: bool) -> None:
        """Follow the Settings switch: a daemon thread while on; no thread, timer or request while off."""
        with self._lock:
            if not self._started or on == (self._thread is not None):
                return
            if on:
                self._stop = threading.Event()
                self._thread = threading.Thread(
                    target=self._loop, args=(self._stop,), name="nlh-lookout", daemon=True
                )
                self._thread.start()
            else:
                self._stop.set()
                self._thread = None
            log.info("sign-in checks: %s", "on" if on else "off")

    def _loop(self, stop: threading.Event) -> None:
        while not stop.wait(self.tick_s):
            try:
                self.tick()
            except Exception:
                log.exception("sign-in check tick failed")

    def view(self, acct) -> dict:
        """One account's check for the card: what is known, and when it was found out."""
        if acct.chrome_profile:
            return {"state": "", "at": None}
        st, read = self._state(acct), self._read_at(acct)
        if acct.last_status == "needs_sign_in":
            return {
                "state": "ended" if st.result == "ended" and st.tried_at >= read else "",
                "at": acct.last_checked,
            }
        if acct.last_status != "ok":
            return {"state": "", "at": None}
        if self.checking == acct.id:
            return {"state": "checking", "at": _iso(read) if read else None}
        if st.result == "no_connection" and st.tried_at > read:
            return {"state": "no_connection", "at": _iso(st.tried_at)}
        if read:
            return {"state": "checked", "at": _iso(read)}
        return {"state": "not_yet" if self.running() else "", "at": None}

    def status(self) -> dict:
        """Everything the page asks for now and then. soon: a check runs or is about to."""
        accts = self.led.accounts()
        return {
            "note": SLOW_NOTE if self.slowed else "",
            "soon": self.running() and (self.checking is not None or bool(self.due())),
            "accounts": {str(a.id): {"status": a.last_status or "unknown", **self.view(a)} for a in accts},
        }

    def summary(self) -> str:
        """One line for diagnostics."""
        if self.slowed:
            return f"stopped (Google asked to slow down), {self.requests} requests"
        return f"on, {self.requests} requests" if self.enabled() else "off"
