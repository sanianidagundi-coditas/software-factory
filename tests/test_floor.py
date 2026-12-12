"""Factory Floor reporting: protocol, timing, rate guard and never crashing the factory."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from factory.floor import MAX_LINKS, STAGES, Floor, endpoint, https_repo_url
from factory.runner import parse_counts
from factory.state import State

TOKEN = "ft_test_token"


class Recorder:
    """A local stand-in for the Factory Floor server."""

    def __init__(self, status: int = 202, delay: float = 0.0):
        self.events: list[dict] = []
        self.headers: list[dict] = []
        self.status = status
        self.delay = delay
        rec = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if rec.delay:
                    time.sleep(rec.delay)
                rec.headers.append(dict(self.headers))
                rec.events.append(json.loads(body))
                reply = {"problems": ["stage 'x' is not in stages"]} if rec.status == 400 else {"ok": True}
                data = json.dumps(reply).encode()
                try:
                    self.send_response(rec.status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(data)))
                    self.end_headers()
                    self.wfile.write(data)
                except OSError:
                    pass  # client gave up (the slow-server test): expected

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def types(self):
        return [e["type"] for e in self.events]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def rec():
    r = Recorder()
    yield r
    r.close()


def make_floor(url, **kw):
    logs = []
    kw.setdefault("interval_s", 0.2)
    kw.setdefault("min_gap_s", 0.05)
    kw.setdefault("timeout_s", 1.0)
    return Floor(url, TOKEN, log=logs.append, **kw), logs


def wait_for(cond, timeout=3.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.02)
    return False


def test_protocol_order_and_fields(rec):
    floor, logs = make_floor(rec.url, usage=lambda: {"llm_calls": 3, "by_model": [
        {"model": "m:free", "input_tokens": 10, "output_tokens": 5, "cost_usd": 0.0}]})
    floor.start()
    first = rec.events[0]
    assert first["type"] == "pipeline" and first["stages"] == STAGES and first["stage"] == "preflight"
    assert len(STAGES) <= 20 and len(set(STAGES)) == len(STAGES) and all(len(s) <= 30 for s in STAGES)

    floor.set(stage="build", now="T1 build: " + "x" * 400)
    floor.progress(1, 4)
    floor.tests(41, 3)
    assert wait_for(lambda: "stage_change" in rec.types())
    change = next(e for e in rec.events if e["type"] == "stage_change")
    assert change["stage"] == "build" and change["status"] == "working"
    assert len(change["now"]) == 200

    assert wait_for(lambda: "heartbeat" in rec.types())  # timer keeps beating with no changes
    beat = [e for e in rec.events if e["type"] == "heartbeat"][-1]
    assert beat["progress"] == {"done": 1, "total": 4} and beat["tests"] == {"passed": 41, "failed": 3}
    assert beat["usage"]["by_model"][0]["model"] == "m:free" and beat["human_interventions"] == 0

    floor.done("3/4 tasks merged")
    n = len(rec.events)
    time.sleep(0.5)
    assert len(rec.events) == n, "nothing may be sent after done"
    assert rec.events[-1]["type"] == "done" and rec.events[-1]["status"] == "done"
    assert rec.events[-1]["message"] == "3/4 tasks merged"
    assert rec.types().count("done") == 1
    for h in rec.headers:
        assert h["Authorization"] == f"Bearer {TOKEN}" and h["Content-Type"] == "application/json"
        assert not h["User-Agent"].startswith("Python-urllib")  # blocked by bot filters (403 / 1010)
    assert any(l.startswith("floor: heartbeat sent stage=build status=working tasks 1/4") for l in logs)
    assert TOKEN not in "".join(logs)
    floor.done("again")  # second call is a no-op
    assert rec.types().count("done") == 1


def test_status_change_sends_heartbeat_immediately(rec):
    floor, _ = make_floor(rec.url, interval_s=60)
    floor.start()
    floor.set(status="blocked", now="every model failing")
    assert wait_for(lambda: len(rec.events) >= 2, timeout=1.0)
    assert rec.events[1]["type"] == "heartbeat" and rec.events[1]["status"] == "blocked"
    floor.done("x")


def test_every_step_sends_a_heartbeat_without_waiting_for_the_timer(rec):
    floor, _ = make_floor(rec.url, interval_s=60, min_gap_s=0.05)
    floor.start()
    steps = [
        (lambda: floor.set(now="T1: builder writing code"), lambda e: e["now"] == "T1: builder writing code"),
        (floor.agent_started, lambda e: e["agents_active"] == 1),
        (lambda: floor.tests(5, 1), lambda e: e.get("tests") == {"passed": 5, "failed": 1}),
        (floor.agent_finished, lambda e: e["agents_active"] == 0),
        (lambda: floor.progress(1, 3), lambda e: e.get("progress") == {"done": 1, "total": 3}),
        (floor.human_intervention, lambda e: e["human_interventions"] == 1),
    ]
    for step, seen in steps:
        n = len(rec.events)
        step()
        assert wait_for(lambda: len(rec.events) > n and seen(rec.events[-1]), timeout=1.0)
        assert rec.events[-1]["type"] == "heartbeat"
    n = len(rec.events)
    floor.set(now="T1: builder writing code")  # nothing changed: no extra send
    floor.progress(1, 3)
    time.sleep(0.3)
    assert len(rec.events) == n
    floor.done("x")


def test_board_never_goes_quiet_longer_than_the_interval(rec):
    """Heartbeats keep coming on the timer, with or without steps in between, until done."""
    floor, _ = make_floor(rec.url, interval_s=0.3, min_gap_s=0.05)
    stamps = []
    orig = floor._post
    floor._post = lambda body, **kw: (stamps.append(time.monotonic()), orig(body, **kw))[1]
    floor.start()
    for i in range(6):  # a few steps, then silence: the timer must keep beating
        floor.set(now=f"step {i}")
        time.sleep(0.1)
    time.sleep(1.5)
    floor.done("x")
    gaps = [b - a for a, b in zip(stamps, stamps[1:])]
    assert len(stamps) >= 8 and max(gaps) < 0.3 + 0.25, gaps
    assert rec.types().count("heartbeat") >= 4


def test_rate_guard_coalesces_bursts(rec):
    floor, _ = make_floor(rec.url, interval_s=60, min_gap_s=0.5)
    floor.start()
    for i in range(50):
        floor.set(stage=STAGES[i % len(STAGES)], now=f"step {i}")
    time.sleep(1.2)
    changes = [e for e in rec.events if e["type"] == "stage_change"]
    assert 1 <= len(changes) <= 4  # ~1 per 0.5 s, not 50
    assert wait_for(lambda: rec.events[-1]["now"] == "step 49")  # latest state still delivered
    floor.done("x")


def test_links_capped_repo_kept(rec):
    floor, _ = make_floor(rec.url)
    floor.add_link("repo", "https://github.com/o/r")
    for i in range(8):
        floor.add_link(f"pr-T{i}", f"https://github.com/o/r/pull/{i}")
    floor.add_link("local", ".factory/prs/x.md")  # not a URL: ignored
    floor.done("x")
    links = rec.events[-1]["links"]
    assert len(links) == MAX_LINKS and "repo" in links and "pr-T7" in links and "pr-T0" not in links


def test_disabled_without_url_or_token(rec):
    for floor in (Floor("", TOKEN), Floor(rec.url, "")):
        assert not floor.enabled
        floor.start()
        floor.set(stage="build")
        floor.done("x")
    assert rec.events == []


@pytest.mark.parametrize("status", [400, 401, 429, 500])
def test_server_errors_never_raise(status):
    r = Recorder(status=status)
    try:
        floor, logs = make_floor(r.url, done_tries=2)
        floor.start()
        floor.set(stage="build")
        time.sleep(0.3)
        floor.done("x")  # must return normally
        assert logs, "errors are logged"
        if status == 400:
            assert any("not in stages" in l for l in logs)
        if status == 401:  # paused after the 401, but done is still tried
            assert r.types()[0] == "pipeline" and r.types()[-1] == "done"
            assert "stage_change" not in r.types()
    finally:
        r.close()


def test_unreachable_and_slow_server_never_raise():
    floor, logs = make_floor("http://127.0.0.1:9", done_tries=1, timeout_s=0.3)
    floor.start()
    floor.set(stage="build")
    floor.done("x")
    assert any("send failed" in l for l in logs)
    assert TOKEN not in "".join(logs)

    slow = Recorder(delay=1.0)
    try:
        floor, logs = make_floor(slow.url, timeout_s=0.2, done_tries=1)
        started = time.monotonic()
        floor.start()
        floor.done("x")
        assert time.monotonic() - started < 3
    finally:
        slow.close()


def test_helpers():
    assert endpoint("http://h:8787") == "http://h:8787/v1/events"
    assert endpoint("http://h:8787/v1/events/") == "http://h:8787/v1/events"
    assert https_repo_url("git@github.com:org/repo.git") == "https://github.com/org/repo"
    assert https_repo_url("https://user:tok@github.com/org/repo.git") == "https://github.com/org/repo"
    assert https_repo_url("") == ""


def test_state_usage_report(tmp_path):
    s = State(tmp_path)
    assert s.usage_report() == {}
    s.add_usage("a:free", 100, 10, cost_usd=0.0)
    s.add_usage("a:free", 50, 5, cost_usd=0.0)
    s.add_usage("local", 7, 3)
    rep = s.usage_report()
    assert rep["llm_calls"] == 3
    a, local = rep["by_model"]
    assert a == {"model": "a:free", "input_tokens": 150, "output_tokens": 15, "cost_usd": 0.0}
    assert "cost_usd" not in local
    assert (s.tokens_in, s.tokens_out) == (157, 18)


@pytest.mark.parametrize("output,expected", [
    ("..F.\n==== 1 failed, 3 passed in 0.12s ====", (3, 1)),
    ("41 passed in 1.0s", (41, 0)),
    ("2 failed, 5 passed, 1 error in 3s", (5, 3)),
    ("Test Suites: 1 failed, 2 passed, 3 total\nTests:       3 failed, 41 passed, 44 total", (41, 3)),
    (" Tests  2 failed | 10 passed (12)", (10, 2)),
    ("test result: ok. 5 passed; 0 failed; 0 ignored\ntest result: FAILED. 2 passed; 1 failed;", (7, 1)),
    ("Tests run: 3, Failures: 0, Errors: 0, Skipped: 0\nTests run: 10, Failures: 1, Errors: 1, Skipped: 2", (6, 2)),
    ("Ran 5 tests in 0.01s\n\nFAILED (failures=1, errors=1)", (3, 2)),
    ("Ran 4 tests in 0.01s\n\nOK", (4, 0)),
    ("=== RUN TestA\n--- PASS: TestA (0.00s)\n--- FAIL: TestB (0.00s)\n--- PASS: TestC", (2, 1)),
    ("build ok, nothing recognisable", (None, None)),
])
def test_parse_counts(output, expected):
    assert parse_counts(output) == expected
