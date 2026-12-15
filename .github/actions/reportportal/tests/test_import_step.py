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
# test-results-report's golden spool and the JUnit file it was built from, which its Go tests keep current.
GOLDEN = Path(__file__).resolve().parents[2] / "test-results-report" / "testdata"
# The workflow run the import step runs in, unless a test says otherwise.
THIS_RUN = {"GITHUB_RUN_ID": "1001", "GITHUB_RUN_ATTEMPT": "1"}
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
    reject_launch_log: dict[str, bool]
    reject_ai_logs: dict[str, bool]


@pytest.fixture
def stand_in() -> Iterator[StandIn]:
    """Serve a finished launch and the endpoints the replay writes to, and record every request."""
    sent: list[Sent] = []
    held = {"failed": 0, "passed": 0}
    reject_items = {"on": False}
    reject_launch_log = {"on": False}
    reject_ai_logs = {"on": False}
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
            item_refused = reject_items["on"] and self.command == "POST" and "/item" in self.path
            launch_log_refused = reject_launch_log["on"] and self.path.endswith("/log/entry") and "itemUuid" not in body
            ai_log_refused = reject_ai_logs["on"] and self.path.endswith("/log/entry") and body.get("level") == "INFO" and "itemUuid" in body
            if item_refused or launch_log_refused or ai_log_refused:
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
    yield StandIn(f"http://127.0.0.1:{server.server_port}", sent, held, reject_items, reject_launch_log, reject_ai_logs)
    server.shutdown()
    server.server_close()
    thread.join()


def run_import(
    tmp_path: Path,
    endpoint: str,
    junit: str,
    launch_log_path: str = "",
    test_history_path: str = "",
    run: dict[str, str] | None = None,
    shared: dict[str, str] | None = None,
    ai_defect_types: str = "",
) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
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
        "INPUT_LAUNCH_LOG_PATH": launch_log_path,
        "INPUT_TEST_HISTORY_PATH": test_history_path,
        "INPUT_AI_DEFECT_TYPES": ai_defect_types,
        **(THIS_RUN if run is None else run),
        **(shared or {}),  # what test-results-report shared through GITHUB_ENV earlier in the job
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


def launch_logs(sent: list[Sent]) -> list[Sent]:
    """The logs posted on the launch itself, which carry no item."""
    return [s for s in sent if s.path.endswith("/log/entry") and "itemUuid" not in s.body]


def test_the_launch_log_file_is_posted_on_the_launch_before_it_is_finished(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a failure analysis file, when the run is replayed, its text is posted as a log on the reopened launch with no item, before the launch is finished."""
    # Arrange
    analysis = tmp_path / "analysis.md"
    analysis.write_text("## Test Failure Analysis\nSLURM adopt failed on every node.\n")

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, str(analysis))

    # Assert
    assert process.returncode == 0
    assert (outputs["imported"], outputs["launch-log-attached"]) == ("true", "true")
    [log] = launch_logs(stand_in.sent)
    assert (log.body["launchUuid"], log.body["level"]) == (LAUNCH, "INFO")
    assert log.body["message"] == rp.MARKDOWN_MODE + "## Test Failure Analysis\nSLURM adopt failed on every node."
    finish = next(i for i, s in enumerate(stand_in.sent) if s.path.endswith(f"/{LAUNCH}/finish"))
    assert stand_in.sent.index(log) < finish


@pytest.mark.parametrize("content", [None, "  \n"], ids=["missing", "empty"])
def test_a_missing_or_empty_launch_log_file_is_skipped_and_the_tests_are_still_imported(
    tmp_path: Path, stand_in: StandIn, content: str | None
) -> None:
    """Given a launch-log-path that does not exist or holds only whitespace, such as a passing run with no analysis, the tests are imported and no launch log is sent."""
    # Arrange
    analysis = tmp_path / "analysis.md"
    if content is not None:
        analysis.write_text(content)

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, str(analysis))

    # Assert
    assert (outputs["imported"], outputs["launch-log-attached"]) == ("true", "false")
    assert "::notice title=ReportPortal launch log skipped::" in process.stdout
    assert launch_logs(stand_in.sent) == []


def test_a_refused_launch_log_is_warned_and_the_launch_is_still_finished(tmp_path: Path, stand_in: StandIn) -> None:
    """Given ReportPortal refusing the launch log, the step warns, still finishes the launch with its status, and reports the tests as imported."""
    # Arrange
    stand_in.reject_launch_log["on"] = True
    analysis = tmp_path / "analysis.md"
    analysis.write_text("analysis")

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, str(analysis))

    # Assert
    assert process.returncode == 0
    assert (outputs["imported"], outputs["launch-log-attached"]) == ("true", "false")
    assert "::warning title=ReportPortal launch log not attached::" in process.stdout
    assert next(s for s in stand_in.sent if s.path.endswith(f"/{LAUNCH}/finish")).body["status"] == "FAILED"


def test_a_long_launch_log_is_cut_with_a_note(tmp_path: Path) -> None:
    """Given a file longer than the limit, the text read for the launch log stops at the limit and says where the full text is."""
    # Arrange
    analysis = tmp_path / "analysis.md"
    analysis.write_text("x" * (rp.LAUNCH_LOG_LIMIT + 10))

    # Act
    text = rp.read_launch_log(str(analysis))

    # Assert
    assert text is not None
    body, note = text.split("\n\n", 1)
    assert body == "x" * rp.LAUNCH_LOG_LIMIT
    assert "job summary has the full text" in note


# A test-results-report spool annotation, as the spool writes it for a failed test.
ADOPT_AI = {
    "category": "infra/external",
    "what_failed": "Slurm adopt",
    "why_failed": "SLURM_ADOPT_FAILED",
    "likely_reason": "The node was still draining",
    "next_check": "Check the node's drain state.",
    "match_strategy": "single_pattern",
}


def write_spool(tmp_path: Path, *events: dict[str, Any]) -> str:
    """Write NDJSON spool lines, one per event, and return the file's path."""
    spool = tmp_path / "events.ndjson"
    spool.write_text("".join(json.dumps(event) + "\n" for event in events))
    return str(spool)


def spool_event(
    classname: str, name: str, ai: dict[str, str] | None = ADOPT_AI, status: str = "failed", run_id: str = "1001", run_attempt: int = 1
) -> dict[str, Any]:
    event: dict[str, Any] = {
        "run_id": run_id,
        "run_attempt": run_attempt,
        "test_id": f"{classname}::{name}",
        "status": status,
        "junit": {"classname": classname, "name": name},
    }
    if ai is not None:
        event["ai"] = ai
    return event


def ai_logs(sent: list[Sent]) -> list[dict[str, Any]]:
    return [s.body for s in sent if s.path.endswith("/log/entry") and s.body.get("level") == "INFO" and "itemUuid" in s.body]


def item_named(sent: list[Sent], step_name: str) -> str:
    """The uuid of the test item with this name: the one its finish request, the next status PUT after it was made, names."""
    made = next(index for index, s in enumerate(sent) if s.method == "POST" and s.body.get("name") == step_name)
    finish = next(s for s in sent[made:] if s.method == "PUT" and "/item/" in s.path and "status" in s.body)
    return finish.path.rsplit("/", 1)[1]


def test_a_failed_test_gets_the_ai_annotation_with_its_exact_junit_key(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a spool annotation keyed by the failed test's exact classname and name, it is posted as an INFO Markdown log on that test's item, saying the pattern is run-wide."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"), spool_event("test_enrol", "test_enrol", ai=None, status="passed"))

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool)

    # Assert
    assert process.returncode == 0
    assert (outputs["imported"], outputs["ai-logs-attached"]) == ("true", "1")
    [log] = ai_logs(stand_in.sent)
    assert log["itemUuid"] == item_named(stand_in.sent, "test_adopt::test_adopt")
    assert log["launchUuid"] == LAUNCH
    message = log["message"]
    assert message.startswith(rp.MARKDOWN_MODE + "**AI failure analysis (single_pattern: run-wide pattern, not matched to this test specifically)**")
    for label, value in [("Category", "infra/external"), ("Likely reason", "The node was still draining"), ("Next check", "Check the node's drain state.")]:
        assert f"- **{label}:** {value}" in message
    failure = next(s.body for s in stand_in.sent if s.body.get("level") == "ERROR" and s.body.get("itemUuid") == log["itemUuid"])
    assert log["time"] == failure["time"] + 1  # sorts after the failure it explains


@pytest.mark.parametrize(
    ("classname", "name"),
    [("Test_adopt", "test_adopt"), ("test_adopt", "test_adopt "), ("test_adopt", " test_adopt"), ("test_adopt", "test_adopt[1]"), ("", "test_adopt")],
)
def test_a_near_miss_key_attaches_nothing(tmp_path: Path, stand_in: StandIn, classname: str, name: str) -> None:
    """Given an annotation whose key differs from the failed test's by case, whitespace, a suffix or the classname, nothing is attached: there is no fuzzy matching."""
    # Arrange
    spool = write_spool(tmp_path, spool_event(classname, name))

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool)

    # Assert
    assert outputs["ai-logs-attached"] == "0"
    assert ai_logs(stand_in.sent) == []


def test_a_passed_or_skipped_test_never_gets_an_annotation(tmp_path: Path, stand_in: StandIn) -> None:
    """Given annotations keyed by a passed and a skipped test, nothing is attached, because only a failure is explained."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_enrol", "test_enrol"), spool_event("test_firmware", "test_firmware"))

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool)

    # Assert
    assert outputs["ai-logs-attached"] == "0"
    assert ai_logs(stand_in.sent) == []


def test_a_missing_spool_is_a_notice_and_the_tests_still_import(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a spool path that does not exist, the step notes it and imports the tests as usual."""
    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=str(tmp_path / "missing.ndjson"))

    # Assert
    assert process.returncode == 0
    assert (outputs["imported"], outputs["ai-logs-attached"]) == ("true", "0")
    assert "::notice title=ReportPortal AI annotations skipped::" in process.stdout


def test_lines_that_are_not_json_are_skipped_and_the_rest_are_read(tmp_path: Path) -> None:
    """Given a spool with a broken line among good ones, the good annotations are kept."""
    # Arrange
    spool = tmp_path / "events.ndjson"
    spool.write_text("{not json\n" + json.dumps(spool_event("test_adopt", "test_adopt")) + "\n" + json.dumps({"junit": {"classname": "a", "name": "b"}}) + "\n")

    # Act
    reading = rp.read_ai_annotations(str(spool))

    # Assert
    assert reading.annotations == {("test_adopt", "test_adopt"): [ADOPT_AI]}
    assert reading.failures == 1


def test_each_distinct_annotation_of_a_test_is_attached_once(tmp_path: Path, stand_in: StandIn) -> None:
    """Given one test key with two different annotations, such as a call failure and a teardown error that the JUnit file merges into one test, each is attached as its own log, labelled with its match strategy; a repeated annotation is attached once."""
    # Arrange
    teardown = {**ADOPT_AI, "likely_reason": "Teardown lost the node", "match_strategy": "text_match"}
    spool = write_spool(
        tmp_path,
        spool_event("test_adopt", "test_adopt"),
        spool_event("test_adopt", "test_adopt", ai=teardown),
        spool_event("test_adopt", "test_adopt"),
    )

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool)

    # Assert
    assert outputs["ai-logs-attached"] == "2"
    logs = ai_logs(stand_in.sent)
    assert {log["itemUuid"] for log in logs} == {item_named(stand_in.sent, "test_adopt::test_adopt")}
    assert [log["message"] for log in logs] == [rp.ai_log_message(ADOPT_AI), rp.ai_log_message(teardown)]
    assert "(text_match)" in logs[1]["message"]


def test_only_this_runs_spool_lines_are_used(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a spool that also holds the same test's lines from an earlier run and an earlier attempt, only this run's annotation is attached."""
    # Arrange
    stale = {**ADOPT_AI, "likely_reason": "An earlier run's reason"}
    spool = write_spool(
        tmp_path,
        spool_event("test_adopt", "test_adopt", ai=stale, run_id="999"),
        spool_event("test_adopt", "test_adopt", ai=stale, run_attempt=2),
        spool_event("test_adopt", "test_adopt"),
    )

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool, run={"GITHUB_RUN_ID": "1001", "GITHUB_RUN_ATTEMPT": "1"})

    # Assert
    assert outputs["ai-logs-attached"] == "1"
    [log] = ai_logs(stand_in.sent)
    assert log["message"] == rp.ai_log_message(ADOPT_AI)


def test_without_the_run_variables_every_line_is_used_with_a_notice(tmp_path: Path, stand_in: StandIn) -> None:
    """Given no GITHUB_RUN_ID or GITHUB_RUN_ATTEMPT, as when run locally, the spool is not filtered by run and the step says so."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt", run_id="999"))

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool, run={})

    # Assert
    assert outputs["ai-logs-attached"] == "1"
    assert "::notice title=ReportPortal AI annotations not filtered by run::" in process.stdout


def test_the_golden_spool_annotates_exactly_its_failed_tests(tmp_path: Path, stand_in: StandIn) -> None:
    """Given test-results-report's golden spool and the JUnit file it was built from, each annotated failure gets exactly its golden ai fields on its own item, and the passed test gets nothing."""
    # Arrange
    golden = [json.loads(line) for line in (GOLDEN / "spool-golden.ndjson").read_text().splitlines()]
    annotated = [event for event in golden if "ai" in event]
    assert len(annotated) == 2 and any(event["junit"]["classname"] == "" for event in annotated)

    # Act
    process, outputs = run_import(
        tmp_path, stand_in.url, (GOLDEN / "spool-golden-junit.xml").read_text(), test_history_path=str(GOLDEN / "spool-golden.ndjson")
    )

    # Assert
    assert process.returncode == 0
    assert outputs["ai-logs-attached"] == str(len(annotated))
    logs = ai_logs(stand_in.sent)
    expected = {item_named(stand_in.sent, f"{e['junit']['classname']}::{e['junit']['name']}"): rp.ai_log_message(e["ai"]) for e in annotated}
    assert {log["itemUuid"]: log["message"] for log in logs} == expected
    assert len(logs) == len(expected)
    for event in annotated:
        for field, _ in rp.AI_FIELDS:
            assert f"{event['ai'][field]}" in expected[item_named(stand_in.sent, f"{event['junit']['classname']}::{event['junit']['name']}")]


def test_a_refused_annotation_log_still_finishes_the_launch(tmp_path: Path, stand_in: StandIn) -> None:
    """Given ReportPortal refusing the annotation log, the step warns, finishes the launch with its status, and imported stays true."""
    # Arrange
    stand_in.reject_ai_logs["on"] = True
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"))

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool)

    # Assert
    assert process.returncode == 0
    assert (outputs["imported"], outputs["ai-logs-attached"]) == ("true", "0")
    assert "::warning title=ReportPortal AI annotation not attached::" in process.stdout
    assert next(s for s in stand_in.sent if s.path.endswith(f"/{LAUNCH}/finish")).body["status"] == "FAILED"


def finish_of(sent: list[Sent], step_name: str) -> dict[str, Any]:
    """The finish request body of the test item with this name."""
    item = item_named(sent, step_name)
    return next(s.body for s in sent if s.method == "PUT" and s.path.endswith(f"/item/{item}") and "status" in s.body)


@pytest.mark.parametrize(
    ("category", "locator"),
    [("code/core logic", "pb001"), ("test/false failure", "ab001"), ("infra/external", "si001"), ("configuration", "si001"), (" Infra/External ", "si001")],
)
def test_a_failed_test_is_filed_under_the_defect_type_its_ai_category_names(tmp_path: Path, stand_in: StandIn, category: str, locator: str) -> None:
    """Given a failed test whose annotation category names an owner, it is finished with that defect type, marked auto-analysed."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt", ai={**ADOPT_AI, "category": category, "match_strategy": "text_match"}))

    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool, ai_defect_types="true")

    # Assert
    issue = finish_of(stand_in.sent, "test_adopt::test_adopt")["issue"]
    assert (issue["issueType"], issue["autoAnalyzed"]) == (locator, True)
    assert category.strip().lower() in issue["comment"]
    assert outputs["ai-defects-set"] == "1"
    assert "Defect types requested from the AI analysis: 1." in process.stdout


@pytest.mark.parametrize("categories", [["unknown/mixed"], ["skipped"], [""], ["infra/external", "code/core logic"], ["infra/external", "configuration"]])
def test_an_unowned_or_disputed_category_leaves_the_test_to_investigate(tmp_path: Path, stand_in: StandIn, categories: list[str]) -> None:
    """Given annotations whose category names no owner, or that disagree, the test keeps no issue so ReportPortal files it To Investigate; the logs still attach."""
    # Arrange
    events = [
        spool_event("test_adopt", "test_adopt", ai={**ADOPT_AI, "category": category, "why_failed": f"reason {index}", "match_strategy": "text_match"})
        for index, category in enumerate(categories)
    ]
    spool = write_spool(tmp_path, *events)

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool, ai_defect_types="true")

    # Assert
    assert "issue" not in finish_of(stand_in.sent, "test_adopt::test_adopt")
    assert (outputs["ai-logs-attached"], outputs["ai-defects-set"]) == (str(len(categories)), "0")


def test_paths_shared_by_test_results_report_are_used_when_the_inputs_are_empty(tmp_path: Path, stand_in: StandIn) -> None:
    """Given no path inputs but the analysis and spool test-results-report shared in the job, both are attached."""
    # Arrange
    analysis = tmp_path / "analysis.md"
    analysis.write_text("## Failure analysis")
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"))
    shared = {"TEST_RESULTS_REPORT_AI_ANALYSIS_PATH": str(analysis), "TEST_RESULTS_REPORT_SPOOL_PATH": spool}

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, shared=shared)

    # Assert
    assert (outputs["launch-log-attached"], outputs["ai-logs-attached"]) == ("true", "1")


def test_explicit_path_inputs_win_over_the_shared_ones(tmp_path: Path, stand_in: StandIn) -> None:
    """Given both a path input and a shared path, the input is used."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"))
    shared = {"TEST_RESULTS_REPORT_SPOOL_PATH": str(tmp_path / "missing.ndjson")}

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool, shared=shared)

    # Assert
    assert outputs["ai-logs-attached"] == "1"


def test_an_empty_shared_path_means_none_even_after_an_earlier_report(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a later report in the job that shared empty paths, nothing from an earlier report is attached."""
    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, shared={"TEST_RESULTS_REPORT_AI_ANALYSIS_PATH": "", "TEST_RESULTS_REPORT_SPOOL_PATH": ""})

    # Assert
    assert (outputs["launch-log-attached"], outputs["ai-logs-attached"]) == ("false", "0")


def test_a_run_without_any_ai_files_imports_exactly_as_before(tmp_path: Path, stand_in: StandIn) -> None:
    """Given no path inputs and nothing shared by test-results-report, as for a job that never ran it or a passing run, the import sends no AI logs, no launch log and no AI defect type, and prints no AI notices."""
    # Act
    process, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN)

    # Assert
    assert process.returncode == 0
    assert (outputs["imported"], outputs["launch-log-attached"], outputs["ai-logs-attached"], outputs["ai-defects-set"]) == ("true", "false", "0", "0")
    assert [s for s in stand_in.sent if s.path.endswith("/log/entry") and s.body.get("level") == "INFO"] == []
    assert "issue" not in finish_of(stand_in.sent, "test_adopt::test_adopt")
    assert finish_of(stand_in.sent, "test_firmware::test_firmware")["issue"] == {"issueType": "NOT_ISSUE"}
    assert "::notice" not in process.stdout and "::warning" not in process.stdout


ONE_FAILURE = """<testsuites><testsuite>
<testcase classname="test_enrol" name="test_enrol" time="1"/>
<testcase classname="test_adopt" name="test_adopt" time="2"><failure message="SLURM_ADOPT_FAILED">trace</failure></testcase>
</testsuite></testsuites>"""


def test_a_run_wide_pattern_over_several_failures_attaches_its_log_but_no_defect_type(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a single_pattern annotation in a run with several failures, the log is attached and the test stays To Investigate, since the pattern may not be about it."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"))

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool, ai_defect_types="true")

    # Assert
    assert (outputs["ai-logs-attached"], outputs["ai-defects-set"]) == ("1", "0")
    assert "issue" not in finish_of(stand_in.sent, "test_adopt::test_adopt")


def test_a_run_wide_pattern_sets_the_defect_type_of_the_only_failure(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a single_pattern annotation in a run with one failure, the pattern can only be about that test, so its defect type is set."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"))

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, ONE_FAILURE, test_history_path=spool, ai_defect_types="true")

    # Assert
    assert outputs["ai-defects-set"] == "1"
    assert finish_of(stand_in.sent, "test_adopt::test_adopt")["issue"]["issueType"] == "si001"


def test_defect_types_are_off_unless_the_project_turns_them_on(tmp_path: Path, stand_in: StandIn) -> None:
    """Given a confident annotation and no ai-defect-types, the log is attached and the test stays To Investigate."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt", ai={**ADOPT_AI, "category": "infra/external", "match_strategy": "text_match"}))

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, HARDWARE_RUN, test_history_path=spool)

    # Assert
    assert (outputs["ai-logs-attached"], outputs["ai-defects-set"]) == ("1", "0")
    assert "issue" not in finish_of(stand_in.sent, "test_adopt::test_adopt")


def test_a_partial_import_of_a_run_with_several_failures_keeps_the_run_wide_pattern_to_investigate(tmp_path: Path, stand_in: StandIn) -> None:
    """Given an analysis that saw two failures and a JUnit import holding only one of them, the run-wide pattern sets no defect type."""
    # Arrange
    spool = write_spool(tmp_path, spool_event("test_adopt", "test_adopt"), spool_event("test_network", "test_network"))

    # Act
    _, outputs = run_import(tmp_path, stand_in.url, ONE_FAILURE, test_history_path=spool, ai_defect_types="true")

    # Assert
    assert (outputs["ai-logs-attached"], outputs["ai-defects-set"]) == ("1", "0")
    assert "issue" not in finish_of(stand_in.sent, "test_adopt::test_adopt")
