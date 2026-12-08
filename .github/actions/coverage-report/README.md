# Coverage Report

Turn a Cobertura coverage XML file into a short coverage report for a pull request, and keep one pull request comment up to date with it.

The report shows:

- the total coverage in the XML file, lines and branches when it measures branches;
- the coverage of the lines the pull request changes, from [diff-cover](https://github.com/Bachmann1234/diff_cover), or a plain "n/a" when it changes no measured lines;
- the uncovered changed lines per file, folded into ranges such as `12-15, 40`;
- line coverage per package, lowest first, in a collapsed table: the 20 lowest, without the prefix every package name shares, such as a Go module path.

```markdown
<!-- coverage-report -->
## Unit-test coverage

For 1a2b3c4 ([CI run](https://github.com/OWNER/REPO/actions/runs/1)).

- Total coverage of `src/app`, lines and branches: **91.2%**
- Changed-line coverage: **50%** (5 of 10 lines)

Uncovered changed lines:

- `src/app/api.py`: 12-15, 40

<details><summary>Line coverage by package, lowest first (3 packages)</summary>

| Package | Lines |
| --- | --- |
| `app.api` | 84.0% (84 of 100) |
| `app` | 92.5% (37 of 40) |
| `app.models` | 100.0% (60 of 60) |

</details>
```

The action is report-only. It never fails the job: every step continues on error, and a missing or unreadable coverage file only skips the report. It sends nothing outside GitHub. Producing the coverage XML stays with the caller; convert other formats to Cobertura first, for example a Go profile with `gocover-cobertura`.

## Two modes, two jobs

- `mode: report` runs in the job that measured coverage. It writes the report to the job summary and uploads it as an artifact. It needs no write permission.
- `mode: comment` runs in a later job with `pull-requests: write`. It downloads the artifact and posts the report as a pull request comment, or edits the comment it posted before, found by `marker`.

The comment runs in its own job so the job that runs the tests never holds a token that can write to the pull request. The comment mode skips fork and Dependabot pull requests, whose token is read-only; they keep the job summary.

## Usage

```yaml
on: pull_request

jobs:
  test:
    runs-on: ubuntu-24.04
    permissions:
      contents: read
    steps:
      - uses: actions/checkout@v4
        with:
          fetch-depth: 0 # diff-cover needs the base branch's history

      - name: Run tests
        id: tests
        run: pytest --cov --cov-report=xml:coverage.xml

      - name: Report coverage
        if: ${{ !cancelled() && steps.tests.outcome != 'skipped' }}
        continue-on-error: true
        timeout-minutes: 5
        uses: nscaledev/quality-tooling/.github/actions/coverage-report@main
        with:
          coverage-xml: coverage.xml
          measured-path: src/app

  coverage-comment:
    needs: test
    if: >-
      ${{ !cancelled() && github.event_name == 'pull_request'
      && github.event.pull_request.head.repo.full_name == github.repository
      && github.event.pull_request.user.login != 'dependabot[bot]' }}
    runs-on: ubuntu-24.04
    permissions:
      pull-requests: write
    concurrency:
      group: coverage-comment-${{ github.event.pull_request.number }}
      cancel-in-progress: true
    steps:
      - uses: nscaledev/quality-tooling/.github/actions/coverage-report@main
        continue-on-error: true
        timeout-minutes: 5
        with:
          mode: comment
```

The job-level `if` on `coverage-comment` only saves starting a runner; the action checks the same conditions itself. Pin the action by commit SHA instead of `@main` if your repository pins actions.

Keep `continue-on-error` and `timeout-minutes` on both `uses:` steps. Every step inside the action already continues on error, but a composite action cannot set a time limit on its own steps, so a stuck package download or GitHub API call would otherwise hold the job until the job's own time limit and fail it.

The `concurrency` group lets only one comment job per pull request run at a time, so two quick pushes cannot both create a comment.

With a shallow checkout that has only the merge commit, set `compare-branch: HEAD^1` instead of fetching the full history.

## Inputs

| Input | Mode | Default | Description |
| --- | --- | --- | --- |
| `mode` | both | `report` | `report` or `comment`. |
| `coverage-xml` | report | | Path to the Cobertura coverage XML file. |
| `compare-branch` | report | `origin/<base branch>` | Git ref that changed lines are measured against. The checkout must hold its history (`fetch-depth: 0`). Without it and outside a pull request, the report shows the total only. |
| `measured-path` | report | | Path the coverage measures, such as `src/app`, shown in the report. |
| `title` | report | `Unit-test coverage` | Heading of the report. |
| `marker` | both | `<!-- coverage-report -->` | Hidden HTML comment the report starts with. Use the same value in both modes, and a different one for each report on the same pull request. |
| `footer` | report | | Markdown added at the end of the report, such as a note that only some test shards reported. |
| `artifact-name` | both | `coverage-report` | Artifact that carries the report from one mode to the other. Like `marker`, use a different one for each report in a workflow run; a later upload with the same name replaces the earlier one, so in a test matrix report from one shard only. |
| `github-token` | comment | `github.token` | Token to comment with; needs `pull-requests: write`. The earlier comment is looked up among those by `github-actions[bot]`, so keep the default token. |

## Outputs

| Output | Description |
| --- | --- |
| `report-path` | Path of the Markdown report in report mode, empty when none was written. |

## Troubleshooting

- **"Changed-line coverage: unavailable"**: diff-cover did not run. The job log says why: usually the base branch is missing from a shallow checkout (`fetch-depth: 0`), or the runner's Python is older than 3.11.
- **Every changed line is uncovered, or none is measured**: the file paths in the XML do not match the repository paths. Make the coverage tool write paths relative to the repository root, or the `<sources>` element point at it.
- **A new comment on every push**: `marker` differs between the two modes, or `github-token` is not the job token.
- **"The downloaded report does not start with this marker"**: two reports share one `artifact-name`. Give each report its own `marker` and `artifact-name`.
- **The comment shows an older commit**: no report was written for the latest push, for example because the tests stopped before writing the XML, so the earlier comment stays. Its "For <sha>" line says which commit it describes. A run for an older push that finishes after a newer one leaves the comment alone.

## diff-cover

diff-cover and its dependencies are installed from `requirements.txt`, pinned by hash, into their own virtual environment. That needs Python 3.11 or newer on the runner, as on `ubuntu-24.04`. To upgrade, regenerate the file with the command at its top.

## Tests

```bash
python3 -m unittest discover -s .github/actions/coverage-report/tests -v
```

The `Coverage Report Action` workflow runs these tests, runs the action on a fixture, and posts and updates its own comment on pull requests that change the action.
