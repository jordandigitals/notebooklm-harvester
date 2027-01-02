"""Overview numbering (D-041) in a real browser, demo mode with the made-up series notebook.

Checks the stored result too: the MP3 names on disk after a harvest with the {number} template,
and the numbers the server returns. Expected (nlh.demo.series_listing): Harbour Lights 01;
Tides and Harbours 02, Charting the Coast 03, Lighthouse Keepers 04 (parts in the prompts);
Salt Marsh Birds 05, Fishing Fleets at Dawn 06, Storm Season at Sea 07 (guessed: one prompt had no part).
"""

import json
import os
import time
import urllib.request
from pathlib import Path

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
ORDER = [
    ("Harbour Lights", 1, False),
    ("Tides and Harbours", 2, False),
    ("Charting the Coast", 3, False),
    ("Lighthouse Keepers", 4, False),
    ("Salt Marsh Birds", 5, True),
    ("Fishing Fleets at Dawn", 6, True),
    ("Storm Season at Sea", 7, True),
]
TEMPLATE = "{notebook}/{number} - {title}"


@pytest.fixture(scope="module")
def server():
    with DemoServer(rows=40, env={"NLH_DEMO_SERIES": "1"}) as srv:
        yield srv


@pytest.fixture(scope="module")
def browser():
    with pw.sync_playwright() as p:
        kw = {"headless": True}
        if CHANNEL == "chrome":
            kw.update(channel="chrome", args=["--use-mock-keychain", "--password-store=basic"])
        try:
            b = p.chromium.launch(**kw)
        except Exception as exc:
            pytest.skip(f"no browser for UI tests: {exc}")
        yield b
        b.close()


def post(srv, path, data):
    req = urllib.request.Request(
        srv.base + path,
        data=json.dumps(data).encode(),
        headers={"X-NLH-Token": srv.token, "Content-Type": "application/json"},
        method="POST",
    )
    return json.load(urllib.request.urlopen(req, timeout=30))


def series_rows(srv):
    return [r for r in srv.api("/api/library")["rows"] if r["notebook_id"] == "demo-series-00001"]


def test_server_numbers_match_the_series(server):
    got = sorted((r["number"], r["title"], r["number_guessed"]) for r in series_rows(server))
    assert got == [(n, t, g) for t, n, g in ORDER]


def test_harvest_with_number_template_names_files_on_disk(server):
    post(server, "/api/settings", {"naming_template": TEMPLATE})
    rows = series_rows(server)
    by_title = {r["title"]: r for r in rows}
    want = ["Lighthouse Keepers", "Salt Marsh Birds"]
    job = post(
        server,
        "/api/harvest",
        {
            "items": [
                {"account_id": by_title[t]["account_id"], "artifact_id": by_title[t]["artifact_id"]}
                for t in want
            ]
        },
    )["jobs"][0]
    for _ in range(120):
        state = server.api(f"/api/jobs/{job['id']}")["state"]
        if state not in ("queued", "running"):
            break
        time.sleep(0.5)
    assert state == "done", state
    saved = {r["title"]: r for r in series_rows(server) if r["status"] == "saved"}
    for t in want:
        p = Path(saved[t]["saved_path"])
        assert p.exists() and p.parent.name == "Demo series Coast and Sea"
    assert Path(saved["Lighthouse Keepers"]["saved_path"]).name == "04 - Lighthouse Keepers.mp3"
    assert Path(saved["Salt Marsh Birds"]["saved_path"]).name == "05 - Salt Marsh Birds.mp3"


def test_library_notebook_order_badges_and_guessed_line(browser, server):
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(server.url)
    page.wait_for_selector("body[data-ready='1']")
    page.click("[data-scope=all]")
    page.select_option("#sort", "number")
    page.fill("#q", "Coast and Sea")
    page.wait_for_timeout(500)
    titles = page.locator("#vlist .vrow .rtitle").all_inner_texts()[: len(ORDER)]
    assert titles == [f"{n:02d}{t}" for t, n, _g in ORDER] or titles == [
        f"{n:02d} {t}" for t, n, _g in ORDER
    ], titles
    # A guessed one says so in its details; an exact one does not.
    page.locator("#vlist .vrow .rbody", has_text="Salt Marsh Birds").click()
    page.wait_for_selector("#drawer .drawer-number")
    assert "Order inside this batch was guessed" in page.locator("#drawer .drawer-number").inner_text()
    assert "05" in page.locator("#drawer .drawer-number").inner_text()
    page.keyboard.press("Escape")
    page.locator("#vlist .vrow .rbody", has_text="Tides and Harbours").click()
    page.wait_for_selector("#drawer .drawer-number")
    assert "guessed" not in page.locator("#drawer .drawer-number").inner_text()
    assert not errors, errors
    ctx.close()


def test_history_notebook_order(browser, server):
    rows = server.api("/api/history/page?sort=number_asc&q=Coast")["rows"]
    assert [(r["number"], r["title"]) for r in rows][:2] == [
        (4, "Lighthouse Keepers"),
        (5, "Salt Marsh Birds"),
    ]
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.goto(server.url)
    page.wait_for_selector("body[data-ready='1']")
    page.click(".tab[data-view='history']")
    page.wait_for_selector(".htable tbody tr")
    page.select_option("select:has(option[value='number_asc'])", "number_asc")
    page.wait_for_timeout(600)
    texts = page.locator(".htable tbody tr .ht").all_inner_texts()
    assert any(t.replace(" ", "").startswith("04Lighthouse") for t in texts), texts
    ctx.close()


def test_settings_checkbox_turns_numbering_on_and_off(browser, server):
    """Jordan's request (2026-11-30): numbering on or off in one click, stored in the template."""
    post(server, "/api/settings", {"naming_template": "{notebook}/{title}"})
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.goto(server.url + "&v=settings")
    page.wait_for_selector("#number-files")
    assert not page.is_checked("#number-files")
    page.check("#number-files")
    page.wait_for_timeout(500)
    assert server.api("/api/settings")["naming_template"] == "{notebook}/{number} - {title}"
    assert "07 - " in page.locator(".preview").inner_text()
    page.uncheck("#number-files")
    page.wait_for_timeout(500)
    assert server.api("/api/settings")["naming_template"] == "{notebook}/{title}"
    ctx.close()
