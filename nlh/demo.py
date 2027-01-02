"""Demo mode (NLH_DEMO=1): synthetic accounts, notebooks and overviews, no network.

Used for every screenshot, UI test and report screenshot (the repo is public, so no real
titles, emails or ids may appear anywhere). Demo mode:
- points the app home at a fresh temporary folder (never the real ledger or sessions);
- seeds the ledger with generated accounts, listings, saved files, failures and gaps;
- replaces the adapter's functions with fakes that generate audio locally with ffmpeg.

generate() is pure and deterministic, so tests can compute expected answers from the
same data independently of the page.
"""

from __future__ import annotations

import itertools
import os
import random
import shutil
import subprocess
import tempfile
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

ENV_FLAG = "NLH_DEMO"
ROWS_ENV = "NLH_DEMO_ROWS"

ACCOUNTS = [
    {
        "profile": "demo-work",
        "label": "Work account",
        "email": "demo.work@example.com",
        "chrome": "Profile 2",
    },
    {
        "profile": "demo-home",
        "label": "Home account",
        "email": "demo.home@example.com",
        "chrome": "Profile 5",
    },
    {"profile": "demo-travel", "label": "Travel drive", "email": "demo.travel@example.com", "chrome": None},
]

_WORDS = (
    "garden soil compost seasons orchard printing typography europe river trade maps "
    "astronomy telescope comets climate cities bridges railways music harmony rhythm "
    "nutrition sleep memory language grammar poetry history empire coast tides ocean "
    "volcano glacier forest birds insects bees honey bread coffee tea spices markets "
    "startup pricing referral growth design colour light shadow chess strategy"
).split()
_ACCENTED = ["Café", "Señora", "Crème brûlée", "Zürich", "Ångström", "Fiancée", "Naïve", "São Paulo"]
_EMOJI = ["🌱", "🎧", "📚", "🚀", "🌊"]
BASE_DATE = datetime(2026, 11, 14, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class DemoRow:
    """One synthetic overview with its intended state."""

    account: int  # index into ACCOUNTS
    notebook_id: str
    notebook_title: str
    artifact_id: str
    title: str
    created_at: str
    status: str  # new | saved | saved_but_missing | folder_unreachable | in_progress | failed
    origin: str = "harvest"
    clash: bool = False
    saved_days_ago: int | None = None
    size_bytes: int = 0
    duration_s: float = 0.0


def demo_role(notebook_id: str) -> str:
    """Deterministic demo roles (P2-B): most notebooks owned, some shared as editor or viewer."""
    n = int(notebook_id.rsplit("-", 1)[-1])
    if n % 11 == 4:
        return "editor"
    if n % 13 == 6:
        return "viewer"
    return "owner"


def enabled() -> bool:
    """True when demo mode is switched on."""
    return os.environ.get(ENV_FLAG) == "1"


def row_count() -> int:
    """How many overviews to generate (NLH_DEMO_ROWS, default 2,000)."""
    try:
        return max(10, min(int(os.environ.get(ROWS_ENV, "2000")), 20000))
    except ValueError:
        return 2000


def _title(rng: random.Random, n: int) -> str:
    words = [rng.choice(_WORDS) for _ in range(rng.randint(3, 7))]
    title = " ".join(words).capitalize()
    roll = n % 23
    if roll == 0:
        title = f"{rng.choice(_ACCENTED)} and the {title.lower()}"
    elif roll == 5:
        title = f"{title} {rng.choice(_EMOJI)}"
    elif roll == 11:
        title = (title + " ") * 6  # long title
        title = title.strip()
    return title


def generate(n: int | None = None, seed: int = 42) -> list[DemoRow]:
    """Deterministic synthetic library of n overviews across the demo accounts."""
    n = n or row_count()
    rng = random.Random(seed)
    rows: list[DemoRow] = []
    nb_count = max(3, n // 4)
    notebooks = []
    for i in range(nb_count):
        title = _title(rng, i + 7).title()
        if i % 40 == 3 and notebooks:
            title = notebooks[-1][1]  # two notebooks with the same name
        notebooks.append((f"demo-nb-{i:05d}", title[:90], i % len(ACCOUNTS)))
    statuses = (
        ["new"] * 60 + ["saved"] * 25 + ["saved_but_missing"] * 3 + ["in_progress"] * 4 + ["failed"] * 4
    )
    for k in range(n):
        nb_id, nb_title, acct = notebooks[k % nb_count] if k < nb_count else rng.choice(notebooks)
        created = BASE_DATE - timedelta(days=rng.randint(0, 420), minutes=rng.randint(0, 1440))
        status = rng.choice(statuses)
        if acct == 2 and status in ("saved", "saved_but_missing"):
            status = "folder_unreachable"  # the travel account's drive is unplugged
        title = _title(rng, k)
        if k % 97 == 13 and rows:
            title = rows[-1].title  # duplicate overview title in another place
        saved_days = (
            rng.randint(0, 60) if status in ("saved", "saved_but_missing", "folder_unreachable") else None
        )
        origin = "harvest"
        if status == "saved" and k % 29 == 0:
            origin = "relinked"
        elif status == "saved" and k % 31 == 0:
            origin = "scan"
        rows.append(
            DemoRow(
                account=acct,
                notebook_id=nb_id,
                notebook_title=nb_title,
                artifact_id=f"demo-art-{k:06d}",
                title=title,
                created_at=created.replace(microsecond=0).isoformat(),
                status=status,
                origin=origin,
                clash=status == "saved" and k % 17 == 0,
                saved_days_ago=saved_days,
                size_bytes=rng.randint(4_000_000, 60_000_000) if saved_days is not None else 0,
                duration_s=round(rng.uniform(300, 3900), 2) if saved_days is not None else 0.0,
            )
        )
    return rows


# ---------------------------------------------------------------- activation


def activate() -> Path | None:
    """Switch demo mode on before anything opens the app home. Returns the demo home."""
    if not enabled():
        return None
    home = Path(os.environ.get("NLH_DEMO_HOME") or tempfile.mkdtemp(prefix="nlh-demo-"))
    os.environ["NLH_HOME"] = str(home)
    from nlh import log

    log.reopen()  # demo log lines go to the demo home, never the real app log
    return home


def _tone(dest: Path, seconds: float = 3.0) -> None:
    """A short generated tone as M4A (stands in for a downloaded overview)."""
    from nlh import media, procs

    procs.run(
        [
            media.tool("ffmpeg"),
            "-nostdin",
            "-v",
            "error",
            "-y",
            "-f",
            "lavfi",
            "-i",
            f"sine=frequency=330:duration={seconds}",
            "-ac",
            "1",
            "-c:a",
            "aac",
            "-b:a",
            "64k",
            str(dest),
        ],
        check=True,
        stdin=subprocess.DEVNULL,
    )


SERIES_NOTEBOOK = "demo-series-00001"


def series_listing():
    """A made-up notebook for numbering (D-041), listed newest first as NotebookLM does:
    one overview on its own, then a batch made in the same second whose prompts named parts 1 to 3
    (exact order), then a same-second batch where one prompt named no part (order guessed).
    Expected numbers: Harbour Lights 1; Tides 2, Charts 3, Keepers 4; then 5, 6, 7 guessed."""
    from nlh import adapter

    nb = adapter.Notebook(SERIES_NOTEBOOK, "Demo series: Coast and Sea", None, "owner")
    t0 = BASE_DATE - timedelta(days=3)
    a = (t0 + timedelta(days=1)).isoformat()
    b = (t0 + timedelta(days=2)).isoformat()
    spec = [  # (artifact id, title, created, part), in listing order (newest first)
        ("demo-series-b3", "Storm Season at Sea", b, None),
        ("demo-series-b2", "Fishing Fleets at Dawn", b, 2),
        ("demo-series-b1", "Salt Marsh Birds", b, 1),
        ("demo-series-a2", "Charting the Coast", a, 2),
        ("demo-series-a3", "Lighthouse Keepers", a, 3),
        ("demo-series-a1", "Tides and Harbours", a, 1),
        ("demo-series-00", "Harbour Lights", t0.isoformat(), None),
    ]
    ovs = [
        adapter.AudioOverview(aid, title, nb.id, nb.title, created, "completed", "owner", part, i)
        for i, (aid, title, created, part) in enumerate(spec)
    ]
    return nb, ovs


def seed(ledger, rows: list[DemoRow] | None = None) -> None:
    """Fill a fresh demo ledger: accounts, listings, saved files and attempts."""
    from nlh import adapter, media, naming, paths
    from nlh.server import _dump_listing

    rows = rows if rows is not None else generate()
    home = paths.app_home()
    outputs = [
        home / "demo-output" / "Work",
        home / "demo-output" / "Home",
        home / "unplugged-drive" / "Travel",
    ]
    if os.environ.get("NLH_DEMO_TRAVEL_IN") == "1":  # tests: three accounts that can all harvest (D-049)
        outputs[2].mkdir(parents=True, exist_ok=True)
    outputs[0].mkdir(parents=True, exist_ok=True)
    outputs[1].mkdir(parents=True, exist_ok=True)
    sample = home / "demo-sample.mp3"
    tone = home / "demo-tone.m4a"
    # NLH_DEMO_SAMPLE_S (tests and screenshots of resume playback): a longer sample, and saved rows
    # that record its real size and length, so a saved position is not dropped as a changed file.
    sample_s = float(os.environ.get("NLH_DEMO_SAMPLE_S") or 0)
    _tone(tone, sample_s or 3.0)
    media.convert_to_mp3(tone, sample, media.build_tags("Demo", "Demo", None, "demo", "demo"))
    real = (sample.stat().st_size, media.probe(sample).duration) if sample_s else None
    accts = []
    for i, a in enumerate(ACCOUNTS):
        acct = ledger.add_account(a["profile"], a["label"], a["email"], a["chrome"])
        ledger.update_account(
            acct.id, output_dir=str(outputs[i]), last_status="ok" if i != 1 else "needs_sign_in"
        )
        accts.append(acct)
    # Remembered folders (D-033): the demo folders plus a made-up shared one; the unplugged
    # drive shows as unavailable.
    from nlh import settings as app_settings

    shared = home / "demo-output" / "Shared library"
    shared.mkdir(parents=True, exist_ok=True)
    app_settings.save({"recent_folders": [str(outputs[0]), str(shared), str(outputs[1]), str(outputs[2])]})
    by_account: dict[int, dict[str, tuple]] = {}
    for r in rows:
        nbs = by_account.setdefault(r.account, {})
        role = demo_role(r.notebook_id)
        nb, ovs = nbs.setdefault(
            r.notebook_id, (adapter.Notebook(r.notebook_id, r.notebook_title, None, role), [])
        )
        status = "in_progress" if r.status == "in_progress" else "completed"
        ovs.append(
            adapter.AudioOverview(
                r.artifact_id, r.title, r.notebook_id, r.notebook_title, r.created_at, status, role
            )
        )
    if os.environ.get("NLH_DEMO_SERIES") == "1":  # tests and screenshots of numbering (D-041)
        nb, ovs = series_listing()
        by_account.setdefault(0, {})[nb.id] = (nb, ovs)
    for i, acct in enumerate(accts):
        listing = list(by_account.get(i, {}).values())
        ledger.save_listing(acct.id, _dump_listing(listing))
        ledger.assign_numbers(listing)  # as a fresh read would (D-041)
    for r in rows:
        acct = accts[r.account]
        if r.status in ("saved", "saved_but_missing", "folder_unreachable"):
            folder = outputs[r.account] / naming.folder_name(r.notebook_title)
            name = naming.safe_stem(r.title) + (" (2)" if r.clash else "") + ".mp3"
            path = folder / name
            if r.status == "saved":
                folder.mkdir(parents=True, exist_ok=True)
                if not path.exists():
                    shutil.copyfile(sample, path)
            saved_at = (BASE_DATE - timedelta(days=r.saved_days_ago or 0)).replace(microsecond=0).isoformat()
            with ledger.transaction() as c:
                ledger.record(
                    c,
                    account_id=acct.id,
                    notebook_id=r.notebook_id,
                    artifact_id=r.artifact_id,
                    overview_title=r.title,
                    notebook_title=r.notebook_title,
                    created_at=r.created_at,
                    saved_path=str(path),
                    size_bytes=real[0] if real and r.status == "saved" else r.size_bytes,
                    duration_s=real[1] if real and r.status == "saved" else r.duration_s,
                    sha256="demo",
                    origin=r.origin,
                )
                c.execute("UPDATE harvests SET saved_at = ? WHERE artifact_id = ?", (saved_at, r.artifact_id))
            ledger.record_attempt(
                acct.id, r.artifact_id, "saved", "Saved.", 12.0 + (hash(r.artifact_id) % 20), 40.0
            )
        elif r.status == "failed":
            ledger.record_attempt(acct.id, r.artifact_id, "failed", "Could not reach NotebookLM.", None, 5.0)


# Demo plan answers in the shapes seen in the D-024 spike and their likely variants
# (synthetic text only; the repo is public).
PLAN_SHAPES = [
    # 0: bold count, numbered list, Focus lines, citations
    "Based on the sources, I recommend **3 long audio overviews** so nothing is skipped [1].\n\n"
    "1. **Soil and What Lives In It**\n"
    "   * **Focus:** What soil is made of, how worms and fungi keep it alive, and simple tests [1, 2].\n"
    "   * **Key topics:** texture, organic matter, drainage.\n"
    "2. **Compost From Start to Finish**\n"
    "   * **Focus:** Building a heap, the browns and greens balance, turning and timing [3].\n"
    "3. **Planting Through the Seasons**\n"
    "   * **Focus:** A year in the garden: sowing, mulching, watering and putting beds to rest [4].\n",
    # 1: headings with "Overview n:" and plain Focus lines, no count
    "### Overview 1: How Railways Began\nFocus: early lines, the first engines and who paid for them.\n\n"
    "### Overview 2: Bridges and Tunnels\nFocus: the engineering that crossed rivers and hills.\n",
    # 2: a count in words and a plain numbered list, focus as bullets under some items
    "This notebook splits naturally into four overviews.\n"
    "1. Tides and the moon\n   - why there are two tides a day\n   - spring and neap tides\n"
    "2. Coastal erosion\n3. Life in rock pools\n4. Reading a tide table\n",
    # 3: no list at all
    "The sources are short and closely linked, so one overview would cover them well. "
    "You could ask it to focus on how harmony and rhythm work together.",
]


def install_fake_adapter() -> None:
    """Replace the adapter's network functions with local fakes (demo mode only)."""
    from nlh import adapter, paths
    from nlh.ledger import Ledger

    tone_cache = {}
    downloads = itertools.count(1)

    def list_library(profile_name, on_progress=None):
        led = Ledger()
        time.sleep(float(os.environ.get("NLH_DEMO_LIST_S", "0")))  # tests: a list refresh that takes a while
        acct = led.account_by_profile(profile_name)
        saved = led.load_listing(acct.id) if acct else None
        led.close()
        from nlh.server import _load_listing

        return _load_listing(saved[0]) if saved else []

    def download_overview(profile_name, overview, dest):
        if "glacier" in overview.title.lower():
            # A predictable failure so the queue's failed state and Retry can be seen and tested.
            raise adapter.AdapterError("Could not reach NotebookLM (demo failure for titles with glacier).")
        if os.environ.get("NLH_DEMO_NO_LINK") == "1":  # tests: finished overviews without a link
            raise adapter.NoAudioLink()
        delay = float(os.environ.get("NLH_DEMO_DOWNLOAD_S", "0"))  # tests: a slow download (quit mid-file)
        if delay:
            time.sleep(delay)
        if next(downloads) == int(os.environ.get("NLH_DEMO_RATE_LIMIT_AT", "0")):
            adapter.tell_rate_limit()  # tests: Google asks this download to slow down; the retry works
        if "src" not in tone_cache:
            src = paths.app_home() / "demo-download.m4a"
            _tone(src, 4.0)
            tone_cache["src"] = src
        shutil.copyfile(tone_cache["src"], dest)
        return dest

    def ask_for_plan(profile_name, notebook_id, question):
        # Four recorded answer shapes, picked by notebook so tests can predict them.
        import time as _t

        _t.sleep(float(os.environ.get("NLH_DEMO_ASK_S", "1.2")))
        shape = sum(map(ord, notebook_id)) % 4
        return adapter.PlanAnswer(PLAN_SHAPES[shape])

    generated: dict[str, dict] = {}  # task id -> {notebook_id, title, started}

    def generate_audio(
        profile_name, notebook_id, focus, audio_format="deep_dive", audio_length="default", language="en"
    ):
        # Focus text containing "limit" stands in for Google's usage-limit refusal.
        if "limit" in (focus or "").lower():
            raise adapter.AdapterError(
                "NotebookLM refused because of a usage limit. Studio stops for this account today.", "limit"
            )
        task = f"demo-gen-{len(generated) + 1:04d}-{abs(hash((notebook_id, focus))) % 10000:04d}"
        title = (focus or "Generated overview").split(".")[0][:80].strip() or "Generated overview"
        generated[task] = {
            "notebook_id": notebook_id,
            "title": title,
            "started": __import__("time").monotonic(),
        }
        return adapter.Submitted(task, "pending")

    def list_audio_overviews(profile_name, notebook):
        import time as _t

        gen_s = float(os.environ.get("NLH_DEMO_GEN_S", "6"))
        out = []
        for task, g in generated.items():
            if g["notebook_id"] != notebook.id:
                continue
            done = _t.monotonic() - g["started"] >= gen_s
            out.append(
                adapter.AudioOverview(
                    task,
                    g["title"] if done else notebook.title,  # the real title arrives at completion
                    notebook.id,
                    notebook.title,
                    datetime.now(UTC).replace(microsecond=0).isoformat(),
                    "completed" if done else "in_progress",
                )
            )
        return out

    adapter.ask_for_plan = ask_for_plan
    adapter.generate_audio = generate_audio
    adapter.list_audio_overviews = list_audio_overviews
    adapter.list_library = list_library
    # D-045: demo sessions count as refreshed; NLH_DEMO_NOT_FRESH=1 shows the "not kept fresh" state.
    adapter.keepalive_poke = lambda profile_name: os.environ.get("NLH_DEMO_NOT_FRESH") != "1"

    # D-050: NLH_DEMO_LOOK = ok (default), ended (the first check finds the sign-in ended), offline or
    # limit; NLH_DEMO_LOOK_S makes a check take that long.
    ended = [os.environ.get("NLH_DEMO_LOOK") == "ended"]

    def look(profile_name):
        time.sleep(float(os.environ.get("NLH_DEMO_LOOK_S") or 0))
        kind = os.environ.get("NLH_DEMO_LOOK")
        if kind in ("offline", "limit"):
            raise adapter.AdapterError("Demo.", "no_connection" if kind == "offline" else "limit")
        return not ended[0]

    def open_session(profile_name):
        if ended[0]:
            ended[0] = False  # once: a later check finds it working
            raise adapter.AdapterError(
                "This account's Google sign-in has expired. Use Sign in again.", "needs_sign_in"
            )

    adapter.look = look
    adapter.open_session = open_session
    adapter.freshness = lambda profile_name: None
    adapter.download_overview = download_overview
    adapter.check_session = lambda name: adapter.SessionStatus("ok", "Signed in (demo).", None)
    adapter.login_from_chrome = lambda *a, **k: adapter.SessionStatus("ok", "Signed in (demo).", None)
    adapter.login_interactive = lambda *a, **k: adapter.SessionStatus(
        "ok", "Signed in (demo).", "demo.new@example.com"
    )
    # The own sign-in window (D-029) is available in demo mode on every system; NLH_DEMO_NO_BROWSER=1
    # pretends neither Chrome nor Edge is installed (for the "needs Chrome or Edge" screenshots).
    adapter.interactive_available = lambda: True
    # NLH_DEMO_CHROME_ROUTE=1 or 0 shows the Mac or the Windows add panel on any system (D-047).
    route = os.environ.get("NLH_DEMO_CHROME_ROUTE")
    if route in ("0", "1"):
        adapter.chrome_route_available = lambda: route == "1"
    no_browser = os.environ.get("NLH_DEMO_NO_BROWSER") == "1"
    adapter.signin_browser = lambda: None if no_browser else "chrome"
    adapter.list_chrome_profiles = lambda *a: (
        [adapter.ChromeProfile(a["chrome"] or "Profile 9", a["label"], a["email"]) for a in ACCOUNTS]
        + [adapter.ChromeProfile("Profile 7", "Side project", "demo.side@example.com")]
    )


def prepare() -> None:
    """Activate, seed (once per demo home) and install the fakes."""
    from nlh.ledger import Ledger

    activate()
    led = Ledger()
    try:
        if not led.accounts():
            seed(led)
    finally:
        led.close()
    install_fake_adapter()
