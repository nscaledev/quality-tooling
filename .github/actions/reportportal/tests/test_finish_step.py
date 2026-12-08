"""Run the real script's finish step against a stand-in ReportPortal and check what it writes."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import NamedTuple

import pytest
from github_outputs import read_outputs

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "reportportal.py"

# What a launch answers to each successive read of its test total, the last answer repeating.
# None is a 404, as a launch gives for a moment after it starts.
LAUNCH_TOTALS: dict[str, list[int | None]] = {"full": [3], "short": [2], "lagging": [None, 1, 3], "one": [1]}

# What pytest writes for one test whose assertion and fixture teardown both fail: two test cases, one name.
SPLIT_FAILURE = (
    '<testsuites><testsuite><testcase classname="test_split" name="test_both"><failure message="assert False"/></testcase>'
    '<testcase classname="test_split" name="test_both"><error message="teardown failed"/></testcase></testsuite></testsuites>'
)

# What a launch answers to each successive read of its test counts by outcome, the last answer repeating.
LAUNCH_COUNTS: dict[str, list[dict[str, int]]] = {
    "skips-only-besides-passes": [{"total": 5, "passed": 4, "skipped": 1}],
    "a-failure": [{"total": 5, "passed": 3, "failed": 1, "skipped": 1}],
    "all-skipped": [{"total": 2, "skipped": 2}],
    "failure-arrives-late": [{"total": 4, "passed": 3, "skipped": 1}, {"total": 5, "passed": 3, "failed": 1, "skipped": 1}],
    "never-settles": [{"total": n, "passed": n} for n in range(1, 10)],
}

THREE_TESTS = '<testsuites><testsuite><testcase name="a"/><testcase name="b"/><testcase name="c"/></testsuite></testsuites>'


@pytest.fixture
def finish_requests() -> list[dict[str, object]]:
    """The bodies of the finish requests the stand-in receives."""
    return []


@pytest.fixture
def stand_in(finish_requests: list[dict[str, object]]) -> Iterator[str]:
    """Serve the finish and launch-read endpoints on a free local port and yield its URL."""
    reads: dict[str, int] = {}

    class Handler(BaseHTTPRequestHandler):
        def _answer(self, status: int, body: dict[str, object]) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps(body).encode())

        def do_PUT(self) -> None:  # a finish request
            finish_requests.append(json.loads(self.rfile.read(int(self.headers.get("Content-Length", 0)))))
            self._answer(200, {})

        def do_GET(self) -> None:  # a read of the launch's test total
            launch = self.path.rsplit("/", 1)[-1]
            if launch in LAUNCH_COUNTS:
                counts = LAUNCH_COUNTS[launch]
                executions = counts[min(reads.get(launch, 0), len(counts) - 1)]
                reads[launch] = reads.get(launch, 0) + 1
                self._answer(200, {"statistics": {"executions": executions}})
                return
            answers = LAUNCH_TOTALS.get(launch, [0])
            total = answers[min(reads.get(launch, 0), len(answers) - 1)]
            reads[launch] = reads.get(launch, 0) + 1
            if total is None:
                self._answer(404, {})
            else:
                self._answer(200, {"statistics": {"executions": {"total": total} if total else {}}})

        def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - signature fixed by the base class
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}"
    server.shutdown()
    server.server_close()
    thread.join()


def finish(tmp_path: Path, **env: str) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
    """Run the finish step as the action does and return the process and the outputs it wrote."""
    outputs = tmp_path / "output"
    outputs.touch()
    environment = {"PATH": os.environ["PATH"], "GITHUB_OUTPUT": str(outputs), "RP_PROJECT_NAME": "p", "RP_API_KEY": "k", **env}
    process = subprocess.run(
        [sys.executable, str(SCRIPT), "finish"], env=environment, cwd=tmp_path, capture_output=True, text=True, timeout=60, check=False
    )
    return process, read_outputs(outputs)


class Scenario(NamedTuple):
    """A launch for the stand-in to play, how long the step may wait for it, and what the step should report."""

    launch: str
    timeout: str
    outputs: dict[str, str]
    warning: str = ""
    junit: str = THREE_TESTS


@pytest.mark.parametrize(
    "scenario",
    [
        pytest.param(Scenario("full", "1", {"complete": "true", "reported-items": "3", "expected-items": "3"}), id="all-reached"),
        pytest.param(
            Scenario(
                "short",
                "1",
                {"complete": "false", "reported-items": "2", "expected-items": "3"},
                "The job ran 3 tests and the launch holds 2",
            ),
            id="two-of-three",
        ),
        # The launch answers 404, then one test, then three: two polls, so the timeout has to outlast them.
        pytest.param(Scenario("lagging", "10", {"complete": "true", "reported-items": "3", "expected-items": "3"}), id="still-filling"),
        # One execution that pytest wrote as two test cases (a failing assertion, then a failing teardown).
        pytest.param(
            Scenario("one", "1", {"complete": "true", "reported-items": "1", "expected-items": "1"}, junit=SPLIT_FAILURE),
            id="split-failure-and-teardown",
        ),
    ],
)
def test_reports_whether_every_test_reached_the_launch(tmp_path: Path, stand_in: str, scenario: Scenario) -> None:
    """Given a launch holding all, some, or eventually all of the job's tests, the step reports it and exits zero."""
    # Arrange
    (tmp_path / "results.xml").write_text(scenario.junit)

    # Act
    process, outputs = finish(
        tmp_path,
        RP_LAUNCH_UUID=scenario.launch,
        RP_ENDPOINT=stand_in,
        INPUT_JUNIT_PATHS=str(tmp_path / "results.xml"),
        INPUT_COMPLETENESS_TIMEOUT=scenario.timeout,
    )

    # Assert
    assert process.returncode == 0
    assert outputs == scenario.outputs
    assert scenario.warning in process.stdout


@pytest.mark.parametrize(
    "environment",
    [
        pytest.param({"RP_ENDPOINT": "http://127.0.0.1:9"}, id="launch-unreachable"),
        pytest.param({}, id="unexpected-error"),
    ],
)
def test_a_launch_that_cannot_be_checked_is_incomplete(tmp_path: Path, environment: dict[str, str]) -> None:
    """Given a launch the step cannot reach, or an environment missing its endpoint, it reports incomplete and exits zero."""
    # Arrange
    (tmp_path / "results.xml").write_text(THREE_TESTS)

    # Act
    process, outputs = finish(tmp_path, RP_LAUNCH_UUID="x", INPUT_JUNIT_PATHS=str(tmp_path / "results.xml"), **environment)

    # Assert
    assert process.returncode == 0
    assert outputs == {"complete": "false"}


@pytest.mark.parametrize(
    ("junit_paths", "expected_outputs"),
    [
        pytest.param("none-*.xml", {"complete": "false", "expected-items": "0"}, id="no-junit-files"),
        pytest.param("", {}, id="no-check-requested"),
    ],
)
def test_a_missing_or_unrequested_check(tmp_path: Path, stand_in: str, junit_paths: str, expected_outputs: dict[str, str]) -> None:
    """Given JUnit patterns that match nothing the step reports incomplete, and given no check requested it stays silent."""
    # Act
    process, outputs = finish(
        tmp_path,
        RP_LAUNCH_UUID="full",
        RP_ENDPOINT=stand_in,
        INPUT_JUNIT_PATHS=str(tmp_path / junit_paths) if junit_paths else "",
    )

    # Assert
    assert process.returncode == 0
    assert outputs == expected_outputs


def test_a_file_reached_by_two_spellings_is_counted_once(tmp_path: Path, stand_in: str) -> None:
    """Given the same JUnit file named twice with different spellings, the step still reports three of three."""
    # Arrange
    (tmp_path / "results.xml").write_text(THREE_TESTS)

    # Act
    process, outputs = finish(
        tmp_path, RP_LAUNCH_UUID="full", RP_ENDPOINT=stand_in, INPUT_JUNIT_PATHS="results.xml ./results.xml", INPUT_COMPLETENESS_TIMEOUT="1"
    )

    # Assert
    assert process.returncode == 0
    assert outputs == {"complete": "true", "reported-items": "3", "expected-items": "3"}


@pytest.mark.parametrize("timeout", ["inf", "1e309", "nan"])
def test_a_non_finite_timeout_is_incomplete_and_does_not_hang(tmp_path: Path, stand_in: str, timeout: str) -> None:
    """Given a timeout that is infinite or not a number, the step names the input, reports incomplete and exits zero."""
    # Arrange
    (tmp_path / "results.xml").write_text(THREE_TESTS)

    # Act
    process, outputs = finish(
        tmp_path,
        RP_LAUNCH_UUID="short",
        RP_ENDPOINT=stand_in,
        INPUT_JUNIT_PATHS=str(tmp_path / "results.xml"),
        INPUT_COMPLETENESS_TIMEOUT=timeout,
    )

    # Assert
    assert process.returncode == 0
    assert outputs == {"complete": "false"}
    assert "completeness-timeout must be a finite number of seconds" in process.stdout


@pytest.mark.parametrize(
    ("launch", "status"),
    [
        pytest.param("skips-only-besides-passes", "PASSED", id="passes-and-skips"),
        pytest.param("a-failure", None, id="a-failure-is-left-to-reportportal"),
        pytest.param("all-skipped", None, id="nothing-passed-is-left-to-reportportal"),
        pytest.param("failure-arrives-late", None, id="a-late-failure-is-not-overridden"),
        pytest.param("never-settles", None, id="counts-still-changing"),
    ],
)
def test_a_launch_that_passed_with_skips_is_finished_as_passed(
    tmp_path: Path, stand_in: str, finish_requests: list[dict[str, object]], launch: str, status: str | None
) -> None:
    """Given skips-fail-launch false, only a launch with passes and no failures is finished as PASSED, once its counts settle."""
    # Act
    process, _ = finish(tmp_path, RP_LAUNCH_UUID=launch, RP_ENDPOINT=stand_in, INPUT_SKIPS_FAIL_LAUNCH="false")

    # Assert
    assert process.returncode == 0
    assert [request.get("status") for request in finish_requests] == [status]


@pytest.mark.parametrize("setting", ["true", ""])
def test_skips_keep_failing_the_launch_unless_asked_otherwise(
    tmp_path: Path, stand_in: str, finish_requests: list[dict[str, object]], setting: str
) -> None:
    """Given skips-fail-launch left at its default, the finish request carries no status and ReportPortal decides."""
    # Act
    process, _ = finish(tmp_path, RP_LAUNCH_UUID="skips-only-besides-passes", RP_ENDPOINT=stand_in, INPUT_SKIPS_FAIL_LAUNCH=setting)

    # Assert
    assert process.returncode == 0
    assert [request.get("status") for request in finish_requests] == [None]


def test_an_unreadable_launch_is_still_finished_without_a_status(tmp_path: Path) -> None:
    """Given a launch whose counts cannot be read, the step warns, still exits zero and sends no status."""
    # Act
    process, _ = finish(tmp_path, RP_LAUNCH_UUID="x", RP_ENDPOINT="http://127.0.0.1:9", INPUT_SKIPS_FAIL_LAUNCH="false")

    # Assert
    assert process.returncode == 0
    assert "ReportPortal launch status not set" in process.stdout
