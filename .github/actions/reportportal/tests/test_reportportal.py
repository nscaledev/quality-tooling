"""Unit tests for the pure logic of the ReportPortal action script."""

from __future__ import annotations

import email.message
import io
import urllib.error
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import reportportal as rp
from github_outputs import read_outputs


def junit(*cases: str) -> str:
    """Build a JUnit file with one nested suite holding a test case for each given body."""
    body = "".join(f'<testcase name="t{i}">{case}</testcase>' for i, case in enumerate(cases))
    return f"<testsuites><testsuite><testsuite>{body}</testsuite></testsuite></testsuites>"


def script_the_polling(monkeypatch: pytest.MonkeyPatch, readings: list[rp.LaunchReading], clock: list[float]) -> list[float]:
    """Replace the launch read and the clock the poll uses, and return the sleeps it makes."""
    answers, ticks = iter(readings), iter(clock)
    sleeps: list[float] = []
    monkeypatch.setattr(rp, "read_launch_total", lambda url, api_key: next(answers))
    # Only the script's own view of time is replaced, so pytest's timers are untouched.
    monkeypatch.setattr(rp, "time", SimpleNamespace(monotonic=lambda: next(ticks), sleep=sleeps.append))
    return sleeps


# What pytest writes for one test whose assertion and fixture teardown both fail: two test cases, one name.
SPLIT_FAILURE = (
    '<testsuites><testsuite><testcase classname="test_split" name="test_both"><failure message="assert False"/></testcase>'
    '<testcase classname="test_split" name="test_both"><error message="teardown failed"/></testcase></testsuite></testsuites>'
)


class TestExpectedItems:
    def test_counts_every_test_case_including_skipped_in_nested_suites(self, tmp_path: Path) -> None:
        """Given two JUnit files with nested suites and a skipped case, the count covers every case."""
        # Arrange
        (tmp_path / "a.xml").write_text(junit("", "<skipped/>"))
        (tmp_path / "b.xml").write_text(junit("", "", "<failure/>"))

        # Act
        count = rp.expected_items(f"{tmp_path}/*.xml")

        # Assert
        assert count == 5

    def test_counts_a_file_once_when_several_patterns_match_it(self, tmp_path: Path) -> None:
        """Given overlapping patterns, a file matched by both is not counted twice."""
        # Arrange
        (tmp_path / "a.xml").write_text(junit("", ""))

        # Act
        count = rp.expected_items(f"{tmp_path}/*.xml {tmp_path}/a.xml")

        # Assert
        assert count == 2

    def test_counts_a_file_once_whatever_the_spelling_of_its_path(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given one file reached by differently spelled paths, it is counted once."""
        # Arrange
        (tmp_path / "results.xml").write_text(junit("", "", ""))
        monkeypatch.chdir(tmp_path)

        # Act
        counts = [
            rp.expected_items(patterns)
            for patterns in ("results.xml", "results.xml ./results.xml", f"./results.xml {tmp_path}/results.xml")
        ]

        # Assert
        assert counts == [3, 3, 3]

    def test_counts_a_failing_test_and_its_failing_teardown_as_one_execution(self, tmp_path: Path) -> None:
        """Given the two test cases pytest writes for one execution, they count once."""
        # Arrange
        (tmp_path / "results.xml").write_text(SPLIT_FAILURE)

        # Act
        count = rp.expected_items(f"{tmp_path}/results.xml")

        # Assert
        assert count == 1

    def test_counts_the_same_test_in_two_files_as_two_executions(self, tmp_path: Path) -> None:
        """Given the same test run by two pytest steps, each run counts, because ReportPortal receives both."""
        # Arrange
        (tmp_path / "first.xml").write_text(SPLIT_FAILURE)
        (tmp_path / "second.xml").write_text(SPLIT_FAILURE)

        # Act
        count = rp.expected_items(f"{tmp_path}/*.xml")

        # Assert
        assert count == 2

    def test_is_zero_when_no_file_matches(self, tmp_path: Path) -> None:
        """Given a pattern that matches nothing, there is nothing to compare."""
        # Act
        count = rp.expected_items(f"{tmp_path}/*.xml")

        # Assert
        assert count == 0


class TestReadLaunchTotal:
    @pytest.mark.parametrize(
        "response",
        [{}, {"statistics": None}, {"statistics": {"executions": {}}}, {"statistics": {"executions": {"total": None}}}],
        ids=["none", "null", "empty", "null-total"],
    )
    def test_a_launch_without_items_counts_as_zero_tests(self, monkeypatch: pytest.MonkeyPatch, response: dict[str, Any]) -> None:
        """Given a launch that has not reported a total yet, it reads as zero tests, not as an error."""
        # Arrange
        monkeypatch.setattr(rp, "request_json", lambda *args: response)

        # Act
        reading = rp.read_launch_total("http://x", "key")

        # Assert
        assert reading == rp.LaunchReading(0, "")

    def test_reads_the_total_from_the_execution_statistics(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given execution statistics, the total is the launch's test count."""
        # Arrange
        monkeypatch.setattr(rp, "request_json", lambda *args: {"statistics": {"executions": {"total": 7, "passed": 7}}})

        # Act
        reading = rp.read_launch_total("http://x", "key")

        # Assert
        assert reading == rp.LaunchReading(7, "")

    def test_a_failed_read_gives_the_http_status_and_no_total(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given ReportPortal refusing the request, the reading names the status and has no total."""

        # Arrange
        def refuse(*args: object) -> dict[str, Any]:
            raise urllib.error.HTTPError("http://x", 403, "Forbidden", email.message.Message(), None)

        monkeypatch.setattr(rp, "request_json", refuse)

        # Act
        reading = rp.read_launch_total("http://x", "key")

        # Assert
        assert reading == rp.LaunchReading(None, "HTTP 403")


class TestWaitForItems:
    def test_stops_polling_as_soon_as_the_launch_holds_the_expected_tests(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given a launch that fills up, polling ends at the first reading that reaches the expected count."""
        # Arrange
        readings = [rp.LaunchReading(None, "HTTP 404"), rp.LaunchReading(1, ""), rp.LaunchReading(3, ""), rp.LaunchReading(9, "")]
        sleeps = script_the_polling(monkeypatch, readings, clock=[0, 1, 2, 3])

        # Act
        reading = rp.wait_for_items("http://x", "key", expected=3, timeout=10)

        # Assert
        assert reading == rp.LaunchReading(3, "")
        assert len(sleeps) == 2

    def test_gives_up_at_the_deadline_with_the_last_reading(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given a launch that stays short, polling stops at the deadline and returns what it last saw."""
        # Arrange
        readings = [rp.LaunchReading(1, ""), rp.LaunchReading(2, ""), rp.LaunchReading(2, "")]
        sleeps = script_the_polling(monkeypatch, readings, clock=[0, 4, 8, 11])

        # Act
        reading = rp.wait_for_items("http://x", "key", expected=5, timeout=10)

        # Assert
        assert reading == rp.LaunchReading(2, "")
        assert len(sleeps) == 2


class TestRequestJson:
    def test_a_response_that_is_not_a_json_object_is_a_failed_request(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given ReportPortal answering with a JSON list, the request fails with an error callers already handle."""
        # Arrange
        monkeypatch.setattr(urllib.request, "urlopen", lambda *args, **kwargs: io.BytesIO(b"[1, 2]"))

        # Act
        with pytest.raises(ValueError, match="not a JSON object"):
            rp.request_json("GET", "http://x", "key", None)

        # Assert
        reading = rp.read_launch_total("http://x", "key")
        assert reading.total is None
        assert "not a JSON object" in reading.problem


class TestCheckCompleteness:
    @pytest.fixture
    def outputs_file(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
        """Point the step's outputs and launch coordinates at a scratch file and a fake launch."""
        path = tmp_path / "output"
        path.touch()
        for name, value in {
            "GITHUB_OUTPUT": str(path),
            "RP_ENDPOINT": "http://x",
            "RP_PROJECT_NAME": "p",
            "RP_LAUNCH_UUID": "u",
            "RP_API_KEY": "k",
        }.items():
            monkeypatch.setenv(name, value)
        monkeypatch.delenv("INPUT_COMPLETENESS_TIMEOUT", raising=False)
        return path

    @pytest.fixture
    def three_tests(self, tmp_path: Path) -> str:
        """A JUnit file with three test cases, returned as the pattern that matches it."""
        (tmp_path / "results.xml").write_text(junit("", "", ""))
        return f"{tmp_path}/results.xml"

    def test_all_tests_reached_the_launch(
        self, outputs_file: Path, three_tests: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Given a launch holding every test, the check is complete and says nothing."""
        # Arrange
        monkeypatch.setattr(rp, "wait_for_items", lambda *args: rp.LaunchReading(3, ""))

        # Act
        rp.check_completeness(three_tests)

        # Assert
        assert read_outputs(outputs_file) == {"complete": "true", "reported-items": "3", "expected-items": "3"}
        assert "::warning" not in capsys.readouterr().out

    def test_fewer_tests_reached_the_launch(
        self, outputs_file: Path, three_tests: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Given a launch holding two of three tests, the check is incomplete and the warning gives both counts."""
        # Arrange
        monkeypatch.setattr(rp, "wait_for_items", lambda *args: rp.LaunchReading(2, ""))

        # Act
        rp.check_completeness(three_tests)

        # Assert
        assert read_outputs(outputs_file) == {"complete": "false", "reported-items": "2", "expected-items": "3"}
        assert "The job ran 3 tests and the launch holds 2" in capsys.readouterr().out

    def test_an_unreadable_launch_is_incomplete_and_names_the_cause(
        self, outputs_file: Path, three_tests: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Given a launch that cannot be read, the check is incomplete and the warning carries the HTTP status."""
        # Arrange
        monkeypatch.setattr(rp, "wait_for_items", lambda *args: rp.LaunchReading(None, "HTTP 403"))

        # Act
        rp.check_completeness(three_tests)

        # Assert
        assert read_outputs(outputs_file) == {"complete": "false", "reported-items": "", "expected-items": "3"}
        assert "could not be read (HTTP 403)" in capsys.readouterr().out

    def test_no_test_cases_found_is_incomplete(self, outputs_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """Given JUnit patterns that match nothing, the check is incomplete, because a job with no JUnit output is a lost run."""
        # Act
        rp.check_completeness(f"{tmp_path}/none-*.xml")

        # Assert
        assert read_outputs(outputs_file) == {"complete": "false", "expected-items": "0"}
        assert "No test cases found" in capsys.readouterr().out

    @pytest.mark.parametrize("timeout", ["abc", "-5", "inf", "1e309", "nan"])
    def test_an_invalid_timeout_is_incomplete_and_names_the_input(
        self, outputs_file: Path, three_tests: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], timeout: str
    ) -> None:
        """Given a timeout that is not a finite, non-negative number, the check is incomplete and names the input."""
        # Arrange
        monkeypatch.setenv("INPUT_COMPLETENESS_TIMEOUT", timeout)
        monkeypatch.setattr(rp, "wait_for_items", lambda *args: pytest.fail("polled with an invalid timeout"))

        # Act
        rp.check_completeness(three_tests)

        # Assert
        assert read_outputs(outputs_file) == {"complete": "false"}
        assert f"completeness-timeout must be a finite number of seconds, not '{timeout}'" in capsys.readouterr().out

    def test_a_directory_matching_the_pattern_is_incomplete_and_does_not_blame_the_launch(
        self, outputs_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Given a pattern that matches a directory, the check is incomplete and says a file could not be read."""
        # Arrange
        (tmp_path / "reports.xml").mkdir()

        # Act
        rp.check_completeness(f"{tmp_path}/*.xml")

        # Assert
        out = capsys.readouterr().out
        assert read_outputs(outputs_file) == {"complete": "false"}
        assert "could not be read or parsed" in out
        assert "stay in progress" not in out

    def test_a_malformed_junit_file_is_incomplete_and_says_so(
        self, outputs_file: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Given a JUnit file that is not valid XML, the check is incomplete and does not blame the launch."""
        # Arrange
        (tmp_path / "broken.xml").write_text("<testsuites><testcase")

        # Act
        rp.check_completeness(f"{tmp_path}/broken.xml")

        # Assert
        out = capsys.readouterr().out
        assert read_outputs(outputs_file) == {"complete": "false"}
        assert "could not be read or parsed" in out
        assert "stay in progress" not in out


class TestPassingStatus:
    @pytest.mark.parametrize(
        ("executions", "status"),
        [
            pytest.param({"total": 3, "passed": 3}, "PASSED", id="all-passed"),
            pytest.param({"total": 4, "passed": 3, "skipped": 1}, "PASSED", id="passes-and-skips"),
            pytest.param({"total": 4, "passed": 3, "failed": 1}, None, id="a-failure"),
            pytest.param({"total": 4, "passed": 3, "interrupted": 1}, None, id="an-interruption"),
            pytest.param({"total": 2, "skipped": 2}, None, id="all-skipped"),
            pytest.param({}, None, id="no-tests"),
        ],
    )
    def test_passed_only_when_something_passed_and_nothing_failed(self, executions: dict[str, int], status: str | None) -> None:
        """Given a launch's counts, PASSED needs at least one pass and no failed or interrupted test."""
        # Act
        chosen = rp.passing_status(executions)

        # Assert
        assert chosen == status


class TestChooseStatus:
    @staticmethod
    def script_the_reads(monkeypatch: pytest.MonkeyPatch, answers: list[dict[str, Any] | Exception]) -> list[float]:
        """Replace the launch read and the sleep, and return the sleeps made."""
        remaining = iter(answers)
        sleeps: list[float] = []

        def read(*args: object) -> dict[str, Any]:
            answer = next(remaining)
            if isinstance(answer, Exception):
                raise answer
            return answer

        monkeypatch.setattr(rp, "request_json", read)
        monkeypatch.setattr(rp, "time", SimpleNamespace(sleep=sleeps.append))
        return sleeps

    @staticmethod
    def launch(**executions: int) -> dict[str, Any]:
        return {"statistics": {"executions": executions}}

    def test_waits_for_two_identical_reads(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given counts that change once, then hold, the status comes from the settled counts, pausing after each read until they do."""
        # Arrange
        sleeps = self.script_the_reads(
            monkeypatch, [self.launch(passed=3), self.launch(passed=3, skipped=1), self.launch(passed=3, skipped=1)]
        )

        # Act
        choice = rp.choose_status("http://x", "key")

        # Assert
        assert choice == rp.StatusChoice("PASSED", "")
        assert sleeps == [rp.SETTLE_SECONDS, rp.SETTLE_SECONDS]

    def test_a_failure_that_arrives_late_prevents_passed(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given a failure counted only on the second read, the settled counts hold it and no status is forced."""
        # Arrange
        self.script_the_reads(monkeypatch, [self.launch(passed=3), self.launch(passed=3, failed=1), self.launch(passed=3, failed=1)])

        # Act
        choice = rp.choose_status("http://x", "key")

        # Assert
        assert choice == rp.StatusChoice(None, "")

    def test_counts_that_never_settle_give_no_status(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given counts that change on every read, it gives up after the allowed reads and says why."""
        # Arrange
        sleeps = self.script_the_reads(monkeypatch, [self.launch(passed=n) for n in range(1, rp.SETTLE_READS + 1)])

        # Act
        choice = rp.choose_status("http://x", "key")

        # Assert
        assert choice.status is None
        assert "still changing" in choice.problem
        assert len(sleeps) == rp.SETTLE_READS - 1

    def test_a_failed_read_gives_no_status_and_names_the_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Given ReportPortal refusing the read, no status is chosen and the problem carries the HTTP status."""
        # Arrange
        error = urllib.error.HTTPError("http://x", 503, "Unavailable", email.message.Message(), None)
        self.script_the_reads(monkeypatch, [error])

        # Act
        choice = rp.choose_status("http://x", "key")

        # Assert
        assert choice.status is None
        assert "HTTP 503" in choice.problem
