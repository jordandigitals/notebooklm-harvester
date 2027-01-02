"""Harvest: download, convert, tag, verify, save and record one overview at a time (R4).

A failure leaves no partial file in the output folder and no ledger row.
Saved MP3s are never deleted or overwritten (ARCH-RULES 2).
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import tempfile
import threading
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from nlh import adapter, media, naming, paths, places
from nlh.adapter import AdapterError, AudioOverview, NoAudioLink
from nlh.ledger import Account, Ledger
from nlh.log import get_logger

log = get_logger()

# Choosing a free file name and creating its .part file happen together, one save at a time.
_NAME_LOCK = threading.Lock()
PART_NOTE = "part.txt"  # inside an item's work folder: which .part file it made (swept after a crash)

# Waits before trying again when NotebookLM gives no download link for a finished overview: at most
# three more tries, after the rest of the batch, never an endless loop (ARCH-RULES 6 and 7).
NO_LINK_WAITS_S = (30, 60, 120)

NEW = "new"
SAVED = "saved"
MISSING = "saved_but_missing"
UNREACHABLE = "folder_unreachable"
IN_PROGRESS = "in_progress"


@dataclass
class ItemResult:
    """Outcome of one overview in a harvest."""

    artifact_id: str
    title: str
    outcome: str  # saved | skipped | failed | cancelled
    message: str
    saved_path: str | None = None
    download_s: float | None = None
    total_s: float | None = None
    no_link: bool = False  # failed only because NotebookLM gave no download link: worth another try


class Cancelled(Exception):
    """The user cancelled; raised only between safe steps."""


def folder_reachable(saved_path: str, output_dir: str | None) -> bool:
    """Is the place a saved file should be reachable (FINDING-1)?

    A missing file on an unplugged or offline drive must read "folder not reachable", not
    "file missing": re-downloading then would repoint the ledger away from a file that
    still exists. Reachable when the file's folder exists, or when the account's output
    folder exists and holds the file's path (the user removed a notebook subfolder). For a
    file outside the output folder, unreachable when its nearest existing parent is a
    drive root or mount point (the volume is gone).
    """
    path = Path(saved_path)
    if path.parent.is_dir():
        return True
    if output_dir:
        out = Path(output_dir)
        inside = _inside(path, out)
        if inside:
            return out.is_dir()
    probe = path.parent
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    return not (probe == probe.parent or os.path.ismount(probe))


def _inside(path: Path, folder: Path) -> bool:
    """True if path is folder or below it (no resolving: the drive may be gone)."""
    try:
        path.relative_to(folder)
        return True
    except ValueError:
        return False


def overview_status(ledger: Ledger, ov: AudioOverview) -> str:
    """new, saved, saved_but_missing, folder_unreachable or in_progress (R3, FINDING-1)."""
    if not ov.completed:
        return IN_PROGRESS
    row = ledger.harvest(ov.artifact_id)
    if row is None:
        return NEW
    if row.file_present:
        return SAVED
    acct = ledger.account(row.account_id)
    return MISSING if folder_reachable(row.saved_path, acct.output_dir if acct else None) else UNREACHABLE


def _place(part: Path, final: Path) -> None:
    """Move a finished .part file to its final name without ever overwriting a file."""
    if final.exists():
        raise FileExistsError(final)
    try:
        os.link(part, final)  # fails if final exists, on every platform
    except (OSError, NotImplementedError) as exc:
        if isinstance(exc, FileExistsError):
            raise
        # Some folders (FAT/exFAT drives, some network shares) cannot hard-link. Copy into
        # a newly created file instead: "xb" fails if the name exists, so nothing is ever
        # overwritten (os.replace would overwrite).
        with open(part, "rb") as src, open(final, "xb") as dst:
            shutil.copyfileobj(src, dst)
    _discard_part(part)


def _discard_part(part: Path) -> None:
    """Remove our own .part file; a lock (antivirus, sync) must not fail a finished save."""
    try:
        part.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        log.warning("could not remove %s: %s", part.name, type(exc).__name__)


def _reserve(choose: Callable[[], Path], work: Path) -> tuple[Path, Path]:
    """Pick a free name and create its .part file in one step, so no two saves ever share either.

    choose returns the next free name (it counts existing .part files as taken). The exclusive
    create makes the .part ours alone; if anything else took the name first, the next one is tried.
    The .part is noted in the work folder, so a crash leaves nothing that blocks the name for good.
    """
    with _NAME_LOCK:
        for _ in range(1000):
            final = choose()
            part = final.with_name(final.name + ".part")
            note = work / PART_NOTE
            try:
                with open(part, "xb"):
                    pass
            except FileExistsError:
                continue
            try:
                note.write_text(str(part), encoding="utf-8")
            except OSError:
                _discard_part(part)
                raise
            if final.exists():  # it was finished between choosing and creating
                _discard_part(part)
                continue
            return final, part
    raise FileExistsError("no free name")


def sweep_leftovers() -> int:
    """After a crash: remove this app's own unfinished .part files and work folders.

    Called once at start, while the app holds its lock and before any job runs. Only a .part file
    noted in one of the app's own work folders is touched, never another program's. Returns how
    many .part files were removed.
    """
    removed = 0
    for work in paths.temp_dir().glob("item-*"):
        try:
            part = Path((work / PART_NOTE).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            part = None
        if part is not None and part.name.endswith(".mp3.part") and part.is_file():
            _discard_part(part)
            if part.exists():
                continue  # locked right now: keep the note, the next start tries again
            removed += 1
        shutil.rmtree(work, ignore_errors=True)
    return removed


def harvest_one(
    ledger: Ledger,
    account: Account,
    ov: AudioOverview,
    out_dir: Path,
    *,
    redownload: bool = False,
    downloader: Callable[[str, AudioOverview, Path], Path] | None = None,
    on_step: Callable[..., None] | None = None,
    cancel: threading.Event | None = None,
    template: str | None = None,
    origin: str = "harvest",
) -> ItemResult:
    """Harvest a single overview into out_dir. Skips anything already saved.

    origin is "harvest", or "studio" for an overview the Studio queue made (D-025).

    cancel is checked between safe steps (after the download, after converting, before
    saving). A cancelled item leaves no .part file and no ledger row (FLAG-P2: a download
    already running finishes first; the library call cannot be interrupted).
    """
    import time

    started = time.monotonic()
    download_s = None

    def check_cancel():
        if cancel is not None and cancel.is_set():
            raise Cancelled()

    step = on_step or (lambda _msg, _pct=None: None)
    download = downloader or adapter.download_overview

    status = overview_status(ledger, ov)
    if status == IN_PROGRESS:
        return ItemResult(ov.artifact_id, ov.title, "skipped", "Not finished in NotebookLM yet.")
    if status == SAVED:
        return ItemResult(ov.artifact_id, ov.title, "skipped", "Already saved.")
    if status == UNREACHABLE:
        return ItemResult(
            ov.artifact_id,
            ov.title,
            "skipped",
            "The folder holding this file is not reachable (drive unplugged or offline). "
            "Nothing was changed.",
        )
    if status == MISSING and not redownload:
        return ItemResult(ov.artifact_id, ov.title, "skipped", "Saved before, but the file is missing.")

    out_dir = Path(out_dir)
    if not out_dir.is_dir():
        return ItemResult(ov.artifact_id, ov.title, "failed", "The output folder does not exist.")
    # The overview's place in its notebook (D-041), for a template with {number}; None if not numbered.
    number = ledger.number_of(ov.artifact_id) if template and "{number}" in template else None
    try:
        # Windows path cap (D-023), checked before any download.
        if template and template != naming.DEFAULT_TEMPLATE:
            naming.check_template_fits(
                out_dir,
                template,
                notebook=naming.folder_title(ov.notebook_title, ov.shared),
                title=ov.title,
                date=ov.created_at,
                account=account.label,
                number=number,
            )
        else:
            naming.check_fits(out_dir, naming.folder_title(ov.notebook_title, ov.shared))
    except naming.PathTooLong as exc:
        return ItemResult(ov.artifact_id, ov.title, "failed", exc.message)

    work = Path(tempfile.mkdtemp(prefix="item-", dir=paths.temp_dir()))
    part: Path | None = None
    final: Path | None = None
    placed = False
    try:
        step("Downloading", None)
        stop = threading.Event()

        def watch():
            # The library streams into a temp file next to the target; report its size.
            while not stop.wait(0.7):
                size = sum(f.stat().st_size for f in work.glob("source.bin*") if f.is_file())
                if size:
                    step(f"Downloading {size / 1e6:.1f} MB", None)

        watcher = threading.Thread(target=watch, daemon=True)
        watcher.start()
        check_cancel()
        t_dl = time.monotonic()
        try:
            src = download(account.profile_name, ov, work / "source.bin")
        finally:
            stop.set()
            watcher.join(timeout=2)
        download_s = time.monotonic() - t_dl
        check_cancel()
        step("Checking the audio", 0.3)
        source = media.probe(src)
        log.info(
            "artifact %s source %s/%s %.2fs %dch",
            ov.artifact_id,
            source.format_name,
            source.codec,
            source.duration,
            source.channels,
        )
        tags = media.build_tags(ov.title, ov.notebook_title, ov.created_at, ov.notebook_id, ov.artifact_id)
        step("Converting to MP3 0%", 0.3)
        mp3 = work / "out.mp3"
        media.convert_to_mp3(
            src,
            mp3,
            tags,
            duration=source.duration,
            on_progress=lambda f: step(f"Converting to MP3 {int(f * 100)}%", 0.3 + 0.65 * f),
        )
        checked = media.verify_mp3(mp3, source.duration, tags)
        digest = media.sha256(mp3)
        check_cancel()
        step("Saving", 0.97)
        if template and template != naming.DEFAULT_TEMPLATE:

            def choose():
                return naming.template_target(
                    out_dir,
                    template,
                    notebook=naming.folder_title(ov.notebook_title, ov.shared),
                    title=ov.title,
                    date=ov.created_at,
                    account=account.label,
                    number=number,
                )
        else:

            def choose():
                return naming.unique_path(
                    naming.notebook_folder(out_dir, naming.folder_title(ov.notebook_title, ov.shared)),
                    ov.title,
                )

        final, part = _reserve(choose, work)
        shutil.copyfile(mp3, part)
        if media.sha256(part) != digest:
            raise media.MediaError("The saved copy does not match the converted file.")
        with ledger.transaction() as c:
            ledger.record(
                c,
                account_id=account.id,
                notebook_id=ov.notebook_id,
                artifact_id=ov.artifact_id,
                overview_title=ov.title,
                notebook_title=ov.notebook_title,
                created_at=ov.created_at,
                saved_path=str(final),
                size_bytes=part.stat().st_size,
                duration_s=checked.duration,
                sha256=digest,
                origin=origin,
            )
            _place(part, final)
            placed = True
        part = None
        log.info("saved artifact %s to %s", ov.artifact_id, final)
        return ItemResult(
            ov.artifact_id, ov.title, "saved", "Saved.", str(final), download_s, time.monotonic() - started
        )
    except Cancelled:
        log.info("artifact %s cancelled before saving", ov.artifact_id)
        return ItemResult(ov.artifact_id, ov.title, "cancelled", "Cancelled. Nothing was saved.")
    except AdapterError as exc:
        return ItemResult(
            ov.artifact_id, ov.title, "failed", exc.message, no_link=isinstance(exc, NoAudioLink)
        )
    except media.MediaError as exc:
        log.warning(
            "artifact %s media error: %s%s",
            ov.artifact_id,
            exc,
            f" ({exc.detail})" if getattr(exc, "detail", "") else "",
        )
        return ItemResult(ov.artifact_id, ov.title, "failed", str(exc))
    except sqlite3.Error as exc:
        log.warning("artifact %s ledger error: %s", ov.artifact_id, exc)
        if placed and final is not None and final.exists():
            final.unlink()  # created this run and not recorded; never a prior saved file
        return ItemResult(ov.artifact_id, ov.title, "failed", "Could not record the save.")
    except naming.PathTooLong as exc:
        return ItemResult(ov.artifact_id, ov.title, "failed", exc.message)
    except FileExistsError:
        return ItemResult(
            ov.artifact_id, ov.title, "failed", "A file with that name appeared; nothing was changed."
        )
    except OSError as exc:
        log.warning("artifact %s file error: %s", ov.artifact_id, exc)
        return ItemResult(ov.artifact_id, ov.title, "failed", "Could not write to the output folder.")
    finally:
        if part is not None and part.exists():
            _discard_part(part)  # our own unfinished .part, never a saved MP3
        shutil.rmtree(work, ignore_errors=True)


def harvest_many(
    ledger: Ledger,
    account: Account,
    overviews: list[AudioOverview],
    out_dir: Path,
    *,
    redownload_ids: set[str] | None = None,
    downloader=None,
    on_item: Callable[..., None] | None = None,
    on_done: Callable[[ItemResult], None] | None = None,
    cancel: threading.Event | None = None,
    template: str | None = None,
) -> list[ItemResult]:
    """Harvest several overviews of one account, one at a time, each in a download place (D-049).

    Each saved, failed or cancelled item is logged in the attempts table. After a cancel,
    the remaining items are reported as cancelled without being started. on_done, when given,
    gets each item's result as soon as that item is finished (not only when all are).

    An overview NotebookLM gave no download link for is tried again after the others, following
    NO_LINK_WAITS_S. It is reported and logged once, with its final result. No place is held
    during the waits, and a cancel ends them at once.
    """
    results: dict[int, ItemResult] = {}

    def step(i, msg, pct=None):
        if on_item:
            on_item(i, len(overviews), overviews[i], msg, pct)

    def finish(i, res, started=True):
        """Report one item's final result; an item that was started also gets an attempts row."""
        if started and res.outcome in ("saved", "failed", "cancelled"):
            ledger.record_attempt(
                account.id, res.artifact_id, res.outcome, res.message, res.download_s, res.total_s
            )
        step(i, res.message, 1.0)
        if on_done:
            on_done(res)
        results[i] = res

    def cancelled():
        return cancel is not None and cancel.is_set()

    todo = list(range(len(overviews)))
    for wait_s in (*NO_LINK_WAITS_S, None):
        again = []
        for i in todo:
            ov = overviews[i]
            with places.turn(account.id, ov.artifact_id, cancel, lambda msg, i=i: step(i, msg, 0.0)) as mine:
                if not mine or cancelled():
                    msg = "Cancelled before it started."
                    finish(i, ItemResult(ov.artifact_id, ov.title, "cancelled", msg), started=False)
                    continue
                res = harvest_one(
                    ledger,
                    account,
                    ov,
                    out_dir,
                    redownload=ov.artifact_id in (redownload_ids or set()),
                    downloader=downloader,
                    on_step=lambda msg, pct=None, i=i: step(i, msg, pct),
                    cancel=cancel,
                    template=template,
                )
                if res.no_link and wait_s is not None:
                    again.append(i)
                    step(i, "No download link yet. Trying again shortly", 0.0)
                else:
                    finish(i, res)
        if not again:
            break
        log.info("no download link for %d overview(s), next try in %ds", len(again), wait_s)
        (cancel or threading.Event()).wait(wait_s)
        if cancelled():
            for i in again:
                ov = overviews[i]
                msg = "Cancelled. Nothing was saved."
                finish(i, ItemResult(ov.artifact_id, ov.title, "cancelled", msg))
            break
        todo = again
    return [results[i] for i in range(len(overviews))]


_TAG = re.compile(r"notebooklm:(\S+)\s+artifact:(\S+)")


@dataclass
class ScanResult:
    """What a folder scan found."""

    added: int = 0
    relinked: int = 0
    already: int = 0
    ignored: int = 0


def scan_folder(
    ledger: Ledger,
    account: Account,
    folder: Path,
    known: dict[str, AudioOverview],
    on_step: Callable[[str], None] | None = None,
) -> ScanResult:
    """Rebuild ledger rows from MP3 tags in an output folder (R14).

    Only reads files: it never renames, retags or deletes them. A file counts when its
    comment tag names an artifact id that belongs to this account (known holds the
    account's overviews by artifact id). New ids get a ledger row; a row whose file
    went missing is pointed at the found file. Everything else is ignored.
    """
    result = ScanResult()
    # Includes notebook subfolders (D-019) and files saved before subfolders existed.
    files = sorted(p for p in Path(folder).rglob("*") if p.is_file() and p.suffix.lower() == ".mp3")
    for i, path in enumerate(files):
        if on_step:
            on_step(f"Checking file {i + 1} of {len(files)}")
        try:
            info = media.probe(path)
        except media.MediaError:
            result.ignored += 1
            continue
        match = _TAG.search(info.tags.get("comment", ""))
        if not match or match.group(2) not in known:
            result.ignored += 1
            continue
        ov = known[match.group(2)]
        row = ledger.harvest(ov.artifact_id)
        if row and row.file_present:
            result.already += 1
            continue
        digest = media.sha256(path)
        with ledger.transaction() as c:
            # Again, inside the write: a harvest may have saved it since (another account, same folder).
            row = ledger.harvest(ov.artifact_id)
            if row and row.file_present:
                result.already += 1
                continue
            ledger.record(
                c,
                account_id=account.id,
                notebook_id=ov.notebook_id,
                artifact_id=ov.artifact_id,
                overview_title=ov.title,
                notebook_title=ov.notebook_title,
                created_at=ov.created_at,
                saved_path=str(path),
                size_bytes=path.stat().st_size,
                duration_s=info.duration,
                sha256=digest,
                origin="relinked" if row else "scan",
            )
        if row:
            result.relinked += 1
        else:
            result.added += 1
        log.info("scan: recorded artifact %s from %s", ov.artifact_id, path.name)
    return result
