"""Two accounts harvesting at once in a real browser, demo mode (D-049): one line per account with its own
Stop and Details, the third account waits, a slow-down is said in plain words, and only an account's own
work switches off its own buttons."""

import os

import pytest

from tests.ui.demo_server import DemoServer
from tests.ui.test_lanes_ui import account_ids, post

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
SLOW = "Google asked us to slow down, so downloads run one at a time for now."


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


def open_page(browser, srv, width=1440, height=900, extra=""):
    page = browser.new_context(viewport={"width": width, "height": height}, bypass_csp=True).new_page()
    page.errors = []
    page.on("pageerror", lambda e: page.errors.append(str(e)))
    page.goto(srv.url + extra)
    page.wait_for_selector("body[data-ready='1']")
    return page


def harvest(srv, **per_account):
    """Start a harvest of this many new overviews per account: harvest(srv, Work=3, Home=3)."""
    ids, rows, items = account_ids(srv), srv.api("/api/library")["rows"], []
    for name, n in per_account.items():
        acct = next(i for label, i in ids.items() if label.startswith(name))
        new = [r for r in rows if r["account_id"] == acct and r["status"] == "new"]
        new = [r for r in new if "glacier" not in r["title"].lower()][:n]
        assert len(new) == n
        items += [{"account_id": acct, "artifact_id": r["artifact_id"]} for r in new]
    return post(srv, "/api/harvest", {"items": items})["jobs"]


def line(page, job):
    return page.locator(f"section.job[data-account='{job['account_id']}']")


def test_two_lines_each_with_its_own_stop_and_details(browser):
    with DemoServer(rows=150, env={"NLH_DEMO_DOWNLOAD_S": "1.2"}) as srv:
        a, b = harvest(srv, Work=8, Home=3)
        page = open_page(browser, srv)
        for job in (a, b):
            line(page, job).locator(".pill:has-text('Working')").wait_for(timeout=15000)
        assert page.locator("section.job").count() == 2
        # Details of one line opens only that line, and stays open over the redraws.
        line(page, b).locator(".job-toggle").click()
        page.wait_for_timeout(1600)
        assert line(page, b).locator(".job-items").is_visible()
        assert line(page, a).locator(".job-items").is_hidden()
        # Stop one: the other keeps running and saves all of its own.
        line(page, a).locator("button:has-text('Stop')").click()
        line(page, a).locator("button:has-text('Clear finished')").wait_for(timeout=30000)
        line(page, b).locator(".job-sum:has-text('3 of 3 done')").wait_for(timeout=60000)
        line(page, b).locator("button:has-text('Clear finished')").wait_for(timeout=15000)
        page.wait_for_selector(".toast:has-text('Home account: Saved 3')", timeout=5000)
        assert srv.api(f"/api/jobs/{a['id']}")["state"] == "cancelled"
        assert srv.api(f"/api/jobs/{b['id']}")["message"].startswith("Saved 3, skipped 0, failed 0")
        line(page, a).locator("button:has-text('Clear finished')").click()
        assert page.locator("section.job").count() == 1  # only its own line went
        assert line(page, b).count() == 1
        assert not page.errors, page.errors
        page.context.close()


def test_third_account_waits_and_a_second_job_waits_in_its_line(browser):
    with DemoServer(rows=150, env={"NLH_DEMO_DOWNLOAD_S": "4", "NLH_DEMO_TRAVEL_IN": "1"}) as srv:
        jobs = harvest(srv, Work=2, Home=2, Travel=2)
        page = open_page(browser, srv, width=320, height=640)
        page.wait_for_selector("section.job .pill:has-text('Waiting')", timeout=15000)
        assert page.locator("section.job").count() == 3
        text = page.locator("section.job:has(.pill:has-text('Waiting')) .job-sum").first.inner_text()
        assert text.startswith("Waiting for a free place (two at a time)")
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        assert page.evaluate(  # the words wrap instead of being cut
            "[...document.querySelectorAll('.job-sum')].every((n) => n.scrollWidth <= n.clientWidth + 1)"
        )
        work = jobs[0]
        post(srv, f"/api/accounts/{work['account_id']}/refresh")
        page.reload()
        line(page, work).locator(".job-more:has-text('1 more waiting')").wait_for(timeout=15000)
        line(page, work).locator(".job-toggle").click()
        assert line(page, work).locator(".job-waiting li").count() == 1
        for j in jobs:
            post(srv, f"/api/jobs/{j['id']}/cancel")
        assert not page.errors, page.errors
        page.context.close()


def test_slow_down_is_said_on_the_page_and_goes_away(browser):
    with DemoServer(rows=150, env={"NLH_DEMO_DOWNLOAD_S": "1.5", "NLH_DEMO_RATE_LIMIT_AT": "1"}) as srv:
        page = open_page(browser, srv)
        harvest(srv, Work=2, Home=2)
        page.reload()
        page.wait_for_selector(f".job-note:has-text('{SLOW}')", timeout=20000)
        assert page.locator(".job-note").count() == 1  # said once, not on every line
        page.wait_for_function(
            "() => document.querySelectorAll('section.job .job-actions button').length"
            " && !document.querySelector('.job-note')",
            timeout=60000,
        )
        assert not page.errors, page.errors
        page.context.close()


def test_only_its_own_work_switches_off_an_accounts_buttons(browser):
    with DemoServer(rows=150, env={"NLH_DEMO_DOWNLOAD_S": "3", "NLH_DEMO_LIST_S": "2"}) as srv:
        (job,) = harvest(srv, Work=4)
        home = account_ids(srv)["Home account"]
        page = open_page(browser, srv, extra=f"&acct={home}")
        line(page, job).locator("button:has-text('Stop')").wait_for(timeout=15000)
        refresh = page.locator("#account-card button:has-text('Refresh notebooks')")
        page.locator("button.acct", has_text="Home account").click()
        assert refresh.is_enabled()
        page.locator("button.acct", has_text="Work account").click()
        assert refresh.is_disabled()
        page.click("[data-scope=all]")
        every = page.locator("#account-card button:has-text('Refresh all accounts')")
        assert every.is_enabled()  # one account at work does not hold the others
        every.click()
        page.wait_for_function("() => document.querySelectorAll('section.job').length === 3", timeout=8000)
        assert line(page, job).locator(".job-more").inner_text() == "1 more waiting"
        page.wait_for_function("() => document.querySelectorAll('section.job').length === 1", timeout=20000)
        post(srv, f"/api/jobs/{job['id']}/cancel")
        assert not page.errors, page.errors
        page.context.close()
