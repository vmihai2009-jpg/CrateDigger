"""Optional Python packages that CrateDigger fetches by itself the first time a feature needs them.

Set analysis needs yt-dlp (reads YouTube / SoundCloud / Mixcloud pages) and shazamio (track recognition). Sending
playlists to rekordbox needs pyrekordbox, and playing songs needs sounddevice; those two are not in requirements.txt,
because a package that fails to install there would block every update of the app. Rather than asking
the user to reinstall, `ensure()` installs whatever is missing into APP_DIR/pylib with the app's own pip, and that
folder is put first on the import path, so the packages are there from then on (also after app updates).
"""
from __future__ import annotations

import importlib
import logging
import os
import subprocess
import sys
import threading
from typing import Callable

from . import config

log = logging.getLogger(__name__)

PYLIB = config.APP_DIR / "pylib"
# import name -> pip requirement
SET_ANALYSIS = {"yt_dlp": "yt-dlp", "shazamio": "shazamio"}
REKORDBOX = {"pyrekordbox": "pyrekordbox==0.5.0"}  # pinned: it writes to the user's rekordbox library
PLAYER = {"sounddevice": "sounddevice>=0.5"}


def add_to_path() -> None:
    """Make packages installed by ensure() importable. Safe to call more than once."""
    p = str(PYLIB)
    if PYLIB.is_dir() and p not in sys.path:
        sys.path.insert(0, p)
        importlib.invalidate_caches()


def _missing(packages: dict[str, str]) -> dict[str, str]:
    out = {}
    for mod, req in packages.items():
        try:
            importlib.import_module(mod)
        except Exception as e:  # ImportError, or a half-installed package that fails on import
            log.info("Python package %s not usable: %s", mod, e)
            out[mod] = req
    return out


def _pip(args: list[str], timeout: int = 900) -> subprocess.CompletedProcess:
    env = dict(os.environ, PIP_DISABLE_PIP_VERSION_CHECK="1", PYTHONNOUSERSITE="1")
    return subprocess.run([sys.executable, "-m", "pip", *args], capture_output=True, text=True, timeout=timeout,
                          env=env)


_ONE = threading.Lock()     # one set-up at a time: they share a folder


def install(requirements: list[str], upgrade: bool = False, what: str = "set analysis") -> None:
    PYLIB.mkdir(parents=True, exist_ok=True)
    args = ["install", "-q", "--target", str(PYLIB)] + (["--upgrade"] if upgrade else []) + requirements
    r = _pip(args)
    if r.returncode != 0 and "No module named pip" in (r.stderr or ""):
        subprocess.run([sys.executable, "-m", "ensurepip", "--upgrade"], capture_output=True, timeout=300)
        r = _pip(args)
    if r.returncode != 0:
        raise RuntimeError(f"Could not download the add-ons {what} needs (" + ", ".join(requirements) + "). "
                           "Check the internet connection and try again.\n" + (r.stderr or r.stdout)[-600:])
    # Drop modules from a failed earlier import attempt so the fresh copies load.
    for name in list(sys.modules):
        if any(name == m or name.startswith(m + ".") for m in ("yt_dlp", "shazamio", "shazamio_core", "pyrekordbox", "sounddevice")):
            del sys.modules[name]
    add_to_path()


def ensure(packages: dict[str, str] = SET_ANALYSIS, progress: Callable[[str], None] | None = None,
           what: str = "set analysis") -> None:
    """Install any of `packages` that cannot be imported. Raises RuntimeError if that fails."""
    with _ONE:
        _ensure(packages, progress, what)


def _ensure(packages, progress, what) -> None:
    add_to_path()
    missing = _missing(packages)
    if not missing:
        return
    if progress:
        progress(f"Setting up {what} (one time only, about a minute)…")
    log.info("Installing %s into %s", ", ".join(missing.values()), PYLIB)
    install(list(missing.values()), **({} if what == "set analysis" else {"what": what}))
    still = _missing(missing)
    if still:
        raise RuntimeError("Installed " + ", ".join(still.values()) + " but it still cannot be loaded; see the log.")


def update_yt_dlp() -> bool:
    """Sites change often and old yt-dlp versions stop working; fetch the newest one. True if it worked."""
    try:
        install(["yt-dlp"], upgrade=True)
        return True
    except Exception as e:
        log.warning("yt-dlp update failed: %s", e)
        return False
