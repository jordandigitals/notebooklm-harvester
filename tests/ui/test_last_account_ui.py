"""The Library reopens on the account the person was last in (Jordan, 2026-12-27), demo mode: also after
the app restarts, with "All accounts" remembered the same way, and never on another account when the
remembered one is gone. Studio still starts with no account chosen (D-025)."""

import json
import os
import shutil
import tempfile
import urllib.request

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")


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


@pytest.fixture
def home():
    path = tempfile.mkdtemp(prefix="nlh-ui-last-")
    yield path
    shutil.rmtree(path, ignore_errors=True)


def save(srv, update):
    req = urllib.request.Request(
        srv.base + "/api/settings",
        data=json.dumps(update).encode(),
        headers={"X-NLH-Token": srv.token, "Content-Type": "application/json"},
    )
    urllib.request.urlopen(req, timeout=30).close()


def open_app(browser, srv, width=1440):
    """A new browser each time: nothing is carried over in the address or the browser."""
    page = browser.new_context(viewport={"width": width, "height": 900}, bypass_csp=True).new_page()
    page.goto(srv.url)
    page.wait_for_selector("body[data-ready='1']")
    return page


def shot(page, name):
    if os.environ.get("NLH_SHOTS"):
        page.screenshot(path=os.path.join(os.environ["NLH_SHOTS"], f"{name}.png"))


def state(page):
    s = page.evaluate("window.__nlhTest.state()")
    return s["scope"], s["account"]


def choose(page, label):
    if page.locator("#sidebar-open").is_visible():
        page.locator("#sidebar-open").click()
    with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
        page.locator("#acct-list button.acct", has_text=label).click()


@pytest.mark.parametrize("width", [1440, 375])
def test_reopens_on_the_last_account_after_a_restart(browser, home, width):
    with DemoServer(rows=60, home=home) as srv:
        accounts = srv.api("/api/library")["accounts"]
        last = accounts[-1]
        assert last["id"] != accounts[0]["id"]
        page = open_app(browser, srv, width)
        assert state(page)[0] == "all"  # the first time
        shot(page, f"first-open-{width}")
        choose(page, last["label"])
        page.context.close()
    with DemoServer(rows=60, home=home) as srv:
        page = open_app(browser, srv, width)
        assert state(page) == ("account", last["id"])
        assert last["label"] in page.locator("#acct-list [aria-current='true']").text_content()
        assert page.locator("[data-scope='account']").get_attribute("aria-pressed") == "true"
        shot(page, f"reopened-{width}")
        page.context.close()


def test_all_accounts_default_view_and_a_removed_account(browser, home):
    with DemoServer(rows=60, home=home) as srv:
        last = srv.api("/api/library")["accounts"][-1]
        page = open_app(browser, srv)
        choose(page, last["label"])
        with page.expect_response(lambda r: r.url.endswith("/api/settings") and r.request.method == "POST"):
            page.locator("[data-scope='all']").click()
        page.context.close()

        # Left on all accounts: opens there, and "This account" still means the last one.
        page = open_app(browser, srv)
        assert state(page) == ("all", last["id"])
        page.context.close()

        # A default view still applies on top of the remembered account.
        save(srv, {"library_scope": "account", "default_view": "New to harvest"})
        page = open_app(browser, srv)
        assert state(page) == ("account", last["id"])
        assert page.evaluate("window.__nlhTest.state().filters.status") == ["new"]
        page.context.close()

        # The remembered account is gone: all accounts, not somebody else's.
        save(srv, {"library_account": 999999, "default_view": ""})
        page = open_app(browser, srv)
        assert state(page)[0] == "all"
        page.context.close()
