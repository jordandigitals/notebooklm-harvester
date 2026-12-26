"""Honest sign-in status (D-045), demo mode: when the background refresh renews nothing, the account
card and Settings say so in plain words, on a phone width too; when it does renew, neither shows."""

import os
import time

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
HINT = "Not kept fresh: this sign-in may end within about 2 hours"
LINE = "These sign-ins are not being renewed in the background; they still last about 2 hours."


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


@pytest.fixture(scope="module")
def stale():
    """Every refresh opens the session and renews nothing."""
    with DemoServer(rows=40, env={"NLH_DEMO_NOT_FRESH": "1", "NLH_KEEPALIVE_TICK_S": "0.3"}) as srv:
        yield srv, wait_for_poke(srv, "opened, not refreshed")


@pytest.fixture(scope="module")
def fresh():
    with DemoServer(rows=40, env={"NLH_KEEPALIVE_TICK_S": "0.3"}) as srv:
        yield srv, wait_for_poke(srv, " refreshed, next")


def wait_for_poke(srv, text):
    """The id of the account whose diagnostics line has the text."""
    end = time.time() + 30
    while time.time() < end:
        for line in srv.api("/api/diagnostics")["text"].splitlines():
            if line.startswith("  account ") and text in line:
                return int(line.split()[1].rstrip(":"))
        time.sleep(0.3)
    raise AssertionError(f"no poke result with {text!r}")


def open_page(browser, url, width):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.goto(url)
    page.wait_for_selector("body[data-ready='1']")
    return ctx, page


def shot(page, name):
    """Save a picture for the report when NLH_SHOTS names a folder (its height is the window's)."""
    if os.environ.get("NLH_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["NLH_SHOTS"], f"{name}.png"))


def fits(page, loc):
    return page.evaluate("document.documentElement.scrollWidth <= window.innerWidth") and loc.evaluate(
        "e => { const r = e.getBoundingClientRect(); return r.left >= 0 && r.right <= innerWidth; }"
    )


@pytest.mark.parametrize("width", [1440, 375])
def test_card_says_not_kept_fresh(browser, stale, width):
    srv, acct = stale
    ctx, page = open_page(browser, srv.url + f"&scope={acct}", width)
    hint = page.locator("#account-card .notice-warn", has_text=HINT)
    hint.wait_for(timeout=10000)
    assert page.locator("#account-card .pill").first.inner_text() == "Signed in"
    assert fits(page, hint)
    shot(page, f"card-{width}")
    ctx.close()


@pytest.mark.parametrize("width", [1440, 375])
def test_settings_says_sign_ins_are_not_renewed(browser, stale, width):
    srv, _acct = stale
    ctx, page = open_page(browser, srv.url + "&v=settings", width)
    line = page.locator(".set-card .notice-warn", has_text=LINE)
    line.wait_for(timeout=10000)
    page.locator("#keepalive").evaluate("e => e.closest('.set-card').scrollIntoView({block: 'center'})")
    assert fits(page, line)
    shot(page, f"settings-{width}")
    ctx.close()


def test_nothing_shows_when_sign_ins_are_renewed(browser, fresh):
    srv, acct = fresh
    assert srv.api("/api/signins") == {"not_fresh": []}
    ctx, page = open_page(browser, srv.url + f"&scope={acct}", 1440)
    page.wait_for_timeout(800)
    assert page.locator(f"text={HINT}").count() == 0
    page.goto(srv.url + "&v=settings")
    page.wait_for_selector("#keepalive")
    page.wait_for_timeout(800)
    assert page.locator(f"text={LINE}").count() == 0
    ctx.close()
