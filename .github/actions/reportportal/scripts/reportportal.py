#!/usr/bin/env python3
"""Run one step of the ReportPortal action.

The action calls this script once per step: prepare, wait, start or finish. Every step exits
zero. When something goes wrong it prints a workflow warning and leaves its outputs unset, which
the action treats as reporting being off, so a ReportPortal problem never fails the job.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

HEALTH_ATTEMPTS = 15
HEALTH_INTERVAL_SECONDS = 2
REQUEST_TIMEOUT_SECONDS = 30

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


def now_iso() -> str:
    """Return the current UTC time as an ISO 8601 string with milliseconds."""
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def tunnel_answers(port: str, health_path: str, timeout: float) -> bool:
    """Return whether the tunnel on the given local port answers its health path."""
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}{health_path}", timeout=timeout):
            return True
    except OSError:
        return False


def request_json(method: str, url: str, api_key: str, body: Mapping[str, Any]) -> dict[str, Any]:
    """Send a JSON request to ReportPortal and return the decoded response.

    Raises:
        OSError: The request failed or ReportPortal answered with an error status.
        ValueError: The response body was not JSON.
    """
    # Every URL is built from the fixed local tunnel endpoint, so the scheme is always http.
    request = urllib.request.Request(  # noqa: S310
        url,
        data=json.dumps(body).encode(),
        method=method,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT_SECONDS) as response:  # noqa: S310
        result: dict[str, Any] = json.load(response)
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


def finish() -> None:
    """Finish the launch that start created.

    ReportPortal derives the launch status from the test results. Does nothing when no launch was started.
    """
    env = os.environ
    launch_uuid = env.get("RP_LAUNCH_UUID")
    if not launch_uuid:
        return  # reporting was off, so there is nothing to finish
    url = f"{env['RP_ENDPOINT']}/api/v2/{env['RP_PROJECT_NAME']}/launch/{launch_uuid}/finish"
    try:
        request_json("PUT", url, env["RP_API_KEY"], {"endTime": now_iso()})
    except REQUEST_ERRORS as error:
        warn("ReportPortal launch not finished", f"{describe(error)}. The launch stays in progress until ReportPortal closes it.")


STEPS: dict[str, Callable[[], None]] = {"prepare": prepare, "wait": wait, "start": start, "finish": finish}


def main() -> int:
    """Run the step named on the command line and return the exit code, which is always zero."""
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("step", choices=STEPS)
    name = parser.parse_args().step
    try:
        STEPS[name]()
    except Exception as error:  # noqa: BLE001 - reporting must never fail the job, so every failure ends in a warning
        warn(f"ReportPortal {name} failed", f"{type(error).__name__}: {error}. Tests run without reporting.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
