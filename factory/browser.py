"""Real-browser checks: start the app, click through a page like a person, screenshot it.

The toolbox starts the app's dev servers itself (agents may not start servers), waits until the web
URL answers, and drives headless Chromium with Playwright. Servers are stopped after every task.
Needs: pip install playwright && python -m playwright install chromium.
"""

from __future__ import annotations

import os
import re
import signal
import subprocess
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

STEP_KINDS = ("goto", "click", "fill", "press", "select", "check", "wait_for")


class BrowserError(RuntimeError):
    pass


def slug(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")[:40] or "page"


class Browser:
    def __init__(self, repo: Path, serve_cmds: list[str], base_url: str, shots_dir: Path,
                 log: Callable[[str], None] = print, startup_timeout_s: float = 180):
        self.repo = repo
        self.serve_cmds = [c for c in serve_cmds if c.strip()]
        self.base_url = base_url.rstrip("/")
        self.shots_dir = shots_dir
        self.log = log
        self.startup_timeout_s = startup_timeout_s
        self.procs: list[subprocess.Popen] = []
        self.shots = 0
        self.server_log = shots_dir.parent / "servers.log"

    # ------------------------------------------------------------ servers
    def _up(self) -> bool:
        try:
            with urllib.request.urlopen(self.base_url, timeout=3) as r:
                return r.status < 500
        except urllib.error.HTTPError as e:
            return e.code < 500
        except (urllib.error.URLError, OSError, ValueError):
            return False

    def ensure_up(self) -> None:
        if self.procs and self._up():
            return
        if not self.procs and self._up():
            return  # already running (started by a person or a previous run)
        self.stop()
        self.server_log.parent.mkdir(parents=True, exist_ok=True)
        out = self.server_log.open("a", encoding="utf-8")
        env = {**os.environ, "CI": "true", "BROWSER": "none"}
        flags = subprocess.CREATE_NEW_PROCESS_GROUP if os.name == "nt" else 0
        for cmd in self.serve_cmds:
            self.log(f"browser: starting `{cmd}`")
            self.procs.append(subprocess.Popen(cmd, shell=True, cwd=self.repo, stdout=out, stderr=subprocess.STDOUT,
                                               stdin=subprocess.DEVNULL, env=env, creationflags=flags,
                                               start_new_session=os.name != "nt"))
        deadline = time.monotonic() + self.startup_timeout_s
        while time.monotonic() < deadline:
            if self._up():
                return
            if all(p.poll() is not None for p in self.procs):
                break
            time.sleep(2)
        tail = self.server_log.read_text(encoding="utf-8", errors="replace")[-2500:]
        self.stop()
        raise BrowserError(f"The app did not answer at {self.base_url}. Server output:\n{tail}")

    def stop(self) -> None:
        for p in self.procs:
            if p.poll() is not None:
                continue
            try:
                if os.name == "nt":
                    subprocess.run(["taskkill", "/T", "/F", "/PID", str(p.pid)], capture_output=True)
                else:
                    os.killpg(p.pid, signal.SIGTERM)
                p.wait(timeout=15)
            except Exception:
                pass
        self.procs = []

    # -------------------------------------------------------------- check
    def check(self, path: str = "/", steps: list[dict[str, Any]] | None = None,
              expect_text: list[str] | None = None) -> str:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            raise BrowserError("Playwright is not installed on this machine "
                               "(pip install playwright && python -m playwright install chromium).") from None
        self.ensure_up()
        results: list[str] = []
        errors: list[str] = []
        failed = False
        self.shots += 1
        shot = self.shots_dir / f"{self.shots:03d}-{slug(path)}.png"
        self.shots_dir.mkdir(parents=True, exist_ok=True)
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            try:
                page = browser.new_page(viewport={"width": 1280, "height": 900})
                page.on("console", lambda m: errors.append(m.text) if m.type == "error" else None)
                page.on("pageerror", lambda e: errors.append(str(e)))
                page.goto(self.base_url + "/" + path.lstrip("/"), wait_until="networkidle", timeout=30000)
                for i, step in enumerate(steps or [], 1):
                    try:
                        results.append(f"step {i} ok: {self._step(page, step)}")
                    except Exception as e:
                        failed = True
                        results.append(f"step {i} FAILED: {step} -> {str(e).splitlines()[0][:300]}")
                        break
                for text in expect_text or []:
                    try:
                        page.get_by_text(text).first.wait_for(state="visible", timeout=5000)
                        results.append(f"text visible: {text!r}")
                    except Exception:
                        failed = True
                        results.append(f"text NOT visible: {text!r}")
                page.screenshot(path=str(shot), full_page=True)
                visible = page.inner_text("body")[:1500]
                final_url = page.url
            finally:
                browser.close()
        head = "BROWSER CHECK " + ("FAILED" if failed else "PASSED")
        return "\n".join([head, f"url: {final_url}", *results,
                          f"console errors: {errors[:10] if errors else 'none'}",
                          f"screenshot: {shot.relative_to(self.repo).as_posix() if self.repo in shot.parents else shot}",
                          "visible text (start):", visible])

    @staticmethod
    def _step(page, step: dict[str, Any]) -> str:
        kind = next((k for k in STEP_KINDS if k in step), None)
        if kind is None:
            raise BrowserError(f"unknown step; use one of {STEP_KINDS}")
        target = str(step[kind])
        if kind == "goto":
            page.goto(page.url.split("/", 3)[0] + "//" + page.url.split("/", 3)[2] + "/" + target.lstrip("/"),
                      wait_until="networkidle", timeout=30000)
        elif kind == "click":
            page.locator(target).first.click(timeout=10000)
        elif kind == "fill":
            page.locator(target).first.fill(str(step.get("value", "")), timeout=10000)
        elif kind == "press":
            page.locator(target).first.press(str(step.get("key", "Enter")), timeout=10000)
        elif kind == "select":
            page.locator(target).first.select_option(str(step.get("value", "")), timeout=10000)
        elif kind == "check":
            page.locator(target).first.check(timeout=10000)
        elif kind == "wait_for":
            page.locator(target).first.wait_for(state="visible", timeout=10000)
        page.wait_for_load_state("networkidle", timeout=15000)
        return f"{kind} {target}"
