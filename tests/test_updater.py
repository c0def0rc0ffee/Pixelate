"""
<summary>Tests for the updater and its rules, from the version check to the root side script.</summary>
<remarks>
Every request goes to a small server on 127.0.0.1, never to GitHub. The root side script is
run for real on a real .deb, but as the ordinary user and with a stand-in apt-get first on
its PATH that only writes down what it was asked to install. Nothing is installed, no
password is asked for and no Bluetooth is used.
</remarks>
"""

import hashlib
import json
import os
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import pytest
from PySide6.QtCore import QSettings, QUrl
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from pixelate import updaterules as rules
from pixelate.updater import Updater, wait_for_exit

PREFIX = rules.TRUSTED_PREFIX


# ---- rules

@pytest.mark.parametrize("text, expected", [
    ("1.0.3", (1, 0, 3)), ("v1.0.3", (1, 0, 3)), (" V10.20.30\n", (10, 20, 30)), ("1.02.3", (1, 2, 3)),
    ("dev", None), ("", None), ("1.0", None), ("1.0.3.4", None), ("1.0.3-rc1", None), ("1.-1.0", None),
    ("1.0.123456", None), ("vv1.0.0", None), ("1.0.٣", None),
])
def test_parse_version(text, expected):
    """<summary>Only three plain numbers, with at most one leading v, read as a version.</summary>"""
    assert rules.parse_version(text) == expected


@pytest.mark.parametrize("current, latest, skipped, offered", [
    ("1.0.3", "v1.0.4", "", True), ("1.0.9", "1.0.10", "", True), ("1.9.9", "2.0.0", "", True),
    ("1.0.3", "1.0.3", "", False), ("1.0.4", "1.0.3", "", False), ("dev", "1.0.3", "", False),
    ("1.0.3", "1.0.4", "1.0.4", False), ("1.0.3", "1.0.5", "1.0.4", True), ("1.0.3", "rubbish", "", False),
])
def test_should_offer(current, latest, skipped, offered):
    """<summary>Only a newer version that was not skipped is offered.</summary>"""
    assert rules.should_offer(current, latest, skipped) is offered


@pytest.mark.parametrize("url, under", [
    (PREFIX + "/releases/x", True), (PREFIX, False), (PREFIX + "/", False), (PREFIX + "-evil/x", False),
    (PREFIX + "/../other/x", False), (PREFIX + "/%2e%2e/other", False), (PREFIX + "/x?y=1", False),
    (PREFIX + "/x#y", False), (PREFIX.replace("https", "http") + "/x", False),
    ("https://me@github.com/c0def0rc0ffee/Pixelate/x", False),
])
def test_is_under(url, under):
    """<summary>Nothing outside the project's own address passes for being under it.</summary>"""
    assert rules.is_under(QUrl(url), PREFIX) is under


@pytest.mark.parametrize("url, allowed", [
    ("https://release-assets.githubusercontent.com/a?sig=1", True), ("https://github.com/x", True),
    ("http://github.com/x", False), ("https://github.com.example.org/x", False), ("https://example.org/", False),
    ("https://github.com:8443/x", False), ("https://me@github.com/x", False), ("file:///etc/passwd", False),
])
def test_redirect_allowed(url, allowed):
    """<summary>Downloads are only followed to GitHub's own hosts, over HTTPS.</summary>"""
    assert rules.redirect_allowed(QUrl(url), PREFIX) is allowed


def _answer(prefix=PREFIX, version="1.0.4", **extra) -> dict:
    """<summary>A release as GitHub describes it, with the .deb and the checksum file.</summary>"""
    names = [f"pixelate_{version}_all.deb", "SHA256SUMS"]
    return {"tag_name": f"v{version}", "html_url": f"{prefix}/releases/tag/v{version}",
            "assets": [{"name": n, "browser_download_url": f"{prefix}/releases/download/v{version}/{n}"}
                       for n in names], **extra}


def test_parse_release():
    """<summary>A normal answer reads; a draft, a pre-release, a foreign page and broken JSON do not.</summary>"""
    good = rules.parse_release(json.dumps(_answer()).encode())
    assert good.version == (1, 0, 4) and good.installable()
    bad = [_answer(draft=True), _answer(prerelease=True), _answer(tag_name="latest"),
           _answer(html_url="https://example.org/releases/x"), [], "x", None]
    assert all(rules.parse_release(json.dumps(b).encode()) is None for b in bad)
    assert rules.parse_release(b"<html>") is None and rules.parse_release(b"\xff\xfe") is None


def test_parse_release_drops_foreign_files():
    """<summary>Files elsewhere, or with a path for a name, are left out.</summary>"""
    answer = _answer()
    answer["assets"][0]["browser_download_url"] = "https://example.org/pixelate_1.0.4_all.deb"
    answer["assets"] += [{"name": "../x", "browser_download_url": PREFIX + "/releases/download/v1/x"}, 7]
    release = rules.parse_release(json.dumps(answer).encode())
    assert list(release.files) == ["SHA256SUMS"] and not release.installable()


def test_parse_sums():
    """<summary>Both sha256sum styles read; other lines are skipped.</summary>"""
    a, b = "A" * 64, "b" * 64
    assert rules.parse_sums(f"{a}  one.deb\r\n{b} *two.zip\n\nrubbish\n{b[:10]}  x\n".encode()) == \
        {"one.deb": "a" * 64, "two.zip": b}


# ---- the updater against a local server

@pytest.fixture(scope="module")
def app():
    """<summary>One QApplication for the module, as Qt allows only one per process.</summary>"""
    return QApplication.instance() or QApplication([])


@pytest.fixture
def server():
    """<summary>A server on 127.0.0.1 answering from a dict of path to (status, body, headers).</summary>"""
    pages: dict[str, tuple] = {}
    seen: list[tuple] = []

    class Handler(BaseHTTPRequestHandler):
        """<summary>Serves <c>pages</c> and notes each request.</summary>"""

        def do_GET(self):
            """<summary>Answer from the dict, or 404.</summary>"""
            seen.append((self.path, self.headers.get("User-Agent")))
            status, body, headers = pages.get(self.path, (404, b"", {}))
            self.send_response(status)
            for k, v in headers.items():
                self.send_header(k, v)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # the updater stopped a download on purpose

        def log_message(self, *args):
            """<summary>Keep the test output quiet.</summary>"""

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    httpd.pages, httpd.seen = pages, seen
    httpd.prefix = f"http://127.0.0.1:{httpd.server_port}/Pixelate"
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def _make_deb(folder, version="1.0.4", package="pixelate") -> bytes:
    """<summary>Build a tiny real .deb and return its bytes.</summary>"""
    tree = folder / f"tree-{package}-{version}"
    (tree / "DEBIAN").mkdir(parents=True)
    (tree / "DEBIAN/control").write_text(
        f"Package: {package}\nVersion: {version}\nArchitecture: all\nMaintainer: Test <test@example.org>\n"
        "Description: test package\n")
    out = folder / f"{package}-{version}.deb"
    subprocess.run(["dpkg-deb", "--root-owner-group", "--build", tree, out], check=True, capture_output=True)
    return out.read_bytes()


def _publish(server, deb: bytes, sums: bytes | None = None, version="1.0.4"):
    """<summary>Put a release on the local server; the checksum is right unless one is given.</summary>"""
    name = f"pixelate_{version}_all.deb"
    base = f"/Pixelate/releases/download/v{version}/"
    server.pages["/feed"] = (200, json.dumps(_answer(server.prefix, version)).encode(), {})
    server.pages[base + name] = (200, deb, {})
    server.pages[base + "SHA256SUMS"] = (
        200, sums if sums is not None else f"{hashlib.sha256(deb).hexdigest()}  {name}\n".encode(), {})
    return base + name


@pytest.fixture
def make(app, server, tmp_path):
    """<summary>Builds updaters that use the local server, temporary settings and a stand-in apt-get.</summary>"""
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    record = tmp_path / "apt-args"
    apt = stubs / "apt-get"
    apt.write_text(f'#!/bin/sh\necho "$@" > "{record}"\nexit "$(cat "{tmp_path}/apt-exit" 2>/dev/null || echo 0)"\n')
    apt.chmod(0o755)
    made = []

    def build(**kw) -> Updater:
        """<summary>One updater at version 1.0.3 that believes it is packaged, unless told otherwise.</summary>"""
        options = dict(version="1.0.3", feed=f"http://127.0.0.1:{server.server_port}/feed", trust=server.prefix,
                       packaged=True, installer=["/usr/bin/env", f"PATH={stubs}:/usr/bin:/bin"]) | kw
        u = Updater(QSettings(str(tmp_path / "s.ini"), QSettings.Format.IniFormat), **options)
        u.record = record
        u.events = []
        u.restart_needed.connect(lambda: u.events.append("restart"))
        u.quit_now.connect(lambda: u.events.append("quit"))
        u.announced.connect(lambda v: u.events.append(v))
        made.append(u)
        return u

    yield build
    for u in made:
        u.timer.stop()


def _settle(app, u: Updater, seconds: float = 15):
    """<summary>Run the event loop until the updater has finished what it is doing.</summary>"""
    end = time.monotonic() + seconds
    while u.busy and time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)
    app.processEvents()
    assert not u.busy, u.message


def test_update_from_check_to_restart(app, server, make, tmp_path):
    """<summary>The whole way: found, downloaded, checked by the root side script, installed, restart asked for.</summary>"""
    _publish(server, _make_deb(tmp_path))
    u = make()
    u.check(manual=False)
    _settle(app, u)
    assert u.state == "available" and u.can_install and u.events == ["1.0.4"]
    u.install()
    _settle(app, u)
    assert u.events == ["1.0.4", "restart"], u.message
    assert "--no-remove" in u.record.read_text() and u._work is None
    assert {agent for _, agent in server.seen} == {"Pixelate/1.0.3"}


def test_wrong_sum_is_refused(app, server, make, tmp_path):
    """<summary>A .deb that does not match its checksum never reaches the installer.</summary>"""
    _publish(server, _make_deb(tmp_path), sums=b"0" * 64 + b"  pixelate_1.0.4_all.deb\n")
    u = make()
    u.check()
    _settle(app, u)
    u.install()
    _settle(app, u)
    assert u.state == "failed" and "did not match" in u.message and not u.record.exists()
    assert u.can_install  # still on offer, to try again


@pytest.mark.parametrize("deb", [{"package": "other"}, {"version": "9.9.9"}])
def test_wrong_package_is_refused_by_the_root_script(app, server, make, tmp_path, deb):
    """<summary>A .deb of another package or version, with a right sum, stops before apt-get.</summary>"""
    _publish(server, _make_deb(tmp_path, **deb))
    u = make()
    u.check()
    _settle(app, u)
    u.install()
    _settle(app, u)
    assert u.state == "failed" and "not the Pixelate package" in u.message and not u.record.exists()


def test_root_script_checks_the_sum_itself(app, make, tmp_path):
    """<summary>A file swapped after the first check is caught by the second.</summary>"""
    swapped = tmp_path / "swapped.deb"
    swapped.write_bytes(_make_deb(tmp_path))
    u = make()
    u._run_installer("0" * 64, str(swapped), "1.0.4")
    _settle(app, u)
    assert u.state == "failed" and "changed after it was checked" in u.message and not u.record.exists()


def test_apt_failure_and_refused_password(app, server, make, tmp_path):
    """<summary>A failing apt-get and a cancelled prompt both end in a message and no restart.</summary>"""
    _publish(server, _make_deb(tmp_path))
    (tmp_path / "apt-exit").write_text("100")
    u = make()
    u.check()
    _settle(app, u)
    u.install()
    _settle(app, u)
    assert u.state == "failed" and "package tool" in u.message
    u.installer = ["/bin/sh", "-c", "exit 126"]
    u.install()
    _settle(app, u)
    assert "password was not given" in u.message and u.events == []


def test_redirects(app, server, make, tmp_path):
    """<summary>A redirect on the trusted host is followed; one to anywhere else is not.</summary>"""
    path = _publish(server, _make_deb(tmp_path))
    server.pages["/moved"] = server.pages[path]
    server.pages[path] = (302, b"", {"Location": "/moved"})
    u = make()
    u.check()
    _settle(app, u)
    u.install()
    _settle(app, u)
    assert u.events == ["restart"], u.message
    server.pages[path] = (302, b"", {"Location": f"http://localhost:{server.server_port}/moved"})
    v = make()
    v.check()
    _settle(app, v)
    v.install()
    _settle(app, v)
    assert v.state == "failed" and "not allowed to come from" in v.message


def test_oversized_answer_is_dropped(app, server, make):
    """<summary>An answer over the limit is not read as a release.</summary>"""
    server.pages["/feed"] = (200, b" " * (2 * 1024 * 1024), {})
    u = make()
    u.check()
    _settle(app, u)
    assert u.state == "idle" and "larger than expected" in u.message


def test_failed_check_keeps_the_offer(app, server, make, tmp_path):
    """<summary>Not reaching the server later does not take back a version already on offer.</summary>"""
    _publish(server, _make_deb(tmp_path))
    u = make()
    u.check()
    _settle(app, u)
    server.pages["/feed"] = (500, b"", {})
    u.check()
    _settle(app, u)
    assert u.state == "available" and "still on offer" in u.message and "500" in u.message


def test_skip_and_daily_setting_are_remembered(app, server, make, tmp_path):
    """<summary>Not this version holds for the daily check and not for Check now; the switch is kept.</summary>"""
    _publish(server, _make_deb(tmp_path))
    u = make()
    u.check()
    _settle(app, u)
    u.skip()
    u.check(manual=False)
    _settle(app, u)
    assert u.state == "upToDate" and not u.on_offer and u.events == []
    u.check()
    _settle(app, u)
    assert u.state == "available"
    u.set_daily(False)
    assert not u.timer.isActive()
    u.settings.sync()
    again = make()
    again.start()
    assert again.daily is False and not again.timer.isActive()


def test_source_checkout_is_only_told(app, server, make, tmp_path):
    """<summary>A copy not installed from the .deb hears about a release but cannot install it.</summary>"""
    _publish(server, _make_deb(tmp_path))
    u = make(packaged=False)
    u.check()
    _settle(app, u)
    assert u.state == "available" and not u.can_install and "not installed from the .deb" in u.message
    u.install()
    assert u.state == "available"
    assert Updater(u.settings).packaged is False  # this checkout knows what it is


def test_quit_waits_for_an_install(app, server, make, tmp_path):
    """<summary>A quit asked for during an install is held, then carried out instead of a restart.</summary>"""
    _publish(server, _make_deb(tmp_path))
    u = make()
    assert u.hold_quit() is False
    u.check()
    _settle(app, u)
    u.changed.connect(lambda: u.state == "installing" and not u._quit_when_done and u.hold_quit())
    u.install()
    _settle(app, u)
    assert u.events == ["quit"]


def test_wait_for_exit():
    """<summary>The new copy waits for the old one, but not for ever.</summary>"""
    child = subprocess.Popen(["sleep", "0.3"])
    threading.Thread(target=child.wait, daemon=True).start()
    start = time.monotonic()
    wait_for_exit(str(child.pid), 10)
    assert 0.2 < time.monotonic() - start < 5
    start = time.monotonic()
    wait_for_exit(str(os.getpid()), 0.3)
    assert time.monotonic() - start < 2


@pytest.mark.parametrize("pid", ["", "\u00b2", "\u0663", "-1", "../self", "self"])
def test_wait_for_exit_ignores_anything_but_a_number(pid):
    """<summary>A damaged argument neither crashes the start nor holds it up.</summary>"""
    start = time.monotonic()
    wait_for_exit(pid, 5)
    assert time.monotonic() - start < 1


# ---- the window

def test_window_tray_and_about_follow_the_updater(app, server, make, tmp_path, monkeypatch):
    """<summary>An offer shows in the tray menu and the About box, and a restart starts the launcher.</summary>"""
    QSettings.setPath(QSettings.Format.NativeFormat, QSettings.Scope.UserScope, str(tmp_path))
    from pixelate import gui
    from pixelate.tray import TrayIcon

    win = gui.MainWindow()
    win.tray = TrayIcon(win, QIcon(), win.quit_app)
    _publish(server, _make_deb(tmp_path))
    u = make()
    win.use_updater(u)
    box = gui.UpdateBox(u)
    assert not win.tray.update_action.isVisible() and box.install_btn.isHidden()
    u.check(manual=False)
    _settle(app, u)
    assert win.tray.update_action.isVisible() and "1.0.4" in win.tray.update_action.text()
    assert not box.install_btn.isHidden() and "1.0.4" in box.message.text()
    assert gui.AboutDialog(win, u).findChild(gui.UpdateBox) and not gui.AboutDialog(win).findChild(gui.UpdateBox)

    u.state = "installing"
    win.quit_app()
    assert win._shut_down is False  # held until the install ends
    u.state = "upToDate"
    started = []
    monkeypatch.setattr(gui.QProcess, "startDetached", lambda program, args: started.append((program, args)) or True)
    win._restart_updated()
    assert started == [("/usr/bin/pixelate", ["--after-update", str(os.getpid())])]
    assert win._shut_down is True
