"""Two job lanes (D-042) in a real browser, demo mode with slowed downloads.

During a harvest of the Home account: a sign-in for another account starts at once and the harvest
panel stays; the Home account's own "Sign in again" shows the waiting words in its line and does not
start; Cancel takes it away. Checks the job states on the server, not only the page.
"""

import json
import os
import time
import urllib.request

import pytest

from tests.ui.demo_server import DemoServer

pw = pytest.importorskip("playwright.sync_api")
CHANNEL = os.environ.get("NLH_UI_CHANNEL", "chrome")
WAIT_WORDS = "Waiting for the harvest of this account to finish"


@pytest.fixture(scope="module")
def server():
    with DemoServer(rows=120, env={"NLH_DEMO_DOWNLOAD_S": "1.5"}) as srv:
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


def post(srv, path, data=None):
    req = urllib.request.Request(
        srv.base + path,
        data=json.dumps(data or {}).encode(),
        headers={"X-NLH-Token": srv.token, "Content-Type": "application/json"},
        method="POST",
    )
    return json.load(urllib.request.urlopen(req, timeout=30))


def account_ids(srv):
    return {a["label"]: a["id"] for a in srv.api("/api/library")["accounts"]}


def test_sign_ins_and_a_harvest_in_two_lanes(browser, server):
    ids = account_ids(server)
    home, work = ids["Home account"], ids["Work account"]
    rows = [r for r in server.api("/api/library")["rows"] if r["account_id"] == home and r["status"] == "new"]
    rows = [r for r in rows if "glacier" not in r["title"].lower()][:8]
    assert len(rows) >= 4
    ctx = browser.new_context(viewport={"width": 1440, "height": 900}, bypass_csp=True)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(server.url + f"&acct={home}")
    page.wait_for_selector("body[data-ready='1']")
    harvest = post(
        server,
        "/api/harvest",
        {"items": [{"account_id": home, "artifact_id": r["artifact_id"]} for r in rows]},
    )["jobs"][0]
    page.reload()
    page.wait_for_selector("body[data-ready='1']")
    page.wait_for_selector("section.job button:has-text('Stop')", timeout=15000)
    page.locator("button.acct", has_text="Home account").click()  # the Home account's own card
    page.wait_for_selector("#account-card button:has-text('Sign in again')")

    # Another account's sign-in starts at once (demo sign-ins finish at once too).
    t0 = time.monotonic()
    other = post(server, f"/api/accounts/{work}/signin")
    while server.api(f"/api/jobs/{other['id']}")["state"] in ("queued",) and time.monotonic() - t0 < 5:
        time.sleep(0.1)
    assert time.monotonic() - t0 < 1.5
    assert server.api(f"/api/jobs/{harvest['id']}")["state"] == "running"

    # The harvest's own account: the button stays usable, the line shows the waiting words.
    again = page.locator("#account-card button:has-text('Sign in again')")
    assert again.is_enabled()
    again.click()
    page.wait_for_selector(f"#session-box .session-job:has-text('{WAIT_WORDS}')", timeout=5000)
    assert page.locator("section.job button:has-text('Stop')").count() == 1  # the harvest panel stays
    waiting = [
        j for j in server.api("/api/state")["jobs"] if j["kind"] == "signin" and j["state"] == "queued"
    ]
    assert waiting and waiting[0]["message"] == WAIT_WORDS
    page.locator("#session-box button:has-text('Cancel')").click()
    page.wait_for_selector("#session-box .session-job", state="detached", timeout=5000)
    assert server.api(f"/api/jobs/{waiting[0]['id']}")["state"] == "cancelled"

    page.locator("section.job button:has-text('Stop')").click()
    page.wait_for_selector("section.job button:has-text('Clear finished')", timeout=60000)
    assert not errors, errors
    ctx.close()
