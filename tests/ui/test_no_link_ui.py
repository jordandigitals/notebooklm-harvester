"""An overview NotebookLM gives no download link for: the queue says it will try again, and Stop
ends the wait at once instead of after it (demo mode)."""

import os

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")


@pytest.fixture(scope="module")
def server():
    with DemoServer(rows=60, env={"NLH_DEMO_NO_LINK": "1"}) as srv:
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


def _shot(page, name):
    """Save a picture for the report when NLH_SHOTS names a folder."""
    if os.environ.get("NLH_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["NLH_SHOTS"], f"{name}.png"))


@pytest.mark.parametrize("width", [1440, 375])
def test_waits_for_a_link_and_stop_ends_the_wait(browser, server, width):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    work = next(a["id"] for a in server.api("/api/library")["accounts"] if a["label"] == "Work account")
    lib = server.api("/api/library")
    row = next(
        r
        for r in lib["rows"]
        if r["status"] == "new" and r["account_id"] == work and "acier" not in r["title"]
    )
    page.goto(server.url + f"&acct={work}&status=new")
    page.wait_for_selector("body[data-ready='1']")
    page.evaluate(
        """([key, item]) => fetch('/api/harvest', {method: 'POST',
             headers: {'X-NLH-Token': key, 'Content-Type': 'application/json'},
             body: JSON.stringify({items: [item]})})""",
        [server.token, {"account_id": work, "artifact_id": row["artifact_id"]}],
    )
    page.reload()
    page.wait_for_selector("body[data-ready='1']")
    page.wait_for_selector("section.job button:has-text('Stop')", timeout=15000)
    # The saved "Details open" setting can arrive just after the page is ready: open it, and check.
    for _ in range(3):
        if page.locator("section.job .job-toggle").get_attribute("aria-expanded") != "true":
            page.locator("section.job .job-toggle").click()
        page.wait_for_timeout(1200)
    assert page.locator("section.job .job-toggle").get_attribute("aria-expanded") == "true"
    page.wait_for_selector("section.job :text('Trying again shortly')", timeout=15000)
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    msg = page.locator("section.job .job-items .jh > span:last-child").first
    assert msg.evaluate("e => e.scrollWidth <= e.clientWidth")  # not cut off, on a phone either
    _shot(page, f"waiting-{width}")
    page.locator("section.job button:has-text('Stop')").first.click()
    page.wait_for_selector("section.job :text('Nothing was saved')", timeout=10000)  # not after 30 s
    page.wait_for_selector("section.job button:has-text('Clear finished')", timeout=10000)
    # What Stop left out is not "done": the line and Details say the same.
    assert page.inner_text("section.job .job-sum").startswith("0 of 1 done")
    assert page.inner_text("section.job .job-details > p").startswith("0 of 1 done")
    over = page.locator("section.job").evaluate(
        """c => { const r = c.getBoundingClientRect().right;
             return [...c.querySelectorAll(`.job-head, .job-head > *, .job-actions > *,
                 .bar, .job-details, .job-items li`)]
               .filter(e => e.getBoundingClientRect().right > r).map(e => e.className); }"""
    )
    assert over == []  # nothing runs past the card's edge
    _shot(page, f"stopped-{width}")
    ctx.close()
