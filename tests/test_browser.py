"""Browser check plumbing: server start/stop, tool gating and step validation.

The real-browser part runs only when Playwright and Chromium are installed.
"""

import socket
import sys
import urllib.request

import pytest

from factory.browser import Browser
from factory.tools import ToolError, Toolbox


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def make_site(tmp_path):
    (tmp_path / "index.html").write_text("<html><body><h1>Hello factory</h1>"
                                         "<button onclick=\"document.body.innerHTML+='<p>Saved</p>'\">Save</button>"
                                         "</body></html>")
    port = free_port()
    cmd = f'"{sys.executable}" -m http.server {port} --bind 127.0.0.1'
    return Browser(tmp_path, [cmd], f"http://127.0.0.1:{port}", tmp_path / ".factory" / "screenshots",
                   log=lambda m: None, startup_timeout_s=30)


def test_servers_start_and_stop(tmp_path):
    b = make_site(tmp_path)
    try:
        b.ensure_up()
        assert b._up() and len(b.procs) == 1
        assert b"Hello factory" in urllib.request.urlopen(b.base_url, timeout=5).read()
    finally:
        b.stop()
    assert not b.procs and not b._up()


def test_tool_hidden_until_the_app_can_be_served(tmp_path):
    tb = Toolbox(tmp_path)
    names = lambda role: [s["function"]["name"] for s in tb.specs_for(role)]
    assert "browser_check" not in names("review_task")
    with pytest.raises(ToolError, match="No browser check"):
        tb.call("browser_check", {"path": "/"})
    tb.browser = make_site(tmp_path)
    assert "browser_check" in names("review_task") and "browser_check" in names("builder")
    assert "browser_check" not in names("planner")
    with pytest.raises(ToolError, match="Each step"):
        tb.call("browser_check", {"path": "/", "steps": [{"hover": "x"}]})


def test_click_through_and_screenshot(tmp_path):
    pytest.importorskip("playwright.sync_api")
    b = make_site(tmp_path)
    try:
        try:
            out = b.check("/", [{"click": "text=Save"}], ["Hello factory", "Saved"])
        except Exception as e:  # Playwright installed but no Chromium
            pytest.skip(f"no browser available: {e}")
    finally:
        b.stop()
    assert out.startswith("BROWSER CHECK PASSED"), out
    assert list((tmp_path / ".factory" / "screenshots").glob("*.png"))
