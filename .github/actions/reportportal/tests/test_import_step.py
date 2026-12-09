"""Replay JUnit files into a launch: what the import step sends to ReportPortal and what it writes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any, NamedTuple

import pytest
import reportportal as rp
from github_outputs import read_outputs

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reportportal.py"
LAUNCH = "finished-launch"

# A hardware run: one pass, one failure, one test whose setup and teardown both error, and one skip.
HARDWARE_RUN = """<testsuites><testsuite>
<testcase classname="test_enrol" name="test_enrol" time="120.5"/>
<testcase classname="test_adopt" name="test_adopt" time="60"><failure message="SLURM_ADOPT_FAILED">trace</failure></testcase>
<testcase classname="test_burn_in" name="test_dcgmi[a]" time="30"><error message="setup failed">boom</error></testcase>
<testcase classname="test_burn_in" name="test_dcgmi[a]" time="0.5"><error message="teardown failed"/></testcase>
<testcase classname="test_firmware" name="test_firmware" time="9"><skipped message="no firmware"/></testcase>
</testsuite></testsuites>"""

ONE_PASS = '<testsuites><testsuite><testcase classname="t" name="x" time="9000"/></testsuite></testsuites>'


class Sent(NamedTuple):
    method: str
    path: str
    body: dict[str, Any]


class StandIn(NamedTuple):
    url: str
    sent: list[Sent]
    held: dict[str, int]  # the failed and passed tests the launch held before the replay
    reject_items: dict[str, bool]


@pytest.fixture
def stand_in() -> Iterator[StandIn]:
    """Serve a finished launch and the endpoints the replay writes to, and record every request."""
    sent: list[Sent] = []
    held = {"failed": 0, "passed": 0}
    reject_items = {"on": False}
    counter = iter(range(1, 1000))

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: dict[str, Any]) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_GET(self) -> None:  # noqa: N802 - name fixed by the base class; a read of the finished launch
            sent.append(Sent("GET", self.path, {}))
            started = int(time.time() * 1000)  # the launch started just now, so replayed tests must not start before it
            self._answer(200, {"name": "e2e-stg", "startTime": started, "statistics": {"executions": held}})

        def _write(self) -> None:
            body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0))) or b"{}")
            sent.append(Sent(self.command, self.path, body))
            if reject_items["on"] and self.command == "POST" and "/item" in self.path:
                self._answer(500, {})
            else:
                # A rerun answers with the launch it reopened, not a new one.
                self._answer(201 if self.command == "POST" else 200, {"id": body.get("rerunOf") or f"id-{next(counter)}"})

        do_POST = do_PUT = _write  # noqa: N815 - names fixed by the base class

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature fixed by the base class
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield StandIn(f"http://127.0.0.1:{server.server_port}", sent, held, reject_items)
    server.shutdown()
    server.server_close()
    thread.join()


def run_import(tmp_path: Path, endpoint: str, junit: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run the import step as the action does, on a JUnit file with the given content."""
    results = tmp_path / "hardware.xml"
    results.write_text(junit)
    outputs = tmp_path / "output"
    outputs.touch()
    environment = {
        "PATH": os.environ["PATH"],
        "GITHUB_OUTPUT": str(outputs),
        "ENDPOINT": endpoint,
        "INPUT_PROJECT": "p",
        "INPUT_API_KEY": "k",
        "INPUT_JUNIT_PATHS": str(results),
        "INPUT_LAUNCH_UUID": LAUNCH,
    }
    process = subprocess.run(
        [sys.executable, str(SCRIPT), "import"], env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False
    )
    return process, read_outputs(outputs)


def test_a_finished_launch_is_reopened_and_each_test_is_replayed_with_its_status_and_text(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a run with a pass, a failure, a setup-and-teardown error and a skip, when it is replayed into a finished launch, the launch is reopened and gets one item per test with the right status."""
    # Arrange, Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN)

    # Assert
    sent = stand_in.sent
    assert process.returncode == 0
    assert outputs["imported"] == "true"
    reopen = next(s for s in sent if s.method == "POST" and s.path.endswith("/launch"))
    assert (reopen.body["rerun"], reopen.body["rerunOf"], reopen.body["name"]) == (True, LAUNCH, "e2e-stg")
    steps = {s.body["name"] for s in sent if s.method == "POST" and s.body.get("type") == "STEP"}
    assert steps == {"test_enrol::test_enrol", "test_adopt::test_adopt", "test_burn_in::test_dcgmi[a]", "test_firmware::test_firmware"}
    finished = [s.body for s in sent if s.method == "PUT" and "/item/" in s.path and "status" in s.body]
    assert sorted(body["status"] for body in finished) == ["FAILED", "FAILED", "PASSED", "SKIPPED"]
    skip = next(body for body in finished if body["status"] == "SKIPPED")
    assert skip["issue"] == {"issueType": "NOT_ISSUE"}  # a skip must not become a defect to investigate
    logs = [s.body["message"] for s in sent if s.path.endswith("/log/entry")]
    assert any("SLURM_ADOPT_FAILED" in message and "trace" in message for message in logs)
    assert next(s for s in sent if s.path.endswith(f"/{LAUNCH}/finish")).body["status"] == "FAILED"


def test_failures_the_launch_already_held_keep_it_failed_when_the_replay_passes(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a launch whose live tests include a failure, when only passing tests are replayed, it is finished FAILED, because a plain second finish would keep its old status."""
    # Arrange
    stand_in.held["failed"] = 1

    # Act
    run_import(tmp_path, stand_in.url, ONE_PASS)

    # Assert
    assert next(s for s in stand_in.sent if s.path.endswith(f"/{LAUNCH}/finish")).body["status"] == "FAILED"


def test_replayed_tests_follow_each_other_and_never_start_before_the_launch(tmp_path: Path, stand_in: StandIn) -> None:
    """Given tests that took 120.5 s and 60 s, and a launch that started just now, the second starts when the first ended, and none start before the launch, which ReportPortal would drop."""
    # Arrange
    before = int(time.time() * 1000)
    junit = (
        '<testsuites><testsuite><testcase classname="t" name="a" time="120.5"/><testcase classname="t" name="b" time="60"/>'
        "</testsuite></testsuites>"
    )

    # Act
    run_import(tmp_path, stand_in.url, junit)

    # Assert
    starts = [s.body["startTime"] for s in stand_in.sent if s.method == "POST" and s.body.get("type") in {"SUITE", "STEP"}]
    assert starts[0] >= before  # a launch that is younger than the replay clamps it
    steps = [s.body["startTime"] for s in stand_in.sent if s.method == "POST" and s.body.get("type") == "STEP"]
    assert steps[1] - steps[0] == 120_500


def test_skipped_tests_alone_do_not_fail_a_launch() -> None:
    """Given a pass and a skip, the launch is PASSED, as for a live run that does not count skips as failures."""
    # Arrange
    results = [rp.JunitResult("s", "a", "PASSED", 1, ""), rp.JunitResult("s", "b", "SKIPPED", 1, "")]

    # Act, Assert
    assert rp.launch_status(results) == "PASSED"
    assert rp.launch_status([rp.JunitResult("s", "b", "SKIPPED", 1, "")]) is None


def test_the_worst_of_a_tests_setup_call_and_teardown_results_is_what_counts(tmp_path: Path) -> None:
    """Given a passing test whose teardown errors, when the file is read, it is one failed test with both durations."""
    # Arrange
    junit = tmp_path / "run.xml"
    junit.write_text(
        '<testsuites><testsuite><testcase classname="t" name="x" time="2"/>'
        '<testcase classname="t" name="x" time="1"><error message="teardown"/></testcase></testsuite></testsuites>'
    )

    # Act
    results = rp.read_junit(str(junit))

    # Assert
    assert [(r.status, r.seconds) for r in results] == [("FAILED", 3.0)]


def test_a_failure_midway_finishes_the_reopened_launch_and_warns(tmp_path: Path, stand_in: StandIn) -> None:
    """Given ReportPortal rejecting a test after the launch was reopened, when the replay fails, the launch is finished, not left in progress with its earlier results hidden, and the job still passes."""
    # Arrange
    stand_in.reject_items["on"] = True

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN)

    # Assert
    assert process.returncode == 0
    assert outputs["imported"] == "false"
    assert "::warning title=ReportPortal import failed::" in process.stdout
    assert any(s.method == "PUT" and s.path.endswith(f"/{LAUNCH}/finish") for s in stand_in.sent)


def test_a_file_without_test_cases_is_a_lost_run_and_leaves_the_launch_alone(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a JUnit file with no test cases, when it is replayed, the launch is not touched and imported is false."""
    # Arrange, Act
    process, outputs = run_import(tmp_path, stand_in.url, "<testsuites><testsuite/></testsuites>")

    # Assert
    assert outputs["imported"] == "false"
    assert "No test cases found" in process.stdout
    assert stand_in.sent == []
