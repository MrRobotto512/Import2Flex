"""Self-update from GitHub Releases.

Flow: ask the GitHub API for the latest release, compare versions, download
``Import2Flex-Setup-x.y.z.exe`` (checking its SHA-256), then start it silently
and quit so it can replace our files. The installer relaunches the app.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import threading
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import APP_NAME, GITHUB_REPO, __version__

log = logging.getLogger(__name__)

LATEST_URL = f"https://api.github.com/repos/{GITHUB_REPO}/releases/latest"
RELEASES_PAGE = f"https://github.com/{GITHUB_REPO}/releases/latest"
_SETUP_ASSET = re.compile(r"^Import2Flex-Setup-.*\.exe$", re.I)
CHECK_INTERVAL_SECONDS = 24 * 3600


class UpdateError(RuntimeError):
    pass


@dataclass
class Release:
    version: str
    tag: str
    notes: str
    page_url: str
    asset_name: str = ""
    asset_url: str = ""
    asset_size: int = 0
    sha256: str = ""          # from GitHub's asset digest, if provided

    @property
    def installable(self) -> bool:
        return bool(self.asset_url)


def parse_version(text: str) -> tuple[int, ...]:
    """``"v1.2.10"`` -> ``(1, 2, 10)``; junk -> ``()``."""
    m = re.match(r"^\s*v?(\d+(?:\.\d+)*)", text or "")
    return tuple(int(p) for p in m.group(1).split(".")) if m else ()


def is_newer(candidate: str, current: str = __version__) -> bool:
    a, b = parse_version(candidate), parse_version(current)
    if not a:
        return False
    width = max(len(a), len(b))
    return a + (0,) * (width - len(a)) > b + (0,) * (width - len(b))


def parse_release(data: dict) -> Release:
    tag = data.get("tag_name") or ""
    rel = Release(version=tag.lstrip("vV"), tag=tag, notes=data.get("body") or "",
                  page_url=data.get("html_url") or RELEASES_PAGE)
    for asset in data.get("assets") or []:
        if _SETUP_ASSET.match(asset.get("name") or ""):
            rel.asset_name = asset["name"]
            rel.asset_url = asset.get("browser_download_url") or ""
            rel.asset_size = int(asset.get("size") or 0)
            digest = asset.get("digest") or ""
            if digest.lower().startswith("sha256:"):
                rel.sha256 = digest.split(":", 1)[1].lower()
            break
    return rel


def _request(url: str, accept: str = "application/vnd.github+json"):
    req = urllib.request.Request(url, headers={
        "Accept": accept, "User-Agent": f"{APP_NAME}/{__version__}"})
    return urllib.request.urlopen(req, timeout=20)


def fetch_latest() -> Release:
    try:
        with _request(LATEST_URL) as resp:
            data = json.load(resp)
    except Exception as exc:
        raise UpdateError(f"Couldn't reach GitHub to check for updates ({exc}).") from exc
    rel = parse_release(data)
    if not parse_version(rel.version):
        raise UpdateError(f"Latest release has an unexpected tag: {rel.tag!r}")
    return rel


def check(current: str = __version__) -> Release | None:
    """Return the latest release if it's newer than ``current``, else None."""
    rel = fetch_latest()
    log.info("Update check: running %s, latest is %s", current, rel.version)
    return rel if is_newer(rel.version, current) else None


def download(rel: Release, on_progress: Callable[[int, int], None],
             cancel: threading.Event | None = None) -> Path:
    """Download the installer to the temp folder and verify it."""
    if not rel.installable:
        raise UpdateError("This release has no installer attached.")
    dest = Path(tempfile.gettempdir()) / APP_NAME / rel.asset_name
    dest.parent.mkdir(parents=True, exist_ok=True)
    part = dest.with_suffix(".part")
    sha = hashlib.sha256()
    done = 0
    try:
        with _request(rel.asset_url, accept="application/octet-stream") as resp, \
                open(part, "wb") as out:
            total = int(resp.headers.get("Content-Length") or rel.asset_size or 0)
            while True:
                if cancel is not None and cancel.is_set():
                    raise UpdateError("Download cancelled.")
                chunk = resp.read(256 * 1024)
                if not chunk:
                    break
                out.write(chunk)
                sha.update(chunk)
                done += len(chunk)
                on_progress(done, total)
    except UpdateError:
        part.unlink(missing_ok=True)
        raise
    except Exception as exc:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download failed: {exc}") from exc

    if rel.asset_size and done != rel.asset_size:
        part.unlink(missing_ok=True)
        raise UpdateError(f"Download incomplete ({done} of {rel.asset_size} bytes).")
    if rel.sha256 and sha.hexdigest() != rel.sha256:
        part.unlink(missing_ok=True)
        raise UpdateError("Downloaded installer failed its checksum - not installing it.")
    os.replace(part, dest)
    log.info("Downloaded %s (%d bytes)", dest, done)
    return dest


def install_dir() -> Path | None:
    """Folder of the installed app, or None when running from source."""
    if not getattr(sys, "frozen", False):
        return None
    return Path(sys.executable).resolve().parent


def is_all_users_install(folder: Path) -> bool:
    for var in ("ProgramFiles", "ProgramW6432", "ProgramFiles(x86)"):
        base = os.environ.get(var)
        if base:
            try:
                folder.relative_to(Path(base).resolve())
                return True
            except ValueError:
                pass
    return False


def installer_args(folder: Path) -> list[str]:
    """Inno Setup switches for an unattended upgrade of the copy in ``folder``."""
    return [
        "/SILENT", "/SUPPRESSMSGBOXES", "/NORESTART", "/NOCANCEL",
        "/ALLUSERS" if is_all_users_install(folder) else "/CURRENTUSER",
        f"/DIR={folder}",
    ]


def launch_installer(installer: Path) -> None:
    """Start the installer a few seconds from now (after we've quit).

    Waiting lets this process exit and release its files first. ``start``
    goes through ShellExecute, so a UAC prompt appears if an all-users
    install needs admin rights.
    """
    folder = install_dir()
    if folder is None or sys.platform != "win32":
        raise UpdateError("Automatic install only works in the installed Windows app.")
    args = subprocess.list2cmdline([str(installer), *installer_args(folder)])
    command = f'ping -n 4 127.0.0.1 >nul & start "" {args}'
    log.info("Starting installer: %s", args)
    # Pass a string, not a list: list2cmdline would turn the inner quotes into
    # \" which cmd.exe doesn't understand. cmd strips the outer pair itself.
    subprocess.Popen(
        f'cmd.exe /d /c "{command}"',
        creationflags=subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP,
        close_fds=True,
    )
