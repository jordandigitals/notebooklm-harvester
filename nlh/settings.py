"""Local settings and saved views, stored in <app home>/settings.json (no secrets).

Every key is allow-listed with its type and limits, so the page can never write anything
else into the file. Writes are atomic (temp file, then replace) and owner-only on Mac and
Linux.
"""

from __future__ import annotations

import json
import os
import re
import sys
import threading
from pathlib import Path

from nlh import paths

THEMES = ("auto", "light", "dark")
SORTS = (
    "newest",
    "oldest",
    "title_asc",
    "title_desc",
    "notebook",
    "status",
    "saved",
    "size",
    "length",
    "number",  # Notebook order (D-041)
)
GROUPS = ("none", "notebook", "account", "month", "status")
PAGE_SIZES = (50, 100, 250)
MAX_VIEWS = 50
MAX_TEXT = 500
TEMPLATE_TOKENS = ("{notebook}", "{title}", "{date}", "{account}", "{number}")

DEFAULT_TEMPLATE = "{notebook}/{title}"

# Shipped views (not written to the file until the user changes the list).
DEFAULT_VIEWS = [
    {
        "name": "New to harvest",
        "query": "",
        "filters": {"status": ["new"]},
        "sort": "newest",
        "group": "none",
    },
    {
        "name": "Needs attention",
        "query": "",
        "filters": {"status": ["saved_but_missing", "folder_unreachable", "failed"]},
        "sort": "newest",
        "group": "status",
    },
    {
        "name": "Saved this week",
        "query": "",
        "filters": {"status": ["saved"], "saved": "7d"},
        "sort": "saved",
        "group": "none",
    },
]

DEFAULTS = {
    "theme": "auto",
    "naming_template": DEFAULT_TEMPLATE,
    "default_output": "",
    "default_view": "",
    "notifications": False,
    # D-048: ask Google to refresh own-window sign-ins while the app is open. Off by default. The name is
    # new in 0.4.21 on purpose: the old "keepalive" was stored as on even when never touched, so not read.
    "signin_refresh": False,
    "signin_check": True,  # D-050: look now and then whether each sign-in still works (nlh.lookout)
    "sort": "newest",
    "group": "none",
    "history_page_size": 50,
    "phone_enabled": False,  # D-026: listen on the home network for paired phones
    "phone_port": 0,  # remembered so the phone's bookmark keeps working
    "phone_address": "",  # the LAN address last used; listening restarts by itself only there
    "views": None,  # None means "use DEFAULT_VIEWS"
    # Studio (D-025)
    "studio_daily_cap": 4,  # generated overviews per account per local day
    "studio_pause_s": 45,  # pause between generation requests, whole seconds (shown in s, min or h)
    "studio_shared_accounts": [],  # account ids marked "used by other automated tools"
    "studio_ask_warned": False,  # the one-time warning about chat messages was shown
    "studio_language": "en",
    # Library layout (D-032): the account card's More part and the harvest Details stay as left.
    "account_card_open": False,
    "job_details_open": False,
    # The Library reopens on the account last chosen; "account" or "all" (Jordan, 2026-12-27).
    "library_scope": "all",
    "library_account": None,
    # Native app window (D-035): "window" (default) or "browser"; the window's last place on this computer.
    "open_in": "window",
    "window_bounds": None,
    # Remembered folders (D-033): chosen output folders, most recent first, per computer.
    "recent_folders": [],
}
# Keys the server sets itself (the generic settings route refuses them).
SERVER_ONLY = frozenset({"phone_enabled", "phone_port", "phone_address", "recent_folders", "window_bounds"})
RECENT_MAX = 10
STUDIO_CAP_RANGE = (1, 20)
STUDIO_PAUSE_RANGE = (30, 86400)  # 30 seconds to 24 hours (Chat ruling 2026-11-17)

_lock = threading.Lock()


class SettingsError(ValueError):
    """A setting the page sent is not allowed; the message is plain language."""


def _file() -> Path:
    return paths.app_home() / "settings.json"


def load() -> dict:
    """Current settings merged over the defaults; a damaged file falls back to defaults."""
    data = dict(DEFAULTS)
    try:
        stored = json.loads(_file().read_text(encoding="utf-8"))
        if isinstance(stored, dict):
            for key in DEFAULTS:
                if key in stored:
                    data[key] = stored[key]
    except (OSError, ValueError):
        pass
    if data["views"] is None:
        data["views"] = [dict(v) for v in DEFAULT_VIEWS]
    return data


def _text(value, name: str, limit: int = MAX_TEXT) -> str:
    if not isinstance(value, str) or len(value) > limit:
        raise SettingsError(f"{name} must be text of at most {limit} characters.")
    return value


def validate_template(template: str) -> str:
    """A naming template: at most one folder level plus the file, known tokens only, needs {title}."""
    template = _text(template, "The naming template", 120).strip()
    if "{title}" not in template:
        raise SettingsError("The naming template must include {title}.")
    if template.count("/") > 1 or "\\" in template or template.startswith("/") or ".." in template:
        raise SettingsError("The naming template may have one folder level, written as folder/file.")
    leftover = template
    for token in TEMPLATE_TOKENS:
        leftover = leftover.replace(token, "")
    if "{" in leftover or "}" in leftover:
        raise SettingsError("Use only {notebook}, {title}, {date}, {account} and {number} in the template.")
    return template


def _view(v) -> dict:
    if not isinstance(v, dict):
        raise SettingsError("A saved view is not valid.")
    name = _text(v.get("name", ""), "A view name", 60).strip()
    if not name:
        raise SettingsError("A saved view needs a name.")
    filters = v.get("filters") or {}
    if not isinstance(filters, dict) or len(json.dumps(filters)) > 4000:
        raise SettingsError("A saved view's filters are not valid.")
    sort = v.get("sort", "newest")
    group = v.get("group", "none")
    if sort not in SORTS or group not in GROUPS:
        raise SettingsError("A saved view's sort or grouping is not valid.")
    return {
        "name": name,
        "query": _text(v.get("query", ""), "A view search"),
        "filters": filters,
        "sort": sort,
        "group": group,
    }


def validate(update: dict) -> dict:
    """Check a partial update from the page; returns the cleaned values."""
    if not isinstance(update, dict):
        raise SettingsError("Settings must be an object.")
    clean: dict = {}
    for key, value in update.items():
        if key not in DEFAULTS:
            raise SettingsError(f"Unknown setting: {key}.")
        if key == "theme":
            if value not in THEMES:
                raise SettingsError("Theme must be auto, light or dark.")
        elif key == "naming_template":
            value = validate_template(value)
        elif key in ("default_output", "default_view"):
            value = _text(value, key)
        elif key == "notifications":
            if not isinstance(value, bool):
                raise SettingsError("Notifications must be on or off.")
        elif key == "signin_refresh":
            if not isinstance(value, bool):
                raise SettingsError("The sign-in refresh must be on or off.")
        elif key == "signin_check":
            if not isinstance(value, bool):
                raise SettingsError("The sign-in checks must be on or off.")
        elif key == "sort":
            if value not in SORTS:
                raise SettingsError("Unknown sort.")
        elif key == "group":
            if value not in GROUPS:
                raise SettingsError("Unknown grouping.")
        elif key == "history_page_size":
            if value not in PAGE_SIZES:
                raise SettingsError("Page size must be 50, 100 or 250.")
        elif key == "phone_enabled":
            if not isinstance(value, bool):
                raise SettingsError("That setting must be on or off.")
        elif key == "phone_address":
            value = _text(value, "The phone address", 45)
        elif key == "phone_port":
            if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 65535:
                raise SettingsError("Port must be a number from 0 to 65535.")
        elif key == "studio_daily_cap":
            lo, hi = STUDIO_CAP_RANGE
            if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
                raise SettingsError(f"The daily Studio limit must be a whole number from {lo} to {hi}.")
        elif key == "studio_pause_s":
            lo, hi = STUDIO_PAUSE_RANGE
            if not isinstance(value, int) or isinstance(value, bool) or not lo <= value <= hi:
                raise SettingsError("The pause between requests must be from 30 seconds to 24 hours.")
        elif key == "studio_shared_accounts":
            if (
                not isinstance(value, list)
                or len(value) > 50
                or not all(isinstance(v, int) and not isinstance(v, bool) for v in value)
            ):
                raise SettingsError("The list of shared accounts is not valid.")
            value = sorted(set(value))
        elif key in ("studio_ask_warned", "account_card_open", "job_details_open"):
            if not isinstance(value, bool):
                raise SettingsError("That setting must be on or off.")
        elif key == "library_scope":
            if value not in ("all", "account"):
                raise SettingsError("The Library shows all accounts or one account.")
        elif key == "library_account":
            if value is not None and (not isinstance(value, int) or isinstance(value, bool)):
                raise SettingsError("The remembered account is not valid.")
        elif key == "studio_language":
            value = _text(value, "The language", 12).strip()
            if not re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,4})?", value):
                raise SettingsError("Use a language code such as en, fr or pt-BR.")
        elif key == "recent_folders":
            if (
                not isinstance(value, list)
                or len(value) > RECENT_MAX
                or not all(isinstance(v, str) and 0 < len(v) <= MAX_TEXT for v in value)
            ):
                raise SettingsError("The list of remembered folders is not valid.")
        elif key == "open_in":
            if value not in ("window", "browser"):
                raise SettingsError("Choose the app window or the browser.")
        elif key == "window_bounds":
            if value is not None and (
                not isinstance(value, list)
                or len(value) != 4
                or not all(
                    isinstance(v, int) and not isinstance(v, bool) and -100000 < v < 100000 for v in value
                )
            ):
                raise SettingsError("The window place is not valid.")
        elif key == "views":
            if not isinstance(value, list) or len(value) > MAX_VIEWS:
                raise SettingsError(f"At most {MAX_VIEWS} saved views.")
            value = [_view(v) for v in value]
            names = [v["name"].casefold() for v in value]
            if len(set(names)) != len(names):
                raise SettingsError("Two saved views have the same name.")
        clean[key] = value
    return clean


def save(update: dict) -> dict:
    """Validate and store a partial update atomically; returns the full settings."""
    clean = validate(update)
    with _lock:
        current = load()
        current.update(clean)
        target = _file()
        tmp = target.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(current, indent=2, ensure_ascii=False), encoding="utf-8")
        if sys.platform != "win32":
            os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    return current


def folder_key(path: str) -> str:
    """A comparable form of a folder path: absolute with links resolved, normalised, and
    case-folded on Mac and Windows (their usual file systems ignore case). Used to fold
    duplicates and to tell when two accounts use the same folder (D-033)."""
    key = os.path.normcase(os.path.realpath(os.path.expanduser(path))).rstrip("\\/") or os.sep
    return key.casefold() if sys.platform in ("darwin", "win32") else key


def remember_folder(path: str) -> list[str]:
    """Put a chosen folder first in the remembered list (duplicates folded, at most RECENT_MAX)."""
    path = str(path).strip()
    if not path:
        return load()["recent_folders"]
    current = [p for p in load()["recent_folders"] if isinstance(p, str)]
    key = folder_key(path)
    kept = [path] + [p for p in current if folder_key(p) != key]
    return save({"recent_folders": kept[:RECENT_MAX]})["recent_folders"]


def forget_folder(path: str) -> list[str]:
    """Remove a folder from the remembered list only (nothing on disk is touched)."""
    key = folder_key(str(path))
    current = [p for p in load()["recent_folders"] if isinstance(p, str)]
    return save({"recent_folders": [p for p in current if folder_key(p) != key]})["recent_folders"]
