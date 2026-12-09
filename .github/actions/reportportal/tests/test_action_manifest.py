"""Structural checks on the action manifest, which the script's own tests never load."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import reportportal as rp
import yaml

ACTION = Path(__file__).resolve().parents[1] / "action.yml"


@pytest.fixture
def manifest() -> dict[str, Any]:
    """The parsed action manifest."""
    loaded: dict[str, Any] = yaml.safe_load(ACTION.read_text())
    return loaded


def test_the_manifest_parses_and_declares_the_completeness_interface(manifest: dict[str, Any]) -> None:
    """Given the manifest, it is valid YAML and declares the junit-paths input and the completeness outputs."""
    # Act
    inputs, outputs = set(manifest["inputs"]), set(manifest["outputs"])

    # Assert
    assert {"junit-paths", "completeness-timeout"} <= inputs
    assert {"complete", "reported-items", "expected-items"} <= outputs


def test_every_output_reads_a_step_that_exists(manifest: dict[str, Any]) -> None:
    """Given each output expression, the step it reads has an id, so the output cannot silently be empty."""
    # Arrange
    step_ids = {step["id"] for step in manifest["runs"]["steps"] if "id" in step}

    # Act
    read_steps = {step for output in manifest["outputs"].values() for step in re.findall(r"steps\.([\w-]+)\.outputs", output["value"])}

    # Assert
    assert read_steps <= step_ids


def test_the_manifest_and_the_script_agree_on_the_default_timeout(manifest: dict[str, Any]) -> None:
    """Given the timeout default declared in two places, the manifest and the script do not drift apart."""
    # Act
    declared = float(manifest["inputs"]["completeness-timeout"]["default"])

    # Assert
    assert declared == rp.completeness_timeout("")


def test_the_import_step_gets_every_input_the_script_reads_and_runs_after_a_tunnel(manifest: dict[str, Any]) -> None:
    """Given the import step, it passes the environment the script reads, and the tunnel steps run in import mode, so a missing input cannot fail only in a real workflow."""
    # Arrange
    steps = {step["id"]: step for step in manifest["runs"]["steps"] if "id" in step}
    script = (Path(__file__).resolve().parents[1] / "scripts" / "reportportal.py").read_text()
    body = script[script.index("def import_launch") : script.index("STEPS: dict")]

    # Act
    read = set(re.findall(r'env(?:\.get)?\(?\[?"((?:INPUT_|ENDPOINT)[A-Z_]*)"', body)) | {"ENDPOINT"}
    passed = set(steps["import"]["env"])

    # Assert
    assert read <= passed
    for tunnel_step in ("teleport-setup", "tunnel", "wait"):
        assert "inputs.mode == 'import'" in steps[tunnel_step]["if"]
