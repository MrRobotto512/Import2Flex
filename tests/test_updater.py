import hashlib
import http.server
import threading
from pathlib import Path

import pytest

from import2flex import updater

PAYLOAD = b"fake installer " * 5000

RELEASE_JSON = {
    "tag_name": "v1.0.3",
    "html_url": "https://github.com/MrRobotto512/Import2Flex/releases/tag/v1.0.3",
    "body": "## Install\n...",
    "assets": [
        {"name": "notes.txt", "browser_download_url": "x", "size": 1},
        {"name": "Import2Flex-Setup-1.0.3.exe", "size": 29661260,
         "browser_download_url": "https://github.com/x/Import2Flex-Setup-1.0.3.exe",
         "digest": "sha256:0904af606841af9c5ee2cf3cd67d452188ef4131b43f6b79b4c5a501a34b397a"},
    ],
}


def test_versions():
    assert updater.parse_version("v1.2.10") == (1, 2, 10)
    assert updater.parse_version("garbage") == ()
    assert updater.is_newer("1.0.3", "1.0.2")
    assert updater.is_newer("v1.1", "1.0.9")
    assert updater.is_newer("1.0.10", "1.0.9")
    assert not updater.is_newer("1.0.2", "1.0.2")
    assert not updater.is_newer("1.0", "1.0.0")
    assert not updater.is_newer("0.9.9", "1.0.0")
    assert not updater.is_newer("nightly", "1.0.0")


def test_parse_release_picks_setup_asset():
    rel = updater.parse_release(RELEASE_JSON)
    assert rel.version == "1.0.3" and rel.tag == "v1.0.3"
    assert rel.asset_name == "Import2Flex-Setup-1.0.3.exe"
    assert rel.asset_size == 29661260
    assert rel.sha256.startswith("0904af60")
    assert rel.installable
    assert not updater.parse_release({"tag_name": "v2.0.0", "assets": []}).installable


def test_installer_args(monkeypatch, tmp_path):
    pf = tmp_path / "Program Files"
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.delenv("ProgramW6432", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)
    args = updater.installer_args(pf / "Import2Flex")
    assert "/SILENT" in args and "/ALLUSERS" in args
    assert f"/DIR={pf / 'Import2Flex'}" in args
    assert "/CURRENTUSER" in updater.installer_args(tmp_path / "Users" / "me" / "Import2Flex")


@pytest.fixture
def server():
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", str(len(PAYLOAD)))
            self.end_headers()
            self.wfile.write(PAYLOAD)

        def log_message(self, *a):
            pass

    httpd = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}/Import2Flex-Setup-9.9.9.exe"
    httpd.shutdown()


def _release(url, sha):
    return updater.Release(version="9.9.9", tag="v9.9.9", notes="", page_url="",
                           asset_name="Import2Flex-Setup-9.9.9.exe", asset_url=url,
                           asset_size=len(PAYLOAD), sha256=sha)


def test_download_verifies_checksum(server, monkeypatch, tmp_path):
    monkeypatch.setattr(updater.tempfile, "gettempdir", lambda: str(tmp_path))
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("no_proxy", "127.0.0.1")
    seen = []
    path = updater.download(_release(server, hashlib.sha256(PAYLOAD).hexdigest()),
                            lambda d, t: seen.append((d, t)))
    assert Path(path).read_bytes() == PAYLOAD
    assert seen[-1] == (len(PAYLOAD), len(PAYLOAD))

    with pytest.raises(updater.UpdateError, match="checksum"):
        updater.download(_release(server, "0" * 64), lambda d, t: None)
    assert not list((tmp_path / "Import2Flex").glob("*.part"))


def test_check_compares_with_running_version(monkeypatch):
    monkeypatch.setattr(updater, "fetch_latest", lambda: updater.parse_release(RELEASE_JSON))
    assert updater.check("1.0.2").version == "1.0.3"
    assert updater.check("1.0.3") is None
