"""Test setup: every test runs with a throwaway app home and no real session."""

import logging
import os
import shutil
import subprocess
import tempfile

import pytest

# Set before any nlh import so the logger and paths never touch the real app home.
_SESSION_HOME = tempfile.mkdtemp(prefix="nlh-test-home-")
os.environ["NLH_HOME"] = _SESSION_HOME


def pytest_unconfigure(config):
    """Remove the throwaway home when the run ends, pass or fail (its log file has to be closed first)."""
    logger = logging.getLogger("nlh")
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    shutil.rmtree(_SESSION_HOME, ignore_errors=True)


HAS_FFMPEG = shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None
needs_ffmpeg = pytest.mark.skipif(not HAS_FFMPEG, reason="ffmpeg and ffprobe required")


@pytest.fixture(autouse=True)
def _chrome_not_running(request, monkeypatch):
    """Tests never depend on whether Chrome happens to be open on the machine running them.

    On a Windows PC with Chrome open, the real check (D-030) would refuse every Chrome add.
    Tests that need "Chrome is open" set it themselves; the test of the check itself runs it for real.
    """
    if request.node.name.startswith("test_chrome_running_check"):
        return
    from nlh import adapter

    monkeypatch.setattr(adapter, "chrome_running", lambda: False)


@pytest.fixture
def home(tmp_path, monkeypatch):
    """A fresh app home for one test."""
    h = tmp_path / "home"
    monkeypatch.setenv("NLH_HOME", str(h))
    return h


@pytest.fixture
def ledger(home):
    """A ledger in the test home."""
    from nlh.ledger import Ledger

    lg = Ledger()
    yield lg
    lg.close()


@pytest.fixture(scope="session")
def sample_m4a(tmp_path_factory):
    """A synthetic 6.2 second mono AAC file in an M4A container (no real audio in git)."""
    if not HAS_FFMPEG:
        pytest.skip("ffmpeg required")
    out = tmp_path_factory.mktemp("sample") / "sample.m4a"  # pytest prunes its own folders
    subprocess.run(
        [
            "ffmpeg",
            "-v",
            "error",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=6.2",
            "-ac",
            "1",
            "-ar",
            "44100",
            "-c:a",
            "aac",
            "-b:a",
            "96k",
            str(out),
        ],
        check=True,
    )
    return out
