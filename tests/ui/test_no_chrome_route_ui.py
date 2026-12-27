"""D-047 in a real browser (demo mode): on Windows the add panel has no Chrome-profile route, and an
account that came from Chrome says what to do. The route is switched off, so this runs on every system."""

from pathlib import Path

import pytest

from tests.ui.demo_server import DemoServer
from tests.ui.test_signin_ui import browser, open_add  # noqa: F401 (browser is a fixture)

pytest.importorskip("playwright.sync_api")
AXE = Path(__file__).resolve().parents[1] / "vendor" / "axe-core" / "axe.min.js"
CARD = "This account was added from Chrome. Press Sign in again to sign in through the app's own window."


@pytest.fixture(scope="module")
def server():
    with DemoServer(rows=50, env={"NLH_DEMO_CHROME_ROUTE": "0"}) as srv:
        yield srv


def axe_problems(page, where):
    page.add_script_tag(content=AXE.read_text(encoding="utf-8"))
    result = page.evaluate("(w) => axe.run(w, {resultTypes: ['violations']})", where)
    return [v["id"] for v in result["violations"] if v["impact"] in ("serious", "critical")]


@pytest.mark.parametrize("width", [320, 375, 1440])
def test_add_panel_has_only_the_own_window(browser, server, width):  # noqa: F811
    page = open_add(browser, server, width)
    assert page.locator("#signin-add").is_visible()
    assert page.locator("#chrome-toggle").is_hidden() and page.locator("#add-chrome").is_hidden()
    assert "Chrome profile instead" not in page.inner_text("#add-panel")
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
    assert axe_problems(page, "#sidebar") == []
    page.context.close()


@pytest.mark.parametrize("width", [320, 375, 1440])
def test_card_of_a_chrome_account_says_what_to_do(browser, server, width):  # noqa: F811
    page = open_add(browser, server, width)
    page.locator("#acct-list .acct", has_text="Sign in again").first.click()
    page.wait_for_selector("#account-card .notice")
    assert CARD in page.locator("#account-card .notice").all_inner_texts()
    assert page.locator("#account-card button", has_text="Sign in again").is_visible()
    assert not page.evaluate("document.documentElement.scrollWidth > window.innerWidth")
    assert axe_problems(page, "#account-card") == []
    page.context.close()


def test_card_says_nothing_with_the_route_on(browser):  # noqa: F811
    with DemoServer(rows=20, env={"NLH_DEMO_CHROME_ROUTE": "1"}) as srv:
        page = open_add(browser, srv)
        page.locator("#acct-list .acct", has_text="Sign in again").first.click()
        page.wait_for_selector("#account-card .head")
        assert CARD not in page.inner_text("#account-card")
        page.context.close()
