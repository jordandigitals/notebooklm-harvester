"""Who may download now (D-049, project rule 7), and who is saving which overview.

Places: at most LIMIT downloads at once across accounts, at most one per account, first come first
served. A place is held for one overview, from its download until it is saved. When Google asks one
account to slow down while another is downloading too, the limit drops to one until that round of
harvests is over; a download already in progress is never cut off.

Claims: an overview shared with two accounts is saved by one of them at a time. The ledger keeps one
row per overview, so two saves side by side would leave a file without a row.

Lock order, everywhere: job lane, then claim, then place, then the ledger's lock. Sign-ins take none
of the last three.
"""

from __future__ import annotations

import threading
from collections.abc import Callable
from contextlib import contextmanager

from nlh.log import get_logger

log = get_logger()

LIMIT = 2  # downloads at once across accounts; raising it needs a new ruling (D-049)
WAITING_PLACE = "Waiting for a free place (two at a time)"
WAITING_PLACE_SLOW = "Waiting for a free place (one at a time for now)"
WAITING_CLAIM = "Another account is saving this overview. Waiting for it"
WAITS = frozenset({WAITING_PLACE, WAITING_PLACE_SLOW, WAITING_CLAIM})
SLOW_NOTE = "Google asked us to slow down, so downloads run one at a time for now."


class Places:
    """The download places. Every wait ends at once when its job is stopped."""

    def __init__(self, limit: int = LIMIT):
        self.full_limit = limit
        self.slowed = False
        self.cond = threading.Condition()
        self.line: list[tuple[object, int]] = []  # waiting: (ticket, account id), first come first
        self.active: dict[object, int] = {}  # ticket -> account id

    @property
    def limit(self) -> int:
        """Places open right now."""
        return 1 if self.slowed else self.full_limit

    def _next(self) -> object | None:
        """The ticket whose turn it is: the first in line whose account holds no place yet."""
        if len(self.active) >= self.limit:
            return None
        taken = set(self.active.values())
        return next((t for t, acct in self.line if acct not in taken), None)

    def take(
        self,
        account_id: int,
        cancel: threading.Event | None = None,
        on_wait: Callable[[str], None] | None = None,
    ) -> object | None:
        """Wait for a place. Returns the ticket to give back, or None if stopped while waiting."""
        ticket = object()
        said = None
        with self.cond:
            self.line.append((ticket, account_id))
            try:
                while self._next() is not ticket:
                    if cancel is not None and cancel.is_set():
                        return None
                    words = WAITING_PLACE_SLOW if self.slowed else WAITING_PLACE
                    if on_wait and words != said:
                        said = words
                        on_wait(words)
                    self.cond.wait(0.2)
                self.active[ticket] = account_id
                return ticket
            finally:
                self.line = [x for x in self.line if x[0] is not ticket]
                self.cond.notify_all()

    def give_back(self, ticket: object) -> None:
        """Free a place."""
        with self.cond:
            self.active.pop(ticket, None)
            self.cond.notify_all()

    def rate_limited(self, account_id: int) -> None:
        """Google asked this account to slow down: one at a time from now on if another is downloading."""
        with self.cond:
            others = set(self.active.values()) - {account_id}
            if self.slowed or not others:
                return  # one account alone: its own backoff is enough
            self.slowed = True
        ids = ", ".join(str(i) for i in sorted(others | {account_id}))
        log.info("rate limit while accounts %s were running: one download at a time for this round", ids)

    def new_round(self) -> None:
        """No harvest is running or waiting any more: back to the normal limit."""
        with self.cond:
            self.slowed = False
            self.cond.notify_all()


class Claims:
    """Overviews being saved right now, by artifact id."""

    def __init__(self):
        self.cond = threading.Condition()
        self.held: set[str] = set()

    def take(
        self,
        artifact_id: str,
        cancel: threading.Event | None = None,
        on_wait: Callable[[str], None] | None = None,
    ) -> bool:
        """Wait until nobody else is saving this overview. False if stopped while waiting."""
        said = False
        with self.cond:
            while artifact_id in self.held:
                if cancel is not None and cancel.is_set():
                    return False
                if on_wait and not said:
                    said = True
                    on_wait(WAITING_CLAIM)
                self.cond.wait(0.2)
            self.held.add(artifact_id)
            return True

    def give_back(self, artifact_id: str) -> None:
        """Let the next account have it."""
        with self.cond:
            self.held.discard(artifact_id)
            self.cond.notify_all()


PLACES = Places()
CLAIMS = Claims()


@contextmanager
def turn(
    account_id: int,
    artifact_id: str,
    cancel: threading.Event | None = None,
    on_wait: Callable[[str], None] | None = None,
):
    """Hold this overview and a download place. Yields False, holding neither, if stopped while waiting."""
    if not CLAIMS.take(artifact_id, cancel, on_wait):
        yield False
        return
    try:
        ticket = PLACES.take(account_id, cancel, on_wait)
        if ticket is None:
            yield False
            return
        try:
            yield True
        finally:
            PLACES.give_back(ticket)
    finally:
        CLAIMS.give_back(artifact_id)
