"""D-047: Windows has no Chrome-profile route, and works without the library that reads Chrome."""

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

from nlh import accounts, adapter, cli, paths
from nlh import server as srv
from nlh.adapter import SessionStatus

H = {"X-NLH-Token": "tok"}
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "packaging"))


@pytest.fixture
def windows(monkeypatch):
    """Windows as the app sees it; any try to read Chrome fails the test."""
    monkeypatch.setattr(paths, "is_windows", lambda: True)
    monkeypatch.setattr(adapter, "list_chrome_profiles", lambda *a: pytest.fail("Chrome was looked at"))
    monkeypatch.setattr(adapter, "_run_group", lambda *a, **k: pytest.fail("the library was started"))


def test_route_is_off_on_windows_only(monkeypatch):
    for on_windows in (True, False):
        monkeypatch.setattr(paths, "is_windows", lambda v=on_windows: v)
        assert adapter.chrome_route_available() is not on_windows


def test_adding_and_copying_are_refused(windows, home, ledger):
    with pytest.raises(accounts.AccountError, match="not available on Windows"):
        accounts.add_from_chrome(ledger, "Profile 2")
    st = adapter.login_from_chrome("acct-x", "Profile 2", "j@example.com")
    assert st.state == "needs_sign_in" and "Continue with Google" in st.message
    assert not ledger.accounts() and not list(paths.profile_dir("x").parent.glob("acct-*"))


def test_cli_says_so(windows, ledger):
    with pytest.raises(SystemExit, match="not available on Windows"):
        cli.cmd_chrome(ledger, None)


def test_chrome_account_never_rereads_and_moves_to_own_signin(windows, home, ledger, monkeypatch):
    """The real path (Chat condition D): the account expires, then Sign in again opens the app's window."""
    acct = ledger.add_account("acct-old", "Old", "j@example.com", "Profile 2")
    monkeypatch.setattr(adapter, "check_session", lambda n: SessionStatus("needs_sign_in", "Sign in again."))
    assert accounts.check(ledger, acct).state == "needs_sign_in"  # _run_group would fail the test
    assert ledger.account(acct.id).chrome_profile == "Profile 2"
    opened = []
    monkeypatch.setattr(
        adapter,
        "login_interactive",
        lambda name, timeout_s=300: opened.append(name) or SessionStatus("ok", "Signed in.", "j@example.com"),
    )
    assert accounts.sign_in_again(ledger, ledger.account(acct.id)).ok
    after = ledger.account(acct.id)
    assert opened == ["acct-old"] and after.chrome_profile is None and after.last_status == "ok"


def test_own_window_even_without_playwright(windows, ledger, monkeypatch):
    """A Windows copy without the sign-in window still never goes back to Chrome."""
    monkeypatch.setattr(adapter, "interactive_available", lambda: False)
    assert accounts.uses_own_signin(ledger.add_account("acct-old", "Old", "j@example.com", "Profile 2"))


def test_routes_answer_404_and_state_says_so(windows, ledger):
    app = srv.create_app("tok", ledger)
    c = app.test_client()
    assert c.get("/api/chrome", headers=H).status_code == 404
    assert c.post("/api/accounts/chrome", headers=H, json={"folder": "Profile 2"}).status_code == 404
    assert c.get("/api/state", headers=H).get_json()["chrome_route"] is False
    assert not ledger.accounts()


@pytest.mark.skipif(sys.platform != "win32", reason="only Windows is installed without the library")
def test_the_library_is_really_missing_and_sign_in_commands_still_run(home):
    """Nothing is faked here: the module is not installed, and the adapter and library still start."""
    assert importlib.util.find_spec("rookie_cookies") is None
    code = (
        "import nlh.adapter, notebooklm.cli.services.login.browser_accounts, sys; "
        "print('rookie_cookies' in sys.modules)"
    )
    out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, capture_output=True, text=True, timeout=120)
    assert (out.returncode, out.stdout.strip()) == (0, "False"), out.stderr[-500:]
    for args in (["login", "--help"], ["--profile", "acct-none", "auth", "check", "--json"]):
        proc = adapter._cli(args, 120)
        assert "Traceback" not in proc.stderr and "rookie" not in proc.stderr.lower(), proc.stderr[-500:]
        assert proc.stdout.strip()


def test_package_check_finds_the_reader_and_allows_the_librarys_own_file(tmp_path):
    from check_windows_package import main, offending

    own = "_internal\\notebooklm\\cli\\services\\login\\rookie_cookies_errors.py"
    assert offending([own, "notebooklm.cli.services.login.rookie_cookies_errors", "nlh.adapter"]) == []
    bad = [
        "_internal\\rookie_cookies\\rookie_cookies.pyd",
        "rookie_cookies",
        "rookie_cookies-0.6.0.dist-info/RECORD",
    ]
    assert offending(bad) == bad
    (tmp_path / "app").mkdir()
    assert main([str(tmp_path / "app")]) == 1  # an empty folder is not a pass
    (tmp_path / "app" / "x.dll").write_bytes(b"")
    assert main([str(tmp_path / "app")]) == 1  # the allowed file is not there: look before trusting


@pytest.mark.parametrize("zipped", [False, True])
@pytest.mark.parametrize(
    ("text", "result"),
    [
        ('"""Friendly rookie-cookies error messages."""\nfrom __future__ import annotations\n', 0),
        ("def f():\n    import rookie_cookies\n", 1),
        ("from rookiepy import chrome\n", 1),
        ("import importlib\nimportlib.import_module('rookie_cookies')\n", 1),
    ],
)
def test_package_check_reads_the_allowed_file(tmp_path, text, result, zipped):
    """The allowed file may name the reader in words, never import it (Chat, 2026-12-27)."""
    import shutil

    from check_windows_package import ALLOWED, main

    f = tmp_path / "app" / "_internal" / f"{ALLOWED}.py"
    f.parent.mkdir(parents=True)
    f.write_text(text, encoding="utf-8")
    target = tmp_path / "app"
    if zipped:
        target = Path(shutil.make_archive(str(tmp_path / "app"), "zip", target))
    assert main([str(target)]) == result


def test_the_librarys_own_file_does_not_import_the_reader():
    """The real file of the installed notebooklm-py, so a library update that changes it fails here."""
    import notebooklm
    from check_windows_package import allowed_file_imports_reader

    assert not allowed_file_imports_reader(Path(notebooklm.__file__).parent.parent)


def test_no_windows_text_tells_people_to_override_defender():
    texts = [ROOT / "INSTALL.md", ROOT / "packaging" / "README-FIRST-win.txt", *(ROOT / "nlh").rglob("*.js")]
    for f in [*texts, *(ROOT / "nlh").glob("*.py"), ROOT / "nlh" / "static" / "index.html"]:
        text = f.read_text(encoding="utf-8")
        assert "Allow on device" not in text and "InfoStealer" not in text, f.name
