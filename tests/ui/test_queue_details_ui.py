"""The harvest queue while it runs (demo mode, slowed downloads): the count moves as items finish,
and the Details list keeps its place. The queue is redrawn every poll, which used to throw the list
back to the top (seen by the owner in the app window) and showed "0 of 12 done" until the end."""

import os
import re

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
LIST = "section.job .job-items"


@pytest.fixture(scope="module")
def server():
    with DemoServer(rows=600, env={"NLH_DEMO_DOWNLOAD_S": "1.2"}) as srv:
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


def done_count(page) -> int:
    m = re.match(r"(\d+) of \d+ done", page.locator("section.job .job-sum").inner_text())
    return int(m.group(1)) if m else -1


def test_count_moves_and_details_list_keeps_its_place(browser, server):
    work = next(a["id"] for a in server.api("/api/library")["accounts"] if a["label"] == "Work account")
    ctx = browser.new_context(viewport={"width": 1280, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(server.url + f"&acct={work}&status=new")
    page.wait_for_selector("body[data-ready='1']")
    page.click("#sel-new")
    page.click("#sel-harvest")
    if page.locator("dialog[open]").count():
        page.locator("dialog[open] .btn-primary").click()
    page.wait_for_selector("section.job button:has-text('Stop')", timeout=15000)
    toggle = page.locator("section.job .job-toggle")
    if toggle.get_attribute("aria-expanded") != "true":
        toggle.click()
    page.wait_for_selector(LIST)
    total = page.locator(f"{LIST} li[data-id]").count()
    assert total >= 8, total  # enough items for the list to scroll

    # 1. The count moves while the job runs (it read "0 of N done" until the end).
    page.wait_for_function(
        "() => /^[1-9]\\d* of \\d+ done/.test(document.querySelector('section.job .job-sum').textContent)",
        timeout=30000,
    )
    assert page.locator("section.job button:has-text('Stop')").count() == 1  # still running

    # 2. Until the user scrolls, the list follows the item being worked on.
    page.wait_for_function(
        f"() => {{ const l = document.querySelector('{LIST}'); "
        "return l && l.scrollHeight > l.clientHeight; }"
    )
    page.wait_for_function(
        "() => { const t = document.querySelector('section.job .job-sum').textContent; "
        "return parseInt(t, 10) >= 5; }",
        timeout=60000,
    )
    page.wait_for_timeout(900)
    assert page.evaluate(f"document.querySelector('{LIST}').scrollTop") > 0

    # 3. Once the user scrolls the list, the redraws keep their place.
    box = page.locator(LIST).bounding_box()
    page.mouse.move(box["x"] + box["width"] / 2, box["y"] + box["height"] / 2)
    page.mouse.wheel(0, -2000)
    page.wait_for_timeout(300)
    page.mouse.wheel(0, 60)
    page.wait_for_timeout(300)
    mine = page.evaluate(f"document.querySelector('{LIST}').scrollTop")
    assert mine > 0
    before = done_count(page)
    page.wait_for_timeout(2200)  # three redraws or more
    assert abs(page.evaluate(f"document.querySelector('{LIST}').scrollTop") - mine) <= 2
    assert done_count(page) >= before

    page.locator("section.job button:has-text('Stop')").click()
    page.wait_for_selector("section.job button:has-text('Clear finished')", timeout=60000)
    assert not errors, errors
    ctx.close()
