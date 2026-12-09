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
    assert {"junit-paths", "completeness-timeout", "skips-fail-launch"} <= inputs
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


def test_the_finish_step_passes_the_skips_setting_to_the_script(manifest: dict[str, Any]) -> None:
    """Given the finish step, it hands skips-fail-launch to the script as the variable the script reads."""
    # Act
    finish_env = next(step["env"] for step in manifest["runs"]["steps"] if step.get("id") == "finish")

    # Assert
    assert finish_env["INPUT_SKIPS_FAIL_LAUNCH"] == "${{ inputs.skips-fail-launch }}"
    assert manifest["inputs"]["skips-fail-launch"]["default"] == "true"
