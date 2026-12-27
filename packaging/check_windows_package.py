"""Fail a Windows build that holds the library that reads Chrome's saved sign-in (D-047).

Usage: python packaging/check_windows_package.py <app folder or zip> [PyInstaller work folder]
With a work folder it also reads PyInstaller's own lists of packaged modules and files.
notebooklm-py has a small file of its own with "rookie" in the name (its error texts, imported
when any sign-in starts); that one belongs to notebooklm-py and is the only one allowed, and only
while it does not import the reader itself.
"""

from __future__ import annotations

import re
import sys
import zipfile
from pathlib import Path

ALLOWED = "notebooklm/cli/services/login/rookie_cookies_errors"


def offending(names: list[str]) -> list[str]:
    """The names (paths or dotted modules) that contain "rookie", apart from the allowed one."""
    bad = []
    for name in names:
        plain = name.replace("\\", "/").lower()
        for ending in (".pyc", ".py"):
            plain = plain.removesuffix(ending)
        plain = plain.replace(".", "/")
        if "rookie" in plain and not ("/" + plain).endswith("/" + ALLOWED):
            bad.append(name)
    return bad


def package_files(target: Path) -> list[str]:
    """Every file in an app folder or a zip, relative to it."""
    if target.is_dir():
        return [str(f.relative_to(target)) for f in target.rglob("*")]
    with zipfile.ZipFile(target) as z:
        return z.namelist()


def allowed_file_imports_reader(target: Path) -> bool:
    """True if the one allowed file imports the reader (its text says so), or is not there to be read."""
    wanted = "/" + ALLOWED + ".py"
    if target.is_dir():
        texts = [f.read_text(encoding="utf-8") for f in target.rglob("*.py") if f.as_posix().endswith(wanted)]
    else:
        with zipfile.ZipFile(target) as z:
            names = [n for n in z.namelist() if n.replace("\\", "/").endswith(wanted)]
            texts = [z.read(n).decode("utf-8") for n in names]
    reader = re.compile(r"\b(?:import|from)\s+(?:rookie_cookies|rookiepy)\b|import_module\([^)]*rookie")
    return not texts or any(reader.search(t) for t in texts)


def packaged_imports(work: Path) -> list[str]:
    """Names in PyInstaller's lists: the module archive (PYZ), the exe (PKG) and the folder (COLLECT)."""
    import ast

    names: list[str] = []
    for kind in ("PYZ", "PKG", "COLLECT"):
        lists = list(work.rglob(f"{kind}-*.toc"))
        if not lists:
            raise SystemExit(f"no {kind} list under {work}")
        for toc in lists:
            data = ast.literal_eval(toc.read_text(encoding="utf-8"))
            names += [e[0] for part in data if isinstance(part, list) for e in part if isinstance(e, tuple)]
    return names


def main(argv: list[str]) -> int:
    """Check the package; print the offending names and return 1 if there are any."""
    names = package_files(Path(argv[0]))
    if len(argv) > 1:
        names += packaged_imports(Path(argv[1]))
    if not names:
        print("nothing to check")
        return 1
    if allowed_file_imports_reader(Path(argv[0])):
        print(f"{ALLOWED}.py is missing or imports the Chrome reader: look at it before allowing it")
        return 1
    bad = offending(names)
    for name in sorted(set(bad)):
        print(f"not allowed in the Windows package: {name}")
    if not bad:
        print(f"Chrome reader not in the package ({len(names)} names checked)")
    return 1 if bad else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
