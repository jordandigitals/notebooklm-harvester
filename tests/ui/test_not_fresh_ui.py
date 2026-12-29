"""Honest sign-in status (D-045, D-048), demo mode: the card of an account signed in through the app's own
window says it is not kept fresh, whether the refresh is off (the default) or on and renewing nothing; it
says so in the plain information style. A sign-in that was really renewed, or that ended, does not."""

import json
import os
import time
import urllib.request
from pathlib import Path

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
HINT = "Not kept fresh: this sign-in may end within about 2 hours"
AXE = Path(__file__).resolve().parents[1] / "vendor" / "axe-core" / "axe.min.js"
OLD_LINE = "not being renewed in the background"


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
def off():
    """As installed: the refresh is off."""
    with DemoServer(rows=40) as srv:
        yield srv, srv.api("/api/signins")["not_fresh"][0]


@pytest.fixture(scope="module")
def stale():
    """Switched on; every refresh opens the session and renews nothing."""
    with DemoServer(rows=40, env={"NLH_DEMO_NOT_FRESH": "1", "NLH_KEEPALIVE_TICK_S": "0.3"}) as srv:
        turn_on(srv)
        yield srv, wait_for_poke(srv, "opened, not refreshed")


@pytest.fixture(scope="module")
def fresh():
    """Switched on; every refresh really renews the session."""
    with DemoServer(rows=40, env={"NLH_KEEPALIVE_TICK_S": "0.3"}) as srv:
        turn_on(srv)
        yield srv, wait_for_poke(srv, " refreshed, next")


def turn_on(srv):
    req = urllib.request.Request(
        srv.base + "/api/settings",
        data=json.dumps({"signin_refresh": True}).encode(),
        headers={"X-NLH-Token": srv.token, "Content-Type": "application/json"},
        method="POST",
    )
    urllib.request.urlopen(req, timeout=30).close()


def wait_for_poke(srv, text):
    """The id of the account whose diagnostics line has the text."""
    end = time.time() + 30
    while time.time() < end:
        for line in srv.api("/api/diagnostics")["text"].splitlines():
            if line.startswith("  account ") and text in line:
                return int(line.split()[1].rstrip(":"))
        time.sleep(0.3)
    raise AssertionError(f"no poke result with {text!r}")


def open_page(browser, url, width, scheme="light"):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, bypass_csp=True, color_scheme=scheme)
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
@pytest.mark.parametrize("state", ["off", "stale"])
def test_card_says_not_kept_fresh(browser, request, state, width):
    srv, acct = request.getfixturevalue(state)
    ctx, page = open_page(browser, srv.url + f"&scope={acct}", width)
    hint = page.locator("#account-card .notice-info", has_text=HINT)
    hint.wait_for(timeout=10000)
    assert page.locator("#account-card .notice-warn").count() == 0  # amber is for things to act on
    assert page.locator("#account-card .pill").first.inner_text() == "Signed in"
    assert fits(page, hint)
    if state == "off":
        shot(page, f"card-{width}")
    ctx.close()


@pytest.mark.parametrize("scheme", ["light", "dark"])
def test_the_hint_is_readable(browser, off, scheme):
    """axe-core on the card, contrast included, in both themes."""
    srv, acct = off
    ctx, page = open_page(browser, srv.url + f"&scope={acct}", 1440, scheme)
    page.locator("#account-card .notice-info", has_text=HINT).wait_for(timeout=10000)
    page.add_script_tag(content=AXE.read_text(encoding="utf-8"))
    result = page.evaluate("axe.run('#account-card', {resultTypes: ['violations']})")
    assert [(v["id"], v["impact"]) for v in result["violations"]] == []
    ctx.close()


def test_sign_in_again_carries_no_hint(browser, off):
    srv, _acct = off
    ended = next(a["id"] for a in srv.api("/api/library")["accounts"] if a["status"] == "needs_sign_in")
    ctx, page = open_page(browser, srv.url + f"&scope={ended}", 1440)
    page.wait_for_selector("#account-card .account-card")
    page.wait_for_timeout(800)
    assert page.locator(f"text={HINT}").count() == 0
    shot(page, "card-sign-in-again-1440")
    ctx.close()


@pytest.mark.parametrize("width", [1440, 375, 320])
def test_settings_text(browser, off, width):
    srv, _acct = off
    ctx, page = open_page(browser, srv.url + "&v=settings", width)
    box = page.locator("#signin-refresh")
    box.wait_for(timeout=10000)
    box.evaluate("e => e.closest('.set-card').scrollIntoView({block: 'center'})")
    assert not box.is_checked()
    assert fits(page, page.locator(".set-card", has=box))
    assert page.locator(f"text={OLD_LINE}").count() == 0
    shot(page, f"settings-{width}")
    ctx.close()


def test_no_hint_when_sign_ins_are_renewed(browser, fresh):
    srv, acct = fresh
    assert acct not in srv.api("/api/signins")["not_fresh"]
    ctx, page = open_page(browser, srv.url + f"&scope={acct}", 1440)
    page.wait_for_timeout(800)
    assert page.locator(f"text={HINT}").count() == 0
    ctx.close()
