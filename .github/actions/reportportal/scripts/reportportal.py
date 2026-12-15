#!/usr/bin/env python3
"""Run one step of the ReportPortal action.

The action calls this script once per step: prepare, wait, start, finish or import. Every step exits
zero. When something goes wrong it prints a workflow warning and leaves its outputs unset, which
the action treats as reporting being off, so a ReportPortal problem never fails the job.
"""

from __future__ import annotations

import argparse
import contextlib
import glob
import json
import math
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, NamedTuple

HEALTH_ATTEMPTS = 15
HEALTH_INTERVAL_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 30
COMPLETENESS_POLL_SECONDS = 2
DEFAULT_COMPLETENESS_TIMEOUT_SECONDS = 180

# URLError and HTTPError are OSErrors; ValueError covers a response body that is not JSON.
REQUEST_ERRORS = (OSError, ValueError)


# Workflow commands and file commands


def _escape(text: str) -> str:
    """Escape text for use in a workflow command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


def warn(title: str, message: str) -> None:
    """Print a workflow warning annotation."""
    print(f"::warning title={title}::{_escape(message)}")


def notice(title: str, message: str) -> None:
    """Print a workflow notice annotation."""
    print(f"::notice title={title}::{_escape(message)}")


def _write_file_command(variable: str, values: Mapping[str, str]) -> None:
    """Append name/value pairs to a GitHub file command.

    Each value is wrapped in a random delimiter, so a value containing newlines cannot inject
    further entries.

    Args:
        variable: Name of the environment variable holding the file path, GITHUB_OUTPUT or GITHUB_ENV.
        values: The names and values to write.
    """
    with Path(os.environ[variable]).open("a") as target:
        for name, value in values.items():
            delimiter = f"ghadelimiter_{secrets.token_hex(8)}"
            target.write(f"{name}<<{delimiter}\n{value}\n{delimiter}\n")


def set_outputs(outputs: Mapping[str, str]) -> None:
    """Set outputs of the current step."""
    _write_file_command("GITHUB_OUTPUT", outputs)


def export_env(variables: Mapping[str, str]) -> None:
    """Export environment variables to the later steps of the job."""
    _write_file_command("GITHUB_ENV", variables)


# ReportPortal and the tunnel


def to_iso(moment: datetime) -> str:
    """Return the moment as an ISO 8601 UTC string with milliseconds."""
    return moment.astimezone(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string with milliseconds."""
    return to_iso(datetime.now(timezone.utc))


def tunnel_answers(port: str, health_path: str, timeout: float) -> bool:
    """Return whether the tunnel on the given local port answers its health path."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{health_path}", timeout=timeout):
            return True
    except OSError:
        return False


def request_json(method: str, url: str, api_key: str, body: Mapping[str, Any] | None) -> dict[str, Any]:
    """Send a JSON request to ReportPortal and return the decoded response.

    Raises:
        OSError: The request failed or ReportPortal answered with an error status.
        ValueError: The response body was not a JSON object.
    """
    # Every URL is built from the fixed local tunnel endpoint, so the scheme is always http.
    request = urllib.request.Request(  # noqa: S310
        url,
        data=None if body is None else json.dumps(body).encode(),
        method=method,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310
        result = json.load(response)
    if not isinstance(result, dict):
        raise ValueError("The response was not a JSON object")  # noqa: TRY004 - ValueError is what REQUEST_ERRORS treats as a bad body
    return result


def describe(error: Exception) -> str:
    """Summarise a failed request in one line, without the response body.

    A response body can carry internal diagnostics, and workflow warnings are visible to anyone who
    can read the log.

    Args:
        error: The exception raised by the request.

    Returns:
        The HTTP status for an HTTP error, otherwise the error text.
    """
    if isinstance(error, urllib.error.HTTPError):
        return f"HTTP {error.code}"
    return str(error)


def launch_attributes(repo: str, branch: str, sha: str, extra: str) -> list[dict[str, str]]:
    """Build the launch attributes.

    Args:
        repo: Repository name.
        branch: Branch name.
        sha: Commit sha, shortened to seven characters.
        extra: The caller's attributes as space-separated key:value pairs. A value may contain
            colons; only the first one separates key from value.

    Returns:
        The standard attributes first, then the caller's, as key and value dictionaries.
    """
    pairs = [f"repo:{repo}", f"branch:{branch}", f"sha:{sha[:7]}", *extra.split()]
    return [{"key": key, "value": value} for key, _, value in (pair.partition(":") for pair in pairs)]


def pytest_args(endpoint: str, project: str, launch: str, launch_uuid: str) -> str:
    """Build the pytest options that attach a run to the launch this action started.

    Returns:
        The options joined into one string, because pytest splits PYTEST_ADDOPTS like a shell.
    """
    return shlex.join(
        [
            "--reportportal",
            f"--rp-endpoint={endpoint}",
            f"--rp-project={project}",
            f"--rp-launch={launch}",
            "-o",
            f"rp_launch_uuid={launch_uuid}",
        ]
    )


# Steps


def reporting_wanted() -> bool:
    """Return whether the action should report.

    A disabled action stays silent. A missing API key prints a notice, since forks and Dependabot
    runs cannot see secrets, and any other misconfiguration prints a warning.
    """
    env = os.environ
    if env.get("INPUT_ENABLED") != "true":
        return False
    # No key means reporting is not set up here, or the run cannot see secrets (forks, Dependabot),
    # so say so quietly instead of warning on every run.
    if not env.get("INPUT_API_KEY"):
        notice("ReportPortal reporting off", "No API key, so tests run without reporting.")
        return False
    for name in ("INPUT_PROJECT", "INPUT_TELEPORT_TOKEN"):
        if not env.get(name):
            warn("ReportPortal reporting off", f"Required input is empty: {name.removeprefix('INPUT_')}. Tests run without reporting.")
            return False
    port = env.get("INPUT_TUNNEL_PORT", "")
    if not (port.isdigit() and 1024 <= int(port) <= 65535):
        warn("ReportPortal reporting off", "tunnel-port must be a number between 1024 and 65535. Tests run without reporting.")
        return False
    return True


def prepare() -> None:
    """Record whether the action should do anything."""
    set_outputs({"active": str(reporting_wanted()).lower()})


def wait() -> None:
    """Wait for ReportPortal to answer through the tunnel and record whether it did.

    The action only runs this after its own tunnel step succeeded.
    """
    port, health_path = os.environ["INPUT_TUNNEL_PORT"], os.environ.get("INPUT_HEALTH_PATH", "/health")
    endpoint = f"http://127.0.0.1:{port}"
    for attempt in range(HEALTH_ATTEMPTS):
        if tunnel_answers(port, health_path, timeout=3):
            set_outputs({"ready": "true", "endpoint": endpoint})
            return
        if attempt < HEALTH_ATTEMPTS - 1:
            time.sleep(HEALTH_INTERVAL_SECONDS)
    warn("ReportPortal unreachable", f"No answer from {endpoint} through the Teleport tunnel. Tests run without reporting.")
    set_outputs({"ready": "false", "endpoint": ""})


def find_venv_python(directory: Path) -> Path | None:
    """Find the .venv interpreter that pytest run from the directory will use.

    Looks in the directory and then each parent, the way uv does, so a project whose tests live in
    a subdirectory finds the .venv at its root.

    Args:
        directory: The absolute working directory.

    Returns:
        The interpreter of the nearest .venv, or None when there is none.
    """
    for candidate in (directory, *directory.parents):
        venv_python = candidate / ".venv" / "bin" / "python"
        if venv_python.exists():
            return venv_python
    return None


def install_plugin() -> str:
    """Install pytest-reportportal into the test environment.

    The repository does not have to depend on the plugin. The target is the interpreter of the
    nearest .venv at or above the working directory when there is one, otherwise the interpreter
    running this script, so the plugin lands in the environment pytest will use. Installs with uv
    when it is available, otherwise with pip, which a venv created by uv does not include.

    Returns:
        The pip requirement that was installed, for example pytest-reportportal==5.6.13.

    Raises:
        subprocess.CalledProcessError: The installer failed.
    """
    spec = f"pytest-reportportal=={os.environ['INPUT_PLUGIN_VERSION']}"
    # Absolute, because the installer runs inside this directory and a relative interpreter path would not resolve there.
    directory = Path(os.environ.get("INPUT_WORKING_DIRECTORY") or ".").resolve()
    venv_python = find_venv_python(directory)
    python = str(venv_python) if venv_python else sys.executable
    if shutil.which("uv") and (venv_python or os.environ.get("VIRTUAL_ENV")):
        command = ["uv", "pip", "install", "--quiet", "--python", python, spec]
    else:
        command = [python, "-m", "pip", "install", "--quiet", spec]
    subprocess.run(command, cwd=directory, check=True)
    return spec


def start() -> None:
    """Install the plugin, start the launch and export the options that attach pytest to it.

    On any failure it prints a warning and exports nothing, so pytest runs as it would without reporting.
    """
    env = os.environ
    plugin_spec = ""
    if env.get("INPUT_INSTALL_PLUGIN") == "true":
        try:
            plugin_spec = install_plugin()
        except (subprocess.CalledProcessError, OSError) as error:
            warn("ReportPortal plugin not installed", f"{error}. Tests run without reporting.")
            return
    endpoint, project, launch, api_key = env["ENDPOINT"], env["INPUT_PROJECT"], env["INPUT_LAUNCH"], env["INPUT_API_KEY"]
    body = {
        "name": launch,
        "description": env.get("INPUT_DESCRIPTION", ""),
        "startTime": now_iso(),
        "mode": "DEFAULT",
        "attributes": launch_attributes(
            env.get("REPOSITORY_NAME", ""), env.get("BRANCH_NAME", ""), env.get("COMMIT_SHA", ""), env.get("INPUT_ATTRIBUTES", "")
        ),
    }
    try:
        launch_uuid = request_json("POST", f"{endpoint}/api/v2/{project}/launch", api_key, body).get("id") or ""
        problem = "" if launch_uuid else "No launch id in the response"
    except REQUEST_ERRORS as error:
        launch_uuid, problem = "", describe(error)
    if not launch_uuid:
        warn("ReportPortal launch not started", f"{problem}. Tests run without reporting.")
        return

    args = pytest_args(endpoint, project, launch, launch_uuid)
    print(f"::add-mask::{api_key}")
    existing = env.get("PYTEST_ADDOPTS", "")
    export_env(
        {
            "PYTEST_ADDOPTS": f"{existing} {args}" if existing else args,
            "RP_API_KEY": api_key,
            "RP_ENDPOINT": endpoint,
            "RP_PROJECT_NAME": project,
            "RP_LAUNCH_UUID": launch_uuid,
            "RP_PLUGIN_SPEC": plugin_spec,
        }
    )
    set_outputs({"ready": "true", "launch-uuid": launch_uuid, "pytest-args": args})


class LaunchReading(NamedTuple):
    """What ReportPortal said about the number of tests in a launch."""

    total: int | None  # None when the launch could not be read
    problem: str  # why it could not be read, empty when it was


def expected_items(patterns: str) -> int:
    """Count the test executions in the JUnit files matching the space-separated glob patterns.

    A file matched by several patterns, or by differently spelled paths to it, is counted once. Within a
    file, test cases with the same class and name are one execution: pytest writes a separate test case for
    a failing setup or teardown, next to the one for the test itself, and ReportPortal receives one item.
    The same name in two files is two executions.

    Args:
        patterns: Space-separated glob patterns, relative to the working directory or absolute.

    Returns:
        The number of executions, skipped ones included.

    Raises:
        xml.etree.ElementTree.ParseError: A matched file is not valid XML.
        OSError: A matched path cannot be read, for example a directory.
    """
    paths = {os.path.realpath(path) for pattern in shlex.split(patterns) for path in glob.glob(pattern, recursive=True)}
    total = 0
    for path in paths:
        cases = ET.parse(path).getroot().iter("testcase")  # noqa: S314 - the job's own test results
        total += len({(case.get("classname"), case.get("name")) for case in cases})
    return total


def read_launch_total(url: str, api_key: str) -> LaunchReading:
    """Read how many tests ReportPortal holds for a launch.

    A launch answers 404 for a moment after it starts and reports no total until it has items. The
    first is a failed read, the second counts as zero tests.

    Args:
        url: The launch-by-uuid endpoint.
        api_key: The API key to authenticate with.

    Returns:
        The total, or the reason it could not be read.
    """
    try:
        executions = (request_json("GET", url, api_key, None).get("statistics") or {}).get("executions") or {}
        return LaunchReading(int(executions.get("total") or 0), "")
    except REQUEST_ERRORS as error:
        return LaunchReading(None, describe(error))


def wait_for_items(url: str, api_key: str, expected: int, timeout: float) -> LaunchReading:
    """Poll a launch until it holds the expected number of tests or the timeout passes.

    ReportPortal processes results asynchronously, so the total can trail the end of the run.

    Args:
        url: The launch-by-uuid endpoint.
        api_key: The API key to authenticate with.
        expected: The number of tests the launch should hold.
        timeout: Seconds to keep polling.

    Returns:
        The last reading, which is short of the expected count if the timeout passed first.
    """
    deadline = time.monotonic() + timeout
    reading = read_launch_total(url, api_key)
    while (reading.total is None or reading.total < expected) and time.monotonic() < deadline:
        time.sleep(COMPLETENESS_POLL_SECONDS)
        reading = read_launch_total(url, api_key)
    return reading


def completeness_timeout(value: str) -> float:
    """Parse the completeness-timeout input.

    Args:
        value: The input as given, empty for the default.

    Returns:
        The timeout in seconds.

    Raises:
        ValueError: The value is not a finite, non-negative number of seconds.
    """
    if not value:
        return float(DEFAULT_COMPLETENESS_TIMEOUT_SECONDS)
    try:
        seconds = float(value)
    except ValueError:
        seconds = -1.0
    if not math.isfinite(seconds) or seconds < 0:
        raise ValueError(f"completeness-timeout must be a finite number of seconds, not '{value}'")
    return seconds


def check_completeness(patterns: str) -> None:
    """Compare the tests the job ran with the tests that reached the launch and record the result.

    Reports the launch as incomplete when the comparison cannot be made: no JUnit test cases were found,
    a JUnit file cannot be read or parsed, or the timeout input is invalid.

    Args:
        patterns: Space-separated glob patterns of the job's JUnit files.
    """
    env = os.environ
    try:
        timeout = completeness_timeout(env.get("INPUT_COMPLETENESS_TIMEOUT", ""))
        expected = expected_items(patterns)
    except ValueError as error:
        warn("ReportPortal completeness not checked", str(error))
        set_outputs({"complete": "false"})
        return
    except (ET.ParseError, OSError) as error:
        warn("ReportPortal completeness not checked", f"A JUnit file matching '{patterns}' could not be read or parsed: {error}")
        set_outputs({"complete": "false"})
        return
    if not expected:
        # The caller asked for a check, so a job that produced no test cases is a lost run, not nothing to compare.
        warn("ReportPortal completeness not checked", f"No test cases found in the JUnit files matching '{patterns}'.")
        set_outputs({"complete": "false", "expected-items": "0"})
        return
    url = f"{env['RP_ENDPOINT']}/api/v1/{env['RP_PROJECT_NAME']}/launch/uuid/{env['RP_LAUNCH_UUID']}"
    reading = wait_for_items(url, env["RP_API_KEY"], expected, timeout)
    complete = reading.total is not None and reading.total >= expected
    if not complete:
        found = f"could not be read ({reading.problem})" if reading.total is None else f"holds {reading.total}"
        warn(
            "ReportPortal results incomplete",
            f"The job ran {expected} tests and the launch {found}. Some results did not reach ReportPortal.",
        )
    set_outputs(
        {
            "complete": str(complete).lower(),
            "reported-items": "" if reading.total is None else str(reading.total),
            "expected-items": str(expected),
        }
    )


def finish() -> None:
    """Finish the launch that start created and, when asked, check that every test reached it.

    ReportPortal derives the launch status from the test results. Does nothing when no launch was started.
    """
    env = os.environ
    launch_uuid = env.get("RP_LAUNCH_UUID")
    if not launch_uuid:
        return  # reporting was off, so there is nothing to finish
    patterns = env.get("INPUT_JUNIT_PATHS", "")
    url = f"{env['RP_ENDPOINT']}/api/v2/{env['RP_PROJECT_NAME']}/launch/{launch_uuid}/finish"
    try:
        request_json("PUT", url, env["RP_API_KEY"], {"endTime": now_iso()})
    except REQUEST_ERRORS as error:
        warn("ReportPortal launch not finished", f"{describe(error)}. The launch stays in progress until ReportPortal closes it.")
        if patterns:
            set_outputs({"complete": "false"})  # the launch could not be reached, so nothing is verified
        return
    if patterns:
        check_completeness(patterns)


class JunitResult(NamedTuple):
    """One test execution read from a JUnit file."""

    suite: str  # the JUnit class name, which for pytest is the dotted module path
    name: str
    status: str  # a ReportPortal item status: PASSED, FAILED or SKIPPED
    seconds: float
    detail: str  # the failure or skip message and text, empty for a pass


STATUS_RANK = {"PASSED": 0, "SKIPPED": 1, "FAILED": 2}
# A launch log is read on the launch page, so a file longer than a long report is cut. 32,000 characters is
# several times a typical failure analysis and keeps each request small.
LAUNCH_LOG_LIMIT = 32_000


def junit_status(case: ET.Element) -> tuple[str, str]:
    """Map a JUnit test case to a ReportPortal status and the text that explains it.

    Args:
        case: A testcase element.

    Returns:
        The status and the failure, error or skip message with its text, empty for a pass.
    """
    for tag, status in (("failure", "FAILED"), ("error", "FAILED"), ("skipped", "SKIPPED")):
        child = case.find(tag)
        if child is not None:
            return status, "\n".join(part for part in (child.get("message"), child.text) if part)
    return "PASSED", ""


def read_junit(patterns: str) -> list[JunitResult]:
    """Read the test executions from the JUnit files matching the space-separated glob patterns.

    Counts executions the way expected_items does: within a file, test cases with the same class and name
    are one execution, which takes the worst status of the cases and their summed time, since pytest writes
    a separate test case for a failing setup or teardown next to the test itself. A file matched twice is
    read once.

    Args:
        patterns: Space-separated glob patterns, relative to the working directory or absolute.

    Returns:
        The executions in file and document order.

    Raises:
        xml.etree.ElementTree.ParseError: A matched file is not valid XML.
        OSError: A matched path cannot be read, for example a directory.
    """
    paths = sorted({os.path.realpath(path) for pattern in shlex.split(patterns) for path in glob.glob(pattern, recursive=True)})
    results: list[JunitResult] = []
    for path in paths:
        merged: dict[tuple[str, str], JunitResult] = {}
        for case in ET.parse(path).getroot().iter("testcase"):  # noqa: S314 - the job's own test results
            status, detail = junit_status(case)
            key = (case.get("classname") or "", case.get("name") or "")
            result = JunitResult(*key, status, float(case.get("time") or 0), detail)
            previous = merged.get(key)
            if previous is not None:
                worst = max(previous, result, key=lambda candidate: STATUS_RANK[candidate.status])
                result = worst._replace(seconds=previous.seconds + result.seconds)
            merged[key] = result
        results.extend(merged.values())
    return results


class Server(NamedTuple):
    """A ReportPortal project reachable through the tunnel."""

    endpoint: str
    project: str
    api_key: str

    def request(self, method: str, path: str, body: Mapping[str, Any] | None = None, version: str = "v2") -> dict[str, Any]:
        """Send a request to the project's API. The item and launch writes live in v2, reads in v1."""
        return request_json(method, f"{self.endpoint}/api/{version}/{self.project}{path}", self.api_key, body)


class OpenLaunch(NamedTuple):
    """A launch ready to take replayed tests."""

    uuid: str
    start: datetime  # the earliest a replayed test may start
    failed: int  # failed tests it already held
    passed: int  # passed tests it already held


def epoch_millis(moment: datetime) -> int:
    """Return the moment as the milliseconds since the epoch that ReportPortal's item API takes."""
    return int(moment.timestamp() * 1000)


def launch_status(results: list[JunitResult], earlier_failed: int = 0, earlier_passed: int = 0) -> str | None:
    """Choose the launch status for imported results.

    A skipped test does not fail a launch, as with the launch-status choice on a live run.

    Args:
        results: The replayed test executions.
        earlier_failed: Failed tests the launch already held before the replay.
        earlier_passed: Passed tests the launch already held before the replay.

    Returns:
        FAILED when any test failed, PASSED when some passed and none failed, otherwise None so
        ReportPortal chooses, as it does for a launch of only skipped tests.
    """
    statuses = {result.status for result in results}
    if earlier_failed or "FAILED" in statuses:
        return "FAILED"
    return "PASSED" if earlier_passed or "PASSED" in statuses else None


def reopen_launch(server: Server, launch_uuid: str, earliest_start: datetime) -> OpenLaunch:
    """Reopen a launch in rerun mode so replayed tests can join it.

    A finished launch keeps the status it was given, and a second finish does not change it. Rerun mode
    keeps the launch's tests and puts it back in progress, so finishing it again recomputes the status.

    Args:
        server: The ReportPortal project.
        launch_uuid: The launch to reopen, finished or not.
        earliest_start: When the first replayed test would start if the launch were old enough.

    Returns:
        The launch, with the earliest start a replayed test may have.
    """
    held = server.request("GET", f"/launch/uuid/{launch_uuid}", version="v1")
    executions = (held.get("statistics") or {}).get("executions") or {}
    # ReportPortal reports the start of a launch it is asked for by uuid in epoch milliseconds.
    started = datetime.fromtimestamp(int(held["startTime"]) / 1000, tz=timezone.utc)
    reopen = {"name": held["name"], "startTime": to_iso(started), "mode": "DEFAULT", "rerun": True, "rerunOf": launch_uuid}
    uuid = str(server.request("POST", "/launch", reopen)["id"])
    # A test that starts before its launch is dropped, which a parallel run can cause because its test times add up to more than the elapsed time.
    return OpenLaunch(uuid, max(earliest_start, started), int(executions.get("failed") or 0), int(executions.get("passed") or 0))


# ReportPortal renders a log message as Markdown only when it starts with this marker.
MARKDOWN_MODE = "!!!MARKDOWN_MODE!!!"
# The annotation fields test-results-report writes to its spool, with the labels the log shows.
AI_FIELDS = (
    ("category", "Category"),
    ("what_failed", "What failed"),
    ("why_failed", "Why it failed"),
    ("likely_reason", "Likely reason"),
    ("next_check", "Next check"),
)
# A pattern the analysis applied to every failure in the run says nothing about this test in particular.
MATCH_STRATEGY_NOTES = {"single_pattern": "run-wide pattern, not matched to this test specifically"}

# The AI analysis category that names who fixes a failure, as ReportPortal's default defect type. A
# category with no clear owner (unknown/mixed) leaves the test To Investigate.
AI_DEFECT_TYPES = {"code/core logic": "pb001", "test/false failure": "ab001", "infra/external": "si001", "configuration": "si001"}

AIAnnotations = dict[tuple[str, str], list[dict[str, str]]]


class AIReading(NamedTuple):
    """A spool's AI annotations, and how many distinct tests the analysed run saw fail."""

    annotations: AIAnnotations
    failures: int


class RunFilter(NamedTuple):
    """The workflow run whose spool lines apply: the spool is appended to, so it can hold earlier runs' lines."""

    run_id: str
    run_attempt: int


def current_run(env: Mapping[str, str]) -> RunFilter | None:
    """Return this workflow run, or None with a notice when GITHUB_RUN_ID or GITHUB_RUN_ATTEMPT is unset or not a number."""
    run_id, attempt = env.get("GITHUB_RUN_ID", ""), env.get("GITHUB_RUN_ATTEMPT", "")
    if run_id and attempt.isdigit():
        return RunFilter(run_id, int(attempt))
    notice("ReportPortal AI annotations not filtered by run", "GITHUB_RUN_ID or GITHUB_RUN_ATTEMPT is not set, so every spool line is used.")
    return None


def read_ai_annotations(path: str, run: RunFilter | None = None) -> AIReading:
    """Read the per-test AI failure annotations from a test-results-report spool.

    Each NDJSON line of this run that has both a junit key (the testcase's raw classname and name) and an
    ai object is kept under that key, compared as exact strings, the same key read_junit gives a test. A
    key can hold several different annotations, for example a test whose call failed and whose teardown
    errored, which the spool writes as two events and the JUnit file as one testcase; each is kept once,
    in spool order. An unreadable file or line is a notice, never a failed import: the tests are worth
    more than their annotations.

    Args:
        path: The spool, or empty when none was given.
        run: Only lines with this run_id and run_attempt are used; None uses every line.

    Returns:
        The distinct annotations by (classname, name), and how many distinct tests failed in the spool's
        lines of this run, which is what the analysis saw even when only some of its JUnit files are imported.
    """
    if not path:
        return AIReading({}, 0)
    try:
        lines = Path(path).read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        notice("ReportPortal AI annotations skipped", f"Cannot read '{path}': {describe(error)}.")
        return AIReading({}, 0)
    annotations: AIAnnotations = {}
    failed: set[str] = set()
    unreadable = 0
    for line in lines:
        if not line.strip():
            continue
        try:
            event = json.loads(line)
        except ValueError:
            unreadable += 1
            continue
        if not isinstance(event, dict):
            continue
        if run is not None and (event.get("run_id") != run.run_id or event.get("run_attempt") != run.run_attempt):
            continue
        if event.get("status") == "failed":
            failed.add(json.dumps(event.get("junit") or event.get("test_id"), sort_keys=True))
        junit, ai = event.get("junit"), event.get("ai")
        if not (isinstance(junit, dict) and isinstance(ai, dict)):
            continue
        classname, name = junit.get("classname"), junit.get("name")
        if not (isinstance(classname, str) and isinstance(name, str)):
            continue
        fields = {field: value for field, value in ai.items() if isinstance(value, str) and value}
        found = annotations.setdefault((classname, name), [])
        if fields not in found:
            found.append(fields)
    if unreadable:
        notice("ReportPortal AI annotations partly read", f"Skipped {unreadable} line(s) of '{path}' that are not JSON.")
    return AIReading(annotations, len(failed))


def ai_log_message(annotation: Mapping[str, str]) -> str:
    """Write an annotation as a compact Markdown log, saying how it was matched to the test."""
    strategy = annotation.get("match_strategy", "")
    note = MATCH_STRATEGY_NOTES.get(strategy)
    header = f"AI failure analysis ({strategy}: {note})" if note else f"AI failure analysis ({strategy})" if strategy else "AI failure analysis"
    lines = [f"**{header}**", ""] + [f"- **{label}:** {annotation[field]}" for field, label in AI_FIELDS if annotation.get(field)]
    return MARKDOWN_MODE + "\n".join(lines)


def attach_ai_log(server: Server, launch_uuid: str, item: str, annotation: Mapping[str, str], at: datetime) -> bool:
    """Post a test's AI failure annotation as an INFO log on its item, just after its failure log at `at`.

    INFO, not ERROR or WARN: ReportPortal's auto-analysis and error filters read ERROR logs, which hold the
    real failure text, and the annotation is a hypothesis about it, not another failure.

    Returns:
        True when ReportPortal took the log. A refusal is warned and never stops the import.
    """
    # One millisecond after the failure log, so the annotation always sorts after the failure it explains.
    log = {"itemUuid": item, "launchUuid": launch_uuid, "time": epoch_millis(at) + 1, "level": "INFO", "message": ai_log_message(annotation)}
    try:
        server.request("POST", "/log/entry", log)
    except REQUEST_ERRORS as error:
        warn("ReportPortal AI annotation not attached", f"{describe(error)}. The test was imported without it.")
        return False
    return True


def ai_issue(annotations: list[dict[str, str]], only_failure: bool) -> dict[str, Any] | None:
    """Return the defect a failed test is filed under when its AI annotations confidently name one.

    Confident means every annotation has the same category, the category names a defect type, and each
    was matched to this test's own failure text (text_match), or the run had this one failure so a
    run-wide pattern (single_pattern) can only be about it. A run-wide pattern over several failures
    could cover a real product bug among them, so those tests stay To Investigate with the log attached.
    The defect is marked auto-analysed, so ReportPortal shows it came from analysis and a person can change it.

    Args:
        annotations: The test's distinct AI annotations.
        only_failure: Whether this test is the run's only failure.
    """
    confident = {"text_match", "single_pattern"} if only_failure else {"text_match"}
    if any(annotation.get("match_strategy") not in confident for annotation in annotations):
        return None
    categories = {annotation.get("category", "").strip().lower() for annotation in annotations}
    if len(categories) != 1:
        return None  # two categories disagree on the cause, even when they share a defect type
    (category,) = categories
    locator = AI_DEFECT_TYPES.get(category)
    if locator is None:
        return None
    return {"issueType": locator, "autoAnalyzed": True, "comment": f"Set from the AI failure analysis category '{category}'."}


def replay_result(
    server: Server,
    launch_uuid: str,
    suites: dict[str, str],
    result: JunitResult,
    start: datetime,
    annotations: AIAnnotations | None = None,
    only_failure: bool = False,
    defect_types: bool = False,
) -> tuple[datetime, int, bool]:
    """Send one test, with its suite when new and its failure or skip text, and return when it ended.

    Args:
        server: The ReportPortal project.
        launch_uuid: The launch the test belongs to.
        suites: The suite item uuids made so far by suite name, which this adds to.
        result: The test to send.
        start: When the test started.
        annotations: AI failure annotations by exact (classname, name); a failed test gets each of its own as a log.
        only_failure: Whether this is the run's only failed test, which lets a run-wide pattern set its defect type.
        defect_types: Whether a confident AI category may set the defect type; otherwise only the logs are attached.

    Returns:
        When the test ended, how many AI annotations were attached to it, and whether its defect type was set from them.
    """
    if result.suite not in suites:
        suite = {"name": result.suite, "type": "SUITE", "launchUuid": launch_uuid, "startTime": epoch_millis(start)}
        suites[result.suite] = str(server.request("POST", "/item", suite)["id"])
    end = start + timedelta(seconds=result.seconds)
    step = {"name": f"{result.suite}::{result.name}", "type": "STEP", "launchUuid": launch_uuid, "startTime": epoch_millis(start), "hasStats": True}
    item = str(server.request("POST", f"/item/{suites[result.suite]}", step)["id"])
    if result.detail:
        level = "ERROR" if result.status == "FAILED" else "WARN"
        log = {"itemUuid": item, "launchUuid": launch_uuid, "time": epoch_millis(end), "level": level, "message": result.detail}
        server.request("POST", "/log/entry", log)
    matched = (annotations or {}).get((result.suite, result.name), []) if result.status == "FAILED" else []
    attached = sum(attach_ai_log(server, launch_uuid, item, annotation, end) for annotation in matched)
    finish: dict[str, Any] = {"launchUuid": launch_uuid, "endTime": epoch_millis(end), "status": result.status}
    issue = ai_issue(matched, only_failure) if matched and defect_types else None
    if result.status == "SKIPPED":
        finish["issue"] = {"issueType": "NOT_ISSUE"}  # a skip is not a defect to investigate
    elif issue is not None:
        finish["issue"] = issue
    server.request("PUT", f"/item/{item}", finish)
    return end, attached, issue is not None


def finish_launch(server: Server, launch_uuid: str, end: datetime, status: str | None) -> None:
    """Finish a launch, with the given status or the one ReportPortal derives when it is None."""
    body: dict[str, Any] = {"endTime": to_iso(end)}
    if status is not None:
        body["status"] = status
    server.request("PUT", f"/launch/{launch_uuid}/finish", body)


def read_launch_log(path: str) -> str | None:
    """Read the file to attach to the launch, cut to LAUNCH_LOG_LIMIT characters.

    Args:
        path: The file, or empty when none was given.

    Returns:
        Its text, or None with a notice when it is missing, empty or unreadable, since a run without the
        file (for example one whose analysis did not run) still imports its tests.
    """
    if not path:
        return None
    try:
        text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
    except OSError as error:
        notice("ReportPortal launch log skipped", f"Cannot read '{path}': {describe(error)}.")
        return None
    if not text:
        notice("ReportPortal launch log skipped", f"'{path}' is empty.")
        return None
    if len(text) > LAUNCH_LOG_LIMIT:
        text = text[:LAUNCH_LOG_LIMIT] + f"\n\n[Cut at {LAUNCH_LOG_LIMIT} characters; the job summary has the full text.]"
    return text


def attach_launch_log(server: Server, launch_uuid: str, text: str, at: datetime) -> bool:
    """Post the Markdown text as a log on the launch itself, which is a log entry without an item.

    A failure is warned and does not stop the launch being finished.

    Returns:
        True when ReportPortal took the log.
    """
    body = {"launchUuid": launch_uuid, "time": epoch_millis(at), "level": "INFO", "message": MARKDOWN_MODE + text}
    try:
        server.request("POST", "/log/entry", body)
    except REQUEST_ERRORS as error:
        warn("ReportPortal launch log not attached", f"{describe(error)}. The tests were imported without it.")
        return False
    return True


class ImportOutcome(NamedTuple):
    """What an import attached besides the tests."""

    launch_log_attached: bool
    ai_logs_attached: int
    ai_defects_set: int


def import_results(
    server: Server,
    launch_uuid: str,
    results: list[JunitResult],
    launch_log: str | None = None,
    reading: AIReading | None = None,
    defect_types: bool = False,
) -> ImportOutcome:
    """Replay test results into an existing ReportPortal launch through the REST API.

    ReportPortal's JUnit import plugin cannot be relied on, and a live run cannot hold a Teleport tunnel
    for hours, so a long run is replayed after it ends from the JUnit file. Tests are laid out one after
    another, ending when the replay runs, so the launch carries the real durations and approximate start times.

    Args:
        server: The ReportPortal project.
        launch_uuid: The launch to add the tests to, finished or not. It is finished again afterwards.
        results: The test executions to replay.
        launch_log: Text to post as a log on the launch before it is finished, or None.
        reading: The spool's AI failure annotations by exact (classname, name), attached to the matching failed
            tests, and how many tests the analysed run saw fail.
        defect_types: Whether a confident AI category may set a failed test's defect type.

    Returns:
        Whether the launch log was attached, how many AI annotations were, and how many tests got their defect type from them.

    Raises:
        Exception: A request failed. The launch is finished with the tests that arrived first, so it is
            never left in progress, and the failure is raised.
    """
    cursor = datetime.now(timezone.utc) - timedelta(seconds=sum(result.seconds for result in results))
    opened = reopen_launch(server, launch_uuid, cursor)
    cursor = opened.start
    suites: dict[str, str] = {}
    ended: dict[str, datetime] = {}
    ai_logs = ai_defects = 0
    annotations = reading.annotations if reading else {}
    # The only failure both here and in the analysed run: importing some of a run's JUnit files must not make a
    # run-wide pattern look as if it were about the one failure that was imported.
    only_failure = reading is not None and reading.failures == 1 and sum(result.status == "FAILED" for result in results) == 1
    try:
        for result in results:
            cursor, attached_ai, defect_set = replay_result(server, opened.uuid, suites, result, cursor, annotations, only_failure, defect_types)
            ended[result.suite] = cursor
            ai_logs += attached_ai
            ai_defects += defect_set
        for suite, uuid in suites.items():
            server.request("PUT", f"/item/{uuid}", {"launchUuid": opened.uuid, "endTime": epoch_millis(ended[suite])})
    except Exception:
        # A launch left in progress hides the results it already held, so close it. The failure that got us here is raised and warned.
        with contextlib.suppress(OSError):
            finish_launch(server, opened.uuid, cursor, None)
        raise
    attached = launch_log is not None and attach_launch_log(server, opened.uuid, launch_log, cursor)
    finish_launch(server, opened.uuid, cursor, launch_status(results, opened.failed, opened.passed))
    return ImportOutcome(attached, ai_logs, ai_defects)


def import_launch() -> None:
    """Replay the job's JUnit files into the launch the start step created and record the outcome.

    Sets imported to true, or to false with a warning when the files held no tests. Any other failure is
    reported by main, which also sets imported to false. Attaches the launch-log-path file, when given, as a
    log on the launch and sets launch-log-attached. Attaches this run's AI annotations from the test-history-path
    spool to the failed tests they exactly match and sets ai-logs-attached to how many were, and, when
    ai-defect-types is true, ai-defects-set to how many of those tests were filed under the defect type their category names.
    Each path input falls back to the one test-results-report shared earlier in the job, so a workflow
    that runs it first needs no wiring.
    """
    env = os.environ
    patterns = env["INPUT_JUNIT_PATHS"]
    results = read_junit(patterns)
    if not results:
        warn("ReportPortal import failed", f"No test cases found in the JUnit files matching '{patterns}'.")
        set_outputs({"imported": "false"})
        return
    launch_log = read_launch_log(env.get("INPUT_LAUNCH_LOG_PATH") or env.get("TEST_RESULTS_REPORT_AI_ANALYSIS_PATH", ""))
    spool = env.get("INPUT_TEST_HISTORY_PATH") or env.get("TEST_RESULTS_REPORT_SPOOL_PATH", "")
    reading = read_ai_annotations(spool, current_run(env)) if spool else None
    defect_types = env.get("INPUT_AI_DEFECT_TYPES", "").strip().lower() == "true"
    server = Server(env["ENDPOINT"], env["INPUT_PROJECT"], env["INPUT_API_KEY"])
    outcome = import_results(server, env["INPUT_LAUNCH_UUID"], results, launch_log, reading, defect_types)
    print(
        f"Imported {len(results)} tests. Launch log attached: {str(outcome.launch_log_attached).lower()}."
        f" AI logs attached: {outcome.ai_logs_attached}. Defect types requested from the AI analysis: {outcome.ai_defects_set}."
    )
    set_outputs(
        {
            "imported": "true",
            "launch-log-attached": str(outcome.launch_log_attached).lower(),
            "ai-logs-attached": str(outcome.ai_logs_attached),
            "ai-defects-set": str(outcome.ai_defects_set),
        }
    )


STEPS: dict[str, Callable[[], None]] = {"prepare": prepare, "wait": wait, "start": start, "finish": finish, "import": import_launch}


def main() -> int:
    """Run the step named on the command line and return the exit code, which is always zero."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=STEPS)
    name = parser.parse_args().step
    try:
        STEPS[name]()
    except Exception as error:  # noqa: BLE001 - reporting must never fail the job, so every failure ends in a warning
        consequence = "The launch may stay in progress." if name in ("finish", "import") else "Tests run without reporting."
        warn(f"ReportPortal {name} failed", f"{type(error).__name__}: {error}. {consequence}")
        if name == "finish" and os.environ.get("INPUT_JUNIT_PATHS"):
            set_outputs({"complete": "false"})  # an empty output would read as "nothing went wrong"
        if name == "import":
            set_outputs({"imported": "false"})
    return 0


if __name__ == "__main__":
    sys.exit(main())
