"""Session keepalive (D-043) in a real browser, demo mode: the Settings checkbox, the stored
setting, the diagnostics lines and the narrow-screen layout."""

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
def keepalive_on(server):
    """Start and end every test with the setting on (its default)."""
    post(server, "/api/settings", {"keepalive": True})
    yield
    post(server, "/api/settings", {"keepalive": True})


def open_settings(browser, server, width=1440):
    ctx = browser.new_context(viewport={"width": width, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    page.goto(server.url + "&v=settings")
    page.wait_for_selector("#keepalive")
    return ctx, page


def test_keepalive_checkbox_is_on_by_default(browser, server, keepalive_on):
    ctx, page = open_settings(browser, server)
    assert page.is_checked("#keepalive")
    ctx.close()


def test_unchecking_and_checking_stores_the_setting(browser, server, keepalive_on):
    ctx, page = open_settings(browser, server)
    page.uncheck("#keepalive")
    page.wait_for_timeout(500)
    assert server.api("/api/settings")["keepalive"] is False
    page.check("#keepalive")
    page.wait_for_timeout(500)
    assert server.api("/api/settings")["keepalive"] is True
    ctx.close()


def test_diagnostics_reports_state_and_account_ids_only(server, keepalive_on):
    text = server.api("/api/diagnostics")["text"]
    assert "Keep sign-ins fresh: on" in text
    account_lines = [ln for ln in text.splitlines() if ln.startswith("  account ")]
    assert account_lines
    assert not any("@" in ln for ln in account_lines)
    post(server, "/api/settings", {"keepalive": False})
    assert "Keep sign-ins fresh: off" in server.api("/api/diagnostics")["text"]


def test_sign_ins_section_fits_at_375px(browser, server, keepalive_on):
    ctx, page = open_settings(browser, server, width=375)
    assert "Ask Google to refresh sign-ins while the app is open" in page.locator("body").inner_text()
    assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
    ctx.close()
