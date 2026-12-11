import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import coverage_report  # noqa: E402

FIXTURES = Path(__file__).parent / "fixtures"
COMMON = ["--title", "Unit-test coverage", "--marker", "<!-- coverage-report -->",
          "--head-sha", "0123456789abcdef", "--run-url", "https://example.invalid/run/1", "--measured-path", "src/app"]


def report(xml, diff_json="", *extra):
    with tempfile.TemporaryDirectory() as tmp:
        output = Path(tmp) / "report.md"
        coverage_report.main(["report", "--xml", str(xml), "--diff-json", diff_json, "--output", str(output), *COMMON, *extra])
        return output.read_text() if output.exists() else None


def diff_file(tmp, payload):
    path = Path(tmp) / "diff-cover.json"
    path.write_text(json.dumps(payload))
    return str(path)


class Spans(unittest.TestCase):
    def test_folds_runs_and_keeps_single_lines(self):
        self.assertEqual(coverage_report.spans([40, 12, 13, 14, 15, 15]), "12-15, 40")

    def test_empty(self):
        self.assertEqual(coverage_report.spans([]), "")


class Report(unittest.TestCase):
    def test_changed_lines_with_percentage_and_uncovered_ranges(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = report(FIXTURES / "cobertura.xml", diff_file(tmp, {
                "total_num_lines": 10, "total_num_violations": 5, "total_percent_covered": 50,
                "src_stats": {"src/app/a.py": {"violation_lines": [12, 13, 14, 15, 40]},
                              "src/app/b.py": {"violation_lines": []}},
            }))
        self.assertEqual(text, (
            "<!-- coverage-report -->\n## Unit-test coverage\n\n"
            "For 0123456 ([CI run](https://example.invalid/run/1)).\n\n"
            "- Total coverage of `src/app`, lines and branches: **75.0%**\n"
            "- Changed-line coverage: **50.0%** (5 of 10 lines)\n\n"
            "Uncovered changed lines:\n\n- `src/app/a.py`: 12-15, 40\n"
            "\n<details><summary>Line coverage by package, lowest first (1 package)</summary>\n\n"
            "| Package | Lines |\n| --- | --- |\n| `fixture` | 83.3% (5 of 6) |\n\n</details>\n"
        ))

    def test_no_measured_lines_changed_is_na(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = report(FIXTURES / "cobertura.xml", diff_file(tmp, {
                "total_num_lines": 0, "total_num_violations": 0, "total_percent_covered": 100, "src_stats": {},
            }))
        self.assertIn("- Changed-line coverage: n/a, no changed line appears in the coverage report under `src/app`.", text)
        self.assertNotIn("Uncovered", text)

    def test_without_diff_cover_output_still_reports_the_total(self):
        text = report(FIXTURES / "cobertura.xml")
        self.assertIn("**75.0%**", text)
        self.assertIn("unavailable, diff-cover did not run", text)

    def test_unexpected_diff_cover_output_still_reports_the_total(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = report(FIXTURES / "cobertura.xml", diff_file(tmp, {"foo": 1}))
        self.assertIn("**75.0%**", text)
        self.assertIn("unavailable, diff-cover did not run", text)

    def test_changed_line_percent_never_rounds_to_0(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = report(FIXTURES / "cobertura.xml", diff_file(tmp, {
                "total_num_lines": 300, "total_num_violations": 299, "total_percent_covered": 0, "src_stats": {},
            }))
        self.assertIn("**0.3%** (1 of 300 lines)", text)

    def test_backticks_in_paths_cannot_end_the_code_span(self):
        with tempfile.TemporaryDirectory() as tmp:
            text = report(FIXTURES / "cobertura.xml", diff_file(tmp, {
                "total_num_lines": 1, "total_num_violations": 1, "total_percent_covered": 0,
                "src_stats": {"a`@b.py": {"violation_lines": [1]}},
            }))
        self.assertIn("- `a'@b.py`: 1\n", text)

    def test_options_may_start_with_a_dash(self):
        text = report(FIXTURES / "cobertura.xml", "", "--footer=---")
        self.assertTrue(text.endswith("\n---\n"))

    def test_footer_ends_the_report(self):
        text = report(FIXTURES / "cobertura.xml", "", "--footer", "  Only 3 of 10 shards reported.\n")
        self.assertTrue(text.endswith("\n\nOnly 3 of 10 shards reported.\n"))

    def test_missing_xml_writes_nothing(self):
        self.assertIsNone(report(FIXTURES / "missing.xml"))


class Packages(unittest.TestCase):
    def test_lowest_first_and_lines_counted_as_listed(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "coverage.xml"
            path.write_text(
                '<coverage><packages>'
                '<package name="b"><classes><class filename="b.go"><lines>'
                '<line number="1" hits="0"/><line number="1" hits="2"/><line number="2" hits="1"/>'
                '</lines></class></classes></package>'
                '<package name="a"><classes><class filename="a.go"><lines>'
                '<line number="1" hits="0"/><line number="2" hits="1"/>'
                '</lines></class></classes></package>'
                '<package name="empty"/>'
                '</packages></coverage>')
            self.assertEqual(coverage_report.packages(path), [("a", 1, 2), ("b", 2, 3)])

    def test_rows_add_up_to_the_total_with_repeated_and_method_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "coverage.xml"
            path.write_text(
                '<coverage lines-valid="3" lines-covered="2"><packages><package name="p"><classes>'
                '<class filename="p.go"><methods><method name="f"><lines><line number="2" hits="1"/></lines>'
                '</method></methods><lines><line number="1" hits="0"/><line number="1" hits="1"/>'
                '<line number="2" hits="1"/></lines></class></classes></package></packages></coverage>')
            (_, covered, measured), = coverage_report.packages(path)
            self.assertEqual(coverage_report.as_percent(covered, measured), coverage_report.total(path)[0])

    def test_table_is_capped(self):
        rows = [(f"p{i}", 1, 2) for i in range(25)]
        table = coverage_report.package_table(rows)
        self.assertIn("(25 packages)", table)
        self.assertEqual(table.count("| `p"), 20)
        self.assertIn("5 more packages are not shown.", table)
        self.assertEqual(coverage_report.package_table([]), "")

    def test_shared_prefix_is_dropped(self):
        table = coverage_report.package_table([("example.com/mod/src/a", 1, 2), ("example.com/mod/src/ab", 1, 2)])
        self.assertIn("| `a` |", table)
        self.assertIn("| `ab` |", table)
        table = coverage_report.package_table([("app", 1, 2), ("app.api", 1, 2)])
        self.assertIn("| `app` |", table)
        self.assertIn("| `app.api` |", table)
        self.assertIn("| `app.api` |", coverage_report.package_table([("app.api", 1, 2)]))
        table = coverage_report.package_table([("example.com/mod/v1.2", 1, 2), ("example.com/mod/v1.3", 1, 2)])
        self.assertIn("| `v1.2` |", table)

    def test_pipe_in_a_package_name_does_not_split_the_row(self):
        self.assertIn("| `a\\|b` |", coverage_report.package_table([("a|b", 1, 2)]))


class Total(unittest.TestCase):
    def total_of(self, attributes):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "coverage.xml"
            path.write_text(f"<coverage {attributes}/>")
            return coverage_report.total(path)

    def test_lines_only(self):
        self.assertEqual(self.total_of('lines-valid="8" lines-covered="6" branches-valid="0"'), ("75.0", "lines", 0.75))

    def test_partial_coverage_never_shows_100(self):
        self.assertEqual(self.total_of('lines-valid="10000" lines-covered="9999"')[0], "99.9")

    def test_nothing_measured(self):
        self.assertIsNone(self.total_of('lines-valid="0"'))


class Baseline(unittest.TestCase):
    """The fixture measures 6 lines and 2 branches, 6 of 8 covered (75.0%); package fixture has 5 of 6 lines."""

    BASE = ('<coverage lines-valid="6" lines-covered="4" branches-valid="2" branches-covered="1"><packages>'
            '<package name="fixture"><classes><class filename="fixture.py"><lines>'
            '<line number="1" hits="1"/><line number="2" hits="1"/><line number="3" hits="1"/>'
            '<line number="4" hits="1"/><line number="5" hits="0"/><line number="6" hits="0"/>'
            '</lines></class></classes></package></packages></coverage>')

    def with_baseline(self, xml, *extra):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "base.xml"
            base.write_text(xml)
            return report(FIXTURES / "cobertura.xml", "", "--baseline-xml", str(base), *extra)

    def test_total_and_packages_show_the_change_against_the_baseline(self):
        text = self.with_baseline(self.BASE, "--baseline-branch", "main", "--baseline-sha", "abcdef0123")
        self.assertIn("- Total coverage of `src/app`, lines and branches: **75.0%** (+12.5 vs main at abcdef0)\n", text)
        self.assertIn("| Package | Lines | vs main |\n| --- | --- | --- |\n| `fixture` | 83.3% (5 of 6) | +16.7 |", text)

    def test_a_package_the_baseline_lacks_is_new(self):
        text = self.with_baseline(self.BASE.replace('name="fixture"', 'name="other"'), "--baseline-branch", "main")
        self.assertIn("| `fixture` | 83.3% (5 of 6) | new |", text)

    def test_no_change_shows_zero_not_a_signed_zero(self):
        self.assertEqual(coverage_report.change(0.5, 0.5), "0.0")
        self.assertEqual(coverage_report.change(0.4, 0.5), "-10.0")

    def test_a_change_too_small_to_round_keeps_its_direction(self):
        self.assertEqual(coverage_report.change(9999 / 10000, 1.0), "-<0.1")
        self.assertEqual(coverage_report.change(0.5004, 0.5), "+<0.1")

    def test_totals_of_different_kinds_are_not_compared(self):
        text = self.with_baseline(self.BASE.replace('branches-valid="2"', 'branches-valid="0"'), "--baseline-branch", "main")
        self.assertIn("- Total coverage of `src/app`, lines and branches: **75.0%**\n", text)

    def test_an_unreadable_baseline_leaves_the_report_as_without_one(self):
        self.assertEqual(self.with_baseline("not xml", "--baseline-branch", "main"), report(FIXTURES / "cobertura.xml"))

    def test_a_baseline_with_an_impossible_count_leaves_the_report_as_without_one(self):
        bad = self.BASE.replace('lines-valid="6"', 'lines-valid="inf"').replace('hits="1"', 'hits="inf"', 1)
        self.assertEqual(self.with_baseline(bad, "--baseline-branch", "main"), report(FIXTURES / "cobertura.xml"))


class Cap(unittest.TestCase):
    def test_short_text_is_unchanged(self):
        self.assertEqual(coverage_report.cap("a\nb\n", 100), "a\nb\n")

    def test_long_text_is_cut_at_a_line_and_points_to_the_summary(self):
        capped = coverage_report.cap("line\n" * 100, 52)
        self.assertTrue(capped.startswith("line\n" * 10 + "\n_Report truncated"))
        self.assertLess(len(capped), 200)

    def test_cut_inside_details_closes_it_before_the_note(self):
        capped = coverage_report.cap("head\n<details><summary>s</summary>\n" + "| row |\n" * 100 + "</details>\n", 120)
        self.assertIn("</details>\n\n_Report truncated", capped)


if __name__ == "__main__":
    unittest.main()
