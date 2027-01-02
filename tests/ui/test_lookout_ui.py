"""Sign-in checks on the screen (D-050), demo mode: the card changes to Sign in again without a button, what
each state says, the slow-down sentence, the Settings switch, and no sideways scroll at 320 px."""

import os
import re
from pathlib import Path

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
AXE = Path(__file__).resolve().parents[1] / "vendor" / "axe-core" / "axe.min.js"
SHOTS = os.environ.get("NLH_SHOTS")  # a folder: also save the pictures for the report
ENDED = "The Google sign-in has ended. Press Sign in again."
SLOW = "Google asked us to slow down, so the app stopped checking sign-ins."
CHECKED = re.compile(r"^Checked \d\d:\d\d$")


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


def open_card(browser, srv, width=1440):
    """The page on the one demo account that the checks are for."""
    aid = srv.api("/api/signins")["not_fresh"][0]
    page = browser.new_page(viewport={"width": width, "height": 900}, bypass_csp=True)
    page.goto(f"{srv.url}&scope={aid}")
    page.wait_for_selector("body[data-ready='1']")
    page.wait_for_selector("#account-card input.name")
    return page


def shot(page, name, width):
    fits = "document.documentElement.scrollWidth <= window.innerWidth"
    assert page.evaluate(fits), f"{name} scrolls sideways at {width}"
    if SHOTS:
        page.wait_for_timeout(400)
        page.screenshot(path=f"{SHOTS}/{name}-{width}.png")


@pytest.mark.parametrize("width", [320, 1440])
def test_a_working_sign_in_says_when_it_was_checked(browser, width):
    with DemoServer(rows=40) as srv:
        page = open_card(browser, srv, width)
        pw.expect(page.locator(".card-look")).to_have_text(CHECKED, timeout=15000)
        pw.expect(page.locator("#account-card .pill")).to_have_text("Signed in")
        shot(page, "checked", width)
        if width == 1440:
            page.add_script_tag(content=AXE.read_text(encoding="utf-8"))
            bad = page.evaluate("axe.run('#account-card').then(r => r.violations.map(v => v.id))")
            assert bad == []
        page.close()


@pytest.mark.parametrize("width", [320, 1440])
def test_an_ended_sign_in_shows_without_a_button(browser, width):
    with DemoServer(rows=40, env={"NLH_DEMO_LOOK": "ended", "NLH_DEMO_LOOK_S": "4"}) as srv:
        page = open_card(browser, srv, width)
        pw.expect(page.locator(".card-look")).to_have_text("Checking sign-in", timeout=15000)
        shot(page, "checking", width)
        pw.expect(page.locator("#account-card .pill")).to_have_text("Sign in again", timeout=15000)
        pw.expect(page.locator("#account-card")).to_contain_text(ENDED)
        pw.expect(page.locator(".toast.warn")).to_contain_text("the Google sign-in has ended")
        assert page.locator("#account-card .notice-warn").count() == 0  # information style
        shot(page, "ended", width)
        assert page.locator("#account-card button", has_text="Sign in again").is_enabled()
        if not page.locator("#account-more").is_visible():
            page.locator("#account-card .card-toggle").click()
        page.locator("#account-card button", has_text="Check sign-in").click()  # the demo's check works
        pw.expect(page.locator("#account-card .pill")).to_have_text("Signed in", timeout=15000)
        pw.expect(page.locator("#account-card")).not_to_contain_text(ENDED)
        page.close()


@pytest.mark.parametrize("width", [320, 1440])
def test_no_connection_says_so_and_marks_nothing(browser, width):
    with DemoServer(rows=40, env={"NLH_DEMO_LOOK": "offline"}) as srv:
        page = open_card(browser, srv, width)
        said = re.compile(r"^Could not check at \d\d:\d\d$")
        pw.expect(page.locator(".card-look")).to_have_text(said, timeout=15000)
        pw.expect(page.locator("#account-card .pill")).to_have_text("Signed in")
        shot(page, "no-connection", width)
        page.close()


@pytest.mark.parametrize("width", [320, 1440])
def test_not_checked_yet_then_off_in_settings(browser, width):
    with DemoServer(rows=40, env={"NLH_LOOK_TICK_S": "600"}) as srv:
        page = open_card(browser, srv, width)
        pw.expect(page.locator(".card-look")).to_have_text("Not checked yet", timeout=15000)
        shot(page, "not-yet", width)
        page.evaluate("document.querySelector('.tab[data-view=settings]').click()")
        page.wait_for_selector("#signin-check")
        box = page.locator("#signin-check")
        pw.expect(box).to_be_checked()
        pw.expect(page.locator("body")).to_contain_text("It only looks; it does not renew sign-ins.")
        box.scroll_into_view_if_needed()
        shot(page, "settings", width)
        with page.expect_response("**/api/settings"):
            box.click()
        assert srv.api("/api/settings")["signin_check"] is False
        assert "Sign-in checks: off" in srv.api("/api/diagnostics")["text"]
        page.close()


def test_a_slow_down_is_said_once(browser):
    with DemoServer(rows=40, env={"NLH_DEMO_LOOK": "limit"}) as srv:
        page = open_card(browser, srv)
        pw.expect(page.locator("#account-card")).to_contain_text(SLOW, timeout=15000)
        assert page.get_by_text(SLOW).count() == 1
        pw.expect(page.locator("#account-card .pill")).to_have_text("Signed in")
        page.close()


def test_typing_a_new_name_is_never_interrupted(browser):
    env = {"NLH_DEMO_LOOK": "ended", "NLH_DEMO_LOOK_S": "3"}
    with DemoServer(rows=40, env=env) as srv:
        page = open_card(browser, srv)
        name = page.locator("#account-card input.name")
        name.fill("Half a na")
        page.wait_for_timeout(6000)  # the check ends and the page asks about it meanwhile
        assert name.input_value() == "Half a na"
        assert name.evaluate("e => e === document.activeElement")
        page.close()


def test_coming_to_the_front_asks_for_a_round(browser):
    env = {"NLH_LOOK_FRONT_S": "0", "NLH_LOOK_GAP_S": "0"}
    with DemoServer(rows=40, env=env) as srv:
        page = open_card(browser, srv)
        pw.expect(page.locator(".card-look")).to_have_text(CHECKED, timeout=15000)
        count = re.compile(r"Sign-in checks: on, (\d+) requests")
        before = int(count.search(srv.api("/api/diagnostics")["text"])[1])
        with page.expect_response("**/api/signins/look"):
            page.evaluate("window.dispatchEvent(new Event('focus'))")
        page.wait_for_timeout(2500)
        assert int(count.search(srv.api("/api/diagnostics")["text"])[1]) > before
        page.close()
