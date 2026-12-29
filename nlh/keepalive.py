"""Session keepalive (D-043): while the app is open, ask Google to refresh each eligible account's sign-in.

Off by default since 0.4.21 (D-048): it has not been seen to extend a sign-in. While it is off there is no
thread, no timer and no request. When it is on, every 20 minutes each eligible account gets one poke
(adapter.keepalive_poke, which also saves the session through the library's own atomic writer).

Rules (Chat conditions A to G):
- Eligible: signed in through the app's own window (no Chrome profile link, D-029), status "ok", and the
  Settings switch on. Never an account whose session came from Chrome (D-030): rotating it could knock out
  the person's everyday Chrome.
- One poke at a time, staggered (at most one per tick), in the session lane without being a visible job
  (Worker.run_hidden): skipped this round while any job or sign-in for that account runs, or while a
  sign-in or check runs at all. Quit is never refused because of a poke.
- A failed poke waits 20, then 40 minutes before the next try; after 3 failures in a row poking stops and
  the account shows "Sign in again". An expired session stops at once (the read path marks it). Never a
  burst, never a loop, never a signed-out account.
- One log line per poke result, UTC times, labels only (the account id), no values.
- Honest results (D-045): "refreshed" only when the saved freshness cookies changed, otherwise "opened, not
  refreshed (k in a row)". The second is not a failure: same schedule, no backoff, no stop. The account card
  says "Not kept fresh" unless the latest poke really renewed the session, whether the switch is on or off.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from nlh.log import get_logger

log = get_logger()

INTERVAL_S = 20 * 60  # one poke per eligible account every 20 minutes
BACKOFF_S = (20 * 60, 40 * 60)  # after the 1st and 2nd failure in a row; the 3rd stops
STOP_AFTER = 3
TICK_S = 30.0  # how often the schedule is looked at; at most one poke per tick (the stagger)


def _utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass
class PokeState:
    """What the schedule knows about one account (memory only; nothing about the session itself)."""

    next_due: float = 0.0  # monotonic time of the next poke; 0 = as soon as possible
    failures: int = 0  # failures in a row
    stopped: bool = False  # stopped after STOP_AFTER failures, until the account signs in again
    stopped_at_checked: str | None = None  # the account's last_checked when it stopped
    last_at: str | None = None  # UTC time of the last poke result
    last_result: str = "not yet"  # refreshed | opened, not refreshed | failed | expired | not yet
    not_refreshed: int = 0  # pokes in a row that opened the session without renewing it (D-045)


class Keepalive:
    """The schedule. tick() does at most one poke; start() runs ticks on a daemon thread."""

    def __init__(
        self,
        ledger,
        worker,
        poke,
        enabled,
        clock=time.monotonic,
        interval_s=INTERVAL_S,
        backoff_s=BACKOFF_S,
        tick_s=TICK_S,
    ):
        self.led, self.worker, self.poke, self.enabled = ledger, worker, poke, enabled
        self.clock, self.interval_s, self.backoff_s, self.tick_s = clock, interval_s, backoff_s, tick_s
        self.states: dict[int, PokeState] = {}
        self.opened = self.renewed = 0  # pokes since the app started, for diagnostics
        self._lock = threading.Lock()  # start and switch come from different threads
        self._started = False  # serve() has started the app; before that a switch only stores the setting
        self._stop = threading.Event()  # belongs to the running thread; each thread gets its own
        self._thread: threading.Thread | None = None

    # ------------------------------------------------------------ who

    @staticmethod
    def eligible(acct) -> bool:
        """Own-window accounts only (condition A), and only while signed in (condition C)."""
        return not acct.chrome_profile and acct.last_status == "ok"

    def _state(self, acct) -> PokeState:
        st = self.states.setdefault(acct.id, PokeState())
        if st.stopped and acct.last_status == "ok" and acct.last_checked != st.stopped_at_checked:
            # Signed in again since poking stopped: start over.
            self.states[acct.id] = st = PokeState()
        return st

    # ------------------------------------------------------------ when

    def due(self) -> list:
        """Eligible accounts whose poke is due now, the longest-waiting first."""
        now = self.clock()
        out = []
        for acct in self.led.accounts():
            if not self.eligible(acct):
                if acct.id in self.states:  # signed out: the next sign-in starts with no verdict
                    self.states[acct.id].not_refreshed = 0
                    if self.states[acct.id].last_result == "refreshed":
                        self.states[acct.id].last_result = "not yet"
                continue
            st = self._state(acct)
            if not st.stopped and st.next_due <= now:
                out.append((st.next_due, acct.id, acct))
        return [a for _d, _i, a in sorted(out, key=lambda t: (t[0], t[1]))]

    def tick(self) -> str | None:
        """Poke at most one due account. Returns what happened (for tests), or None."""
        if not self.enabled():
            return None
        due = self.due()
        if not due:
            return None
        acct = due[0]
        st = self._state(acct)
        outcome = self.worker.run_hidden("keepalive", [acct.id], lambda: self._poke_one(acct))
        if outcome is None:  # the lane is busy or a job for this account runs: try again next tick
            st.next_due = self.clock() + self.tick_s
            return "skipped"
        return outcome

    # ------------------------------------------------------------ one poke

    def _poke_one(self, acct) -> str:
        from nlh.adapter import AdapterError

        st = self._state(acct)
        try:
            refreshed = self.poke(acct)
        except AdapterError as exc:
            st.last_at = _utc_now()
            if exc.state == "needs_sign_in":
                # Expired (D-043a check b): stop at once, not a transient failure. The read path has already
                # marked the account "Sign in again" and written the one log line for it
                # ("account N session expired; last good read at T"), so nothing more is logged here.
                st.last_result, st.failures, st.stopped = "expired", 0, True
                st.stopped_at_checked = (self.led.account(acct.id) or acct).last_checked
                return "expired"
            return self._failed(acct, st)
        except Exception:  # anything else counts as a failed poke, never a crash of the schedule
            st.last_at = _utc_now()
            return self._failed(acct, st)
        st.last_at, st.failures = _utc_now(), 0
        st.next_due = self.clock() + self.interval_s
        self.opened += 1
        if refreshed:
            self.renewed += 1
            st.last_result, st.not_refreshed = "refreshed", 0
            log.info("keepalive account %d: refreshed", acct.id)
            return "refreshed"
        st.last_result, st.not_refreshed = "opened, not refreshed", st.not_refreshed + 1
        log.info("keepalive account %d: opened, not refreshed (%d in a row)", acct.id, st.not_refreshed)
        return "not refreshed"

    def _failed(self, acct, st: PokeState) -> str:
        st.failures += 1
        st.last_result = "failed"
        if st.failures >= STOP_AFTER:
            st.stopped = True
            self.led.update_account(acct.id, last_status="needs_sign_in")
            st.stopped_at_checked = (self.led.account(acct.id) or acct).last_checked
            log.info(
                "keepalive account %d: failed %d times in a row, poking stopped; Sign in again",
                acct.id,
                st.failures,
            )
            return "stopped"
        st.next_due = self.clock() + self.backoff_s[min(st.failures, len(self.backoff_s)) - 1]
        log.info(
            "keepalive account %d: failed (%d in a row), next try in %d min",
            acct.id,
            st.failures,
            int(self.backoff_s[min(st.failures, len(self.backoff_s)) - 1] // 60),
        )
        return "failed"

    # ------------------------------------------------------------ run and show

    def start(self) -> None:
        """The app has started: run the schedule if the switch is on, and say in the log which it is."""
        with self._lock:
            self._started = True
        self.switch(self.enabled(), say=True)

    def switch(self, on: bool, say: bool = False) -> None:
        """Follow the Settings switch: a daemon thread while on, none while off. A poke that is already
        running when it is turned off finishes; no new one starts."""
        with self._lock:
            if not self._started or (on == (self._thread is not None) and not say):
                return
            if on and self._thread is None:
                self._stop = threading.Event()
                self._thread = threading.Thread(
                    target=self._loop, args=(self._stop,), name="nlh-keepalive", daemon=True
                )
                self._thread.start()
            elif not on and self._thread is not None:
                self._stop.set()
                self._thread = None
                self.states = {}  # turned on again later: no old verdicts
            log.info("sign-in refresh: %s", "on" if on else "off")

    def _loop(self, stop: threading.Event) -> None:
        while not stop.wait(self.tick_s):
            try:
                self.tick()
            except Exception:  # the schedule never takes the app down
                log.exception("keepalive tick failed")

    def not_fresh(self) -> list[int]:
        """Ids of signed-in own-window accounts, except one whose latest poke really renewed the session
        while the switch is on (D-045, D-048)."""
        return [a.id for a in self.led.accounts() if self.is_not_fresh(a)]

    def is_not_fresh(self, acct) -> bool:
        if not self.eligible(acct):
            return False
        st = self.states.get(acct.id)
        return not (st and st.last_result == "refreshed" and self.enabled())

    def summary(self) -> str:
        """The switch and what the pokes did since the app started, for diagnostics."""
        if not self.enabled():
            return "off"
        if not self.opened:
            return "on, not opened yet"
        times = "1 time" if self.opened == 1 else f"{self.opened} times"
        return f"on, opened {times}, {self.renewed or 'none'} renewed"

    def status(self) -> list[dict]:
        """One line of facts per account for diagnostics (labels only)."""
        now = self.clock()
        out = []
        for acct in self.led.accounts():
            if acct.chrome_profile:
                out.append(
                    {"id": acct.id, "label": acct.label, "state": "not included (signed in from Chrome)"}
                )
                continue
            st = self.states.get(acct.id)
            if acct.last_status != "ok" and not (st and st.stopped):
                out.append({"id": acct.id, "label": acct.label, "state": "waiting for Sign in again"})
                continue
            if st is None:
                out.append({"id": acct.id, "label": acct.label, "state": "first poke soon"})
                continue
            line = f"last {st.last_at or 'none'} {st.last_result}"
            if st.failures:
                line += f" ({st.failures} in a row)"
            elif st.last_result == "opened, not refreshed":
                line += f" ({st.not_refreshed} in a row)"
            if st.stopped:
                line += ", stopped until Sign in again"
            elif st.next_due:
                line += f", next in about {max(0, round((st.next_due - now) / 60))} min"
            out.append({"id": acct.id, "label": acct.label, "state": line})
        return out
