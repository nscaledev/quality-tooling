"""Turn a Cobertura coverage XML file and diff-cover's JSON into a short Markdown report.

Standard library only, so it runs on any runner's python3.

    coverage_report.py report --xml coverage.xml --diff-json diff-cover.json --output report.md ...
    coverage_report.py cap --limit 60000 report.md body.md
"""

import argparse
import json
import sys
import xml.etree.ElementTree as ET
from pathlib import Path


def spans(numbers):
    """Fold line numbers into ranges: [12, 13, 14, 15, 40] -> "12-15, 40"."""
    runs = []
    for number in sorted(set(numbers)):
        if runs and number == runs[-1][1] + 1:
            runs[-1][1] = number
        else:
            runs.append([number, number])
    return ", ".join(str(a) if a == b else f"{a}-{b}" for a, b in runs)


def total(xml_path):
    """Total coverage from the Cobertura root, with branches when the file measures any.

    Returns (percent text, what was measured, covered fraction), or None when the file measures nothing.
    Lines and branches are counted together, as coverage.py's own total does.
    """
    root = ET.parse(xml_path).getroot()

    def count(name):
        return int(float(root.get(name) or 0))

    lines, branches = count("lines-valid"), count("branches-valid")
    measured = lines + branches
    if measured == 0:
        return None
    covered = count("lines-covered") + count("branches-covered")
    return as_percent(covered, measured), "lines and branches" if branches else "lines", covered / measured


def as_percent(covered, measured):
    """Percent text that, like coverage.py, never rounds a partial result up to 100.0 or down to 0.0."""
    value = 100 * covered / measured
    if covered < measured:
        value = min(value, 99.9)
    if covered > 0:
        value = max(value, 0.1)
    return f"{value:.1f}"


def packages(xml_path):
    """Line coverage per Cobertura package, lowest first: [(name, covered, measured)].

    Lines are counted as each class (file) lists them, like the root totals, so the rows add up
    to them. A class can also list the same lines again under its methods; those are skipped.
    """
    counts = {}
    for package in ET.parse(xml_path).getroot().iter("package"):
        name = package.get("name") or "."
        for line in package.iterfind("classes/class/lines/line"):
            covered, measured = counts.get(name, (0, 0))
            counts[name] = (covered + (int(float(line.get("hits") or 0)) > 0), measured + 1)
    return sorted(((n, c, m) for n, (c, m) in counts.items()), key=lambda p: (p[1] / p[2], p[0]))


def change(now, before):
    """Percentage-point change between two covered fractions: "+0.4", "-1.2", "0.0", or "-<0.1" for a change too small to round."""
    points = round(100 * (now - before), 1)
    if points:
        return f"{points:+.1f}"
    if now == before:
        return "0.0"
    return "+<0.1" if now > before else "-<0.1"


def code(text):
    """A Markdown code span that a backtick in the text cannot end early."""
    return "`" + text.replace("`", "'") + "`"


def package_table(rows, limit=20, baseline=None, baseline_branch="base"):
    """A collapsed Markdown table of the lowest-covered packages.

    With a baseline ({name: covered fraction}), a column shows each package's change against it.
    """
    if not rows:
        return ""
    # Drop the prefix every package shares, such as a Go module path, cut at a separator.
    names = [name for name, _, _ in rows]
    first, last = min(names), max(names)
    prefix = first[: next((i for i, (a, b) in enumerate(zip(first, last)) if a != b), len(first))] if len(names) > 1 else ""
    prefix = prefix[: prefix.rfind("/" if any("/" in name for name in names) else ".") + 1]
    if any(name == prefix for name in names):
        prefix = ""
    pipe = "\\|"  # a pipe inside a table cell, even in a code span, must be escaped
    def cells(name, covered, measured):
        row = [code(name[len(prefix):]).replace("|", pipe), f"{as_percent(covered, measured)}% ({covered} of {measured})"]
        if baseline is not None:
            row.append(change(covered / measured, baseline[name]) if name in baseline else "new")
        return "| " + " | ".join(row) + " |"

    header = "| Package | Lines |\n| --- | --- |\n"
    if baseline is not None:
        header = f"| Package | Lines | vs {baseline_branch} |\n| --- | --- | --- |\n"
    shown = [cells(*row) for row in rows[:limit]]
    more = f"\n{len(rows) - limit} more packages are not shown.\n" if len(rows) > limit else ""
    return (f"\n<details><summary>Line coverage by package, lowest first ({len(rows)} {'package' if len(rows) == 1 else 'packages'})</summary>\n\n"
            + header + "\n".join(shown) + "\n" + more + "\n</details>\n")


def render(title, marker, head_sha, run_url, measured_path, total_result, diff, baseline=None):
    """The report's Markdown. baseline is (label, total result) for the "vs main" figure, or None."""
    of = f" of {code(measured_path)}" if measured_path else ""
    under = f" under {code(measured_path)}" if measured_path else ""
    lines = [marker, f"## {title}", "", f"For {head_sha[:7]} ([CI run]({run_url})).", ""]
    if total_result:
        percent, measured, fraction = total_result
        versus = ""
        if baseline and baseline[1] and baseline[1][1] == measured:
            versus = f" ({change(fraction, baseline[1][2])} vs {baseline[0]})"
        lines.append(f"- Total coverage{of}, {measured}: **{percent}%**{versus}")
    else:
        lines.append(f"- Total coverage: n/a, the coverage report measures no lines{under}.")

    if diff is None:
        lines.append("- Changed-line coverage: unavailable, diff-cover did not run; see the job log.")
        return "\n".join(lines) + "\n"

    changed = diff["total_num_lines"]
    if changed == 0:
        lines.append(f"- Changed-line coverage: n/a, no changed line appears in the coverage report{under}. "
                     "If the PR does change measured code, see Troubleshooting in the action's README.")
        return "\n".join(lines) + "\n"

    covered = changed - diff["total_num_violations"]
    lines.append(f"- Changed-line coverage: **{as_percent(covered, changed)}%** ({covered} of {changed} lines)")
    uncovered = [
        f"- {code(path)}: {spans(stats['violation_lines'])}"
        for path, stats in diff["src_stats"].items()
        if stats["violation_lines"]
    ]
    if uncovered:
        lines += ["", "Uncovered changed lines:", "", *uncovered]
    return "\n".join(lines) + "\n"


def cap(text, limit):
    """Keep a comment under GitHub's size limit, pointing to the job summary for the rest."""
    if len(text) <= limit:
        return text
    cut = text[:limit].rsplit("\n", 1)[0]
    if cut.count("<details>") > cut.count("</details>"):
        cut += "\n\n</details>"
    return cut + "\n\n_Report truncated; the full report is in the CI run's job summary._\n"


def main(argv=None):
    parser = argparse.ArgumentParser()
    commands = parser.add_subparsers(dest="command", required=True)
    report = commands.add_parser("report")
    report.add_argument("--xml", required=True)
    report.add_argument("--diff-json", default="")
    report.add_argument("--output", required=True)
    report.add_argument("--title", required=True)
    report.add_argument("--marker", required=True)
    report.add_argument("--head-sha", required=True)
    report.add_argument("--run-url", required=True)
    report.add_argument("--measured-path", default="")
    report.add_argument("--footer", default="")
    report.add_argument("--baseline-xml", default="")
    report.add_argument("--baseline-branch", default="")
    report.add_argument("--baseline-sha", default="")
    capped = commands.add_parser("cap")
    capped.add_argument("--limit", type=int, required=True)
    capped.add_argument("source")
    capped.add_argument("target")
    args = parser.parse_args(argv)

    if args.command == "cap":
        text = Path(args.source).read_text(encoding="utf-8")
        Path(args.target).write_text(cap(text, args.limit), encoding="utf-8")
        return 0

    try:
        total_result = total(args.xml)
    except (OSError, ET.ParseError, ValueError) as error:
        print(f"::warning::No coverage report written: cannot read {args.xml}: {error}")
        return 0
    diff = None
    if args.diff_json:
        try:
            diff = json.loads(Path(args.diff_json).read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            print(f"::warning::Cannot read diff-cover's output {args.diff_json}: {error}")
    baseline = base_packages = None
    if args.baseline_xml:
        try:
            branch = args.baseline_branch or "base"
            label = f"{branch} at {args.baseline_sha[:7]}" if args.baseline_sha else branch
            baseline = (label, total(args.baseline_xml))
            base_packages = {name: covered / measured for name, covered, measured in packages(args.baseline_xml)}
        except Exception as error:  # noqa: BLE001 - any bad baseline only drops the comparison
            print(f"::warning::Cannot read the baseline coverage {args.baseline_xml}, so there is no comparison: {error}")
            baseline = base_packages = None
    render_args = (args.title, args.marker, args.head_sha, args.run_url, args.measured_path, total_result)
    try:
        text = render(*render_args, diff, baseline)
    except (KeyError, TypeError, AttributeError) as error:
        print(f"::warning::diff-cover's output has an unexpected shape ({error!r}); reporting the total only.")
        text = render(*render_args, None, baseline)
    try:
        text += package_table(packages(args.xml), baseline=base_packages, baseline_branch=args.baseline_branch or "base")
    except (OSError, ET.ParseError, ValueError) as error:
        print(f"::warning::Cannot list coverage by package: {error}")
    if args.footer.strip():
        text += f"\n{args.footer.strip()}\n"
    Path(args.output).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
