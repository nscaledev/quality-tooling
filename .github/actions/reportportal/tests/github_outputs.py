"""Read the outputs a step wrote to its GITHUB_OUTPUT file."""

from __future__ import annotations

from pathlib import Path


def read_outputs(path: Path) -> dict[str, str]:
    """Parse a GITHUB_OUTPUT file, whose values are wrapped in random delimiters, into a dict."""
    outputs: dict[str, str] = {}
    lines = path.read_text().splitlines()
    for i, line in enumerate(lines):
        if "<<" in line:
            name, delimiter = line.split("<<", 1)
            outputs[name] = lines[i + 1] if lines[i + 1] != delimiter else ""
    return outputs
