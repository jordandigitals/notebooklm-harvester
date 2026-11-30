"""Overview numbering (D-041): order, stability, late discovery, ties, the {number} token, schema v6.

Every check reads the stored numbers (or the file on disk), not only what the page shows.
"""

import sqlite3

import pytest
from conftest import needs_ffmpeg

from nlh import harvest, naming, numbering, settings
from nlh import ledger as ledger_mod
from nlh.adapter import AudioOverview, Notebook

NB = Notebook("nb-1", "Two Works", None, "owner")


def ov(aid, created, part=None, index=0, nb=NB):
    return AudioOverview(aid, f"Title {aid}", nb.id, nb.title, created, "completed", nb.role, part, index)


def stored(led, nb_id="nb-1") -> dict:
    rows = led.conn.execute(
        "SELECT artifact_id, number, guessed, out_of_order FROM overview_numbers WHERE notebook_id = ? "
        "ORDER BY number",
        (nb_id,),
    ).fetchall()
    return {r["artifact_id"]: (r["number"], bool(r["guessed"]), bool(r["out_of_order"])) for r in rows}


# ---------------------------------------------------------------- parsing and width


@pytest.mark.parametrize(
    "prompt,part",
    [
        ("Part 3: Attributes of Scripture's God", 3),
        ("episode 2 - Holiness (Chapters 8 to 13)", 2),  # episode wins over the chapter
        ("Cover chapter 14 only", 14),
        ("Part #4 of the series", 4),
        ("A deep dive into grace", None),
        ("", None),
        (None, None),
    ],
)
def test_parse_part(prompt, part):
    assert numbering.parse_part(prompt) == part


def test_width_two_digits_then_three():
    assert [numbering.width(n) for n in (1, 9, 10, 99, 100, 123)] == ["01", "09", "10", "99", "100", "123"]


# ---------------------------------------------------------------- order and stability (G1)


def test_numbers_follow_creation_order_not_listing_order(ledger):
    listing = [
        (
            NB,
            [
                ov("c", "2026-11-03T10:00:00+00:00", index=0),
                ov("a", "2026-11-01T10:00:00+00:00", index=1),
                ov("b", "2026-11-02T10:00:00+00:00", index=2),
            ],
        )
    ]
    assert ledger.assign_numbers(listing) == 3
    assert stored(ledger) == {"a": (1, False, False), "b": (2, False, False), "c": (3, False, False)}


def test_numbers_never_change_and_a_deleted_number_is_retired(ledger):
    first = [ov("a", "2026-11-01T10:00:00+00:00"), ov("b", "2026-11-02T10:00:00+00:00")]
    ledger.assign_numbers([(NB, first)])
    # "a" deleted in NotebookLM; a newer "c" appears: c takes 3, b keeps 2, 1 is never given again.
    ledger.assign_numbers(
        [(NB, [ov("b", "2026-11-02T10:00:00+00:00"), ov("c", "2026-11-04T10:00:00+00:00")])]
    )
    assert stored(ledger) == {"a": (1, False, False), "b": (2, False, False), "c": (3, False, False)}
    assert ledger.assign_numbers([(NB, [ov("b", "2026-11-02T10:00:00+00:00")])]) == 0  # nothing new


def test_late_discovery_takes_the_next_number_marked_out_of_order(ledger):
    ledger.assign_numbers(
        [(NB, [ov("a", "2026-11-01T10:00:00+00:00"), ov("c", "2026-11-05T10:00:00+00:00")])]
    )
    # An overview made between them shows up only now (it was in progress, or another account saw it).
    ledger.assign_numbers([(NB, [ov("b", "2026-11-03T10:00:00+00:00")])])
    assert stored(ledger) == {"a": (1, False, False), "c": (2, False, False), "b": (3, False, True)}
    assert ledger.number_stats()["out_of_order"] == 1


def test_numbers_are_per_notebook(ledger):
    other = Notebook("nb-2", "Other", None, "owner")
    ledger.assign_numbers(
        [
            (NB, [ov("a", "2026-11-01T10:00:00+00:00")]),
            (other, [ov("x", "2026-10-01T10:00:00+00:00", nb=other)]),
        ]
    )
    assert ledger.number_of("a") == 1 and ledger.number_of("x") == 1


# ---------------------------------------------------------------- ties (condition B)

SAME = "2026-11-25T03:30:30+00:00"


def test_tie_ordered_by_parts_when_every_member_has_one(ledger):
    group = [
        ov("p3", SAME, part=3, index=0),
        ov("p1", SAME, part=1, index=1),
        ov("p2", SAME, part=2, index=2),
    ]
    ledger.assign_numbers([(NB, group)])
    assert stored(ledger) == {"p1": (1, False, False), "p2": (2, False, False), "p3": (3, False, False)}


def test_tie_with_a_missing_part_uses_listing_order_and_is_guessed(ledger):
    # Listed newest first (the newer single item comes first), so the tie is read in reverse listing order.
    listing = [
        ov("newer", "2026-11-26T08:00:00+00:00", index=0),
        ov("x", SAME, part=2, index=1),
        ov("y", SAME, part=None, index=2),
        ov("z", SAME, part=1, index=3),
    ]
    ledger.assign_numbers([(NB, listing)])
    assert stored(ledger) == {
        "z": (1, True, False),
        "y": (2, True, False),
        "x": (3, True, False),
        "newer": (4, False, False),
    }
    assert ledger.number_stats()["guessed"] == 3


def test_tie_in_oldest_first_listing_keeps_listing_order():
    items = [
        ov("old", "2026-11-01T00:00:00+00:00", index=0),
        ov("t1", SAME, index=1),
        ov("t2", SAME, index=2),
    ]
    assert not numbering.newest_first(items)
    order = numbering.order_new(items, numbering.newest_first(items))
    assert [(o.artifact_id, g) for o, g in order] == [("old", False), ("t1", True), ("t2", True)]


def test_duplicate_parts_in_a_tie_count_as_guessed():
    items = [ov("a", SAME, part=1, index=0), ov("b", SAME, part=1, index=1)]
    assert all(g for _o, g in numbering.order_new(items))


# ---------------------------------------------------------------- template (condition D)


def test_template_number_token_and_without_a_number():
    kw = {"notebook": "Two Works", "title": "On Grace", "date": "2026-11-14", "account": "Work"}
    assert naming.render_template("{notebook}/{number} - {title}", number=7, **kw) == (
        "Two Works",
        "07 - On Grace",
    )
    assert naming.render_template("{notebook}/{number} - {title}", number=123, **kw)[1] == "123 - On Grace"
    assert naming.render_template("{notebook}/{number} - {title}", number=None, **kw)[1] == "On Grace"
    assert naming.render_template("{number}_{title}", number=None, **kw) == (None, "On Grace")


def test_validate_template_accepts_number():
    assert settings.validate_template("{notebook}/{number} - {title}") == "{notebook}/{number} - {title}"
    with pytest.raises(settings.SettingsError, match=r"\{number\}"):
        settings.validate_template("{notebook}/{nmbr} {title}")


def test_numbered_name_clash_gets_a_suffix_never_an_overwrite(tmp_path):
    kw = {"notebook": "N", "title": "T", "date": "2026-11-14", "account": "Work", "number": 3}
    first = naming.template_target(tmp_path, "{notebook}/{number} - {title}", **kw)
    first.write_bytes(b"x")
    second = naming.template_target(tmp_path, "{notebook}/{number} - {title}", **kw)
    assert first.name == "03 - T.mp3" and second.name == "03 - T (2).mp3"
    assert first.read_bytes() == b"x"


class FakeDownloader:
    def __init__(self, src):
        import shutil

        self.src, self.calls, self.copy = src, 0, shutil.copyfile

    def __call__(self, profile, overview, dest):
        self.calls += 1
        self.copy(self.src, dest)
        return dest


@needs_ffmpeg
def test_harvest_saves_numbered_name_and_stays_keyed_on_the_id(ledger, tmp_path, sample_m4a):
    acct = ledger.add_account("p1", "L")
    out = tmp_path / "out"
    out.mkdir()
    items = [ov("a1", "2026-11-01T10:00:00+00:00"), ov("a2", "2026-11-02T10:00:00+00:00")]
    ledger.assign_numbers([(NB, items)])
    dl = FakeDownloader(sample_m4a)
    tpl = "{notebook}/{number} - {title}"
    r = harvest.harvest_one(ledger, acct, items[1], out, downloader=dl, template=tpl)
    assert r.outcome == "saved"
    assert (out / "Two Works" / "02 - Title a2.mp3").exists()  # the file on disk
    assert ledger.harvest("a2").saved_path.endswith("02 - Title a2.mp3")  # the ledger row
    # Idempotent on the overview's id: a different template later does not save it again.
    r2 = harvest.harvest_one(ledger, acct, items[1], out, downloader=dl, template="{title}")
    assert r2.outcome == "skipped" and dl.calls == 1


# ---------------------------------------------------------------- schema v6 (condition E)


def test_v6_copy_taken_once_and_numbers_table_added(home):
    led = ledger_mod.Ledger()
    led.add_account("p1", "L")
    led.close()
    c = sqlite3.connect(led.path)
    c.execute("DROP TABLE overview_numbers")  # as a v5 ledger with rows
    c.execute("PRAGMA user_version = 5")
    c.commit()
    c.close()
    led = ledger_mod.Ledger()
    try:
        assert led.numbers_ok and led.conn.execute("PRAGMA user_version").fetchone()[0] == 6
        copy = led.backup_v6_path()
        assert copy.exists() and copy.name == "ledger-before-v6.db"
    finally:
        led.close()
    c = sqlite3.connect(copy)
    assert c.execute("PRAGMA user_version").fetchone()[0] == 5
    assert not c.execute("SELECT 1 FROM sqlite_master WHERE name = 'overview_numbers'").fetchone()
    assert c.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 1
    c.close()


def test_failed_v6_copy_leaves_numbering_off_and_the_app_starts(home, monkeypatch):
    led = ledger_mod.Ledger()
    led.add_account("p1", "L")
    led.close()
    c = sqlite3.connect(led.path)
    c.execute("DROP TABLE overview_numbers")
    c.execute("PRAGMA user_version = 5")
    c.commit()
    c.close()

    def fail(self, target):
        raise OSError("disk full")

    monkeypatch.setattr(ledger_mod.Ledger, "_copy_to", fail)
    led = ledger_mod.Ledger()
    try:
        assert led.positions_ok and not led.numbers_ok
        assert led.conn.execute("PRAGMA user_version").fetchone()[0] == 5
        assert led.assign_numbers([(NB, [ov("a", "2026-11-01T10:00:00+00:00")])]) == 0
        assert led.numbers() == {} and led.number_of("a") is None
        assert led.number_stats() == {"available": False}
        # Notebook order falls back to the notebook sort instead of failing.
        assert led.history_page({}, "number_asc") == ([], 0)
    finally:
        led.close()
    assert not led.backup_v6_path().exists()
