"""Sign-in refresh (D-043, off by default since D-048) in a real browser, demo mode: the Settings
checkbox, the stored setting, the diagnostics lines and the narrow-screen layout."""

import json
import os
import urllib.request

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")


@pytest.fixture(scope="module")
def server():
    with DemoServer(rows=40) as srv:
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


@pytest.fixture()
def refresh_off(server):
    """End every test with the setting off (its default)."""
    yield
    post(server, "/api/settings", {"signin_refresh": False})


def open_settings(browser, server, width=1440):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.goto(server.url + "&v=settings")
    page.wait_for_selector("#signin-refresh")
    return ctx, page


def test_refresh_checkbox_is_off_by_default(browser, server, refresh_off):
    assert server.api("/api/settings")["signin_refresh"] is False
    ctx, page = open_settings(browser, server)
    assert not page.is_checked("#signin-refresh")
    ctx.close()


def test_checking_and_unchecking_stores_the_setting(browser, server, refresh_off):
    ctx, page = open_settings(browser, server)
    page.check("#signin-refresh")
    page.wait_for_selector("text=They may still end after about 2 hours.")
    assert server.api("/api/settings")["signin_refresh"] is True
    page.reload()
    page.wait_for_selector("#signin-refresh")
    assert page.is_checked("#signin-refresh")
    page.uncheck("#signin-refresh")
    page.wait_for_selector("text=The app no longer asks Google to refresh your sign-ins.")
    assert server.api("/api/settings")["signin_refresh"] is False
    ctx.close()


def test_diagnostics_reports_state_and_account_ids_only(server, refresh_off):
    text = server.api("/api/diagnostics")["text"]
    assert "Background sign-in refresh: off" in text and "\n  account " not in text
    post(server, "/api/settings", {"signin_refresh": True})
    text = server.api("/api/diagnostics")["text"]
    assert "Background sign-in refresh: on" in text
    account_lines = [ln for ln in text.splitlines() if ln.startswith("  account ")]
    assert account_lines
    assert not any("@" in ln for ln in account_lines)


@pytest.mark.parametrize("width", [320, 375])
def test_sign_ins_section_fits_on_a_phone_width(browser, server, refresh_off, width):
    ctx, page = open_settings(browser, server, width=width)
    assert (
        "Off by default. This refresh has not been seen to extend sign-ins"
        in page.locator("body").inner_text()
    )
    assert "Ask Google to refresh sign-ins while the app is open" in page.locator("body").inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    ctx.close()
