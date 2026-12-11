# Coverage Report

Turn a Cobertura coverage XML file into a short coverage report for a pull request, and keep one pull request comment up to date with it.

The report shows:

- the total coverage in the XML file, lines and branches when it measures branches;
- the coverage of the lines the pull request changes, from [diff-cover](https://github.com/Bachmann1234/diff_cover), or a plain "n/a" when no changed line appears in the coverage report. Only committed changes count: uncommitted edits made by earlier steps in the job are ignored;
- the uncovered changed lines per file, folded into ranges such as `12-15, 40`;
- line coverage per package, lowest first, in a collapsed table: the 20 lowest, without the prefix every package name shares, such as a Go module path.

```markdown
<!-- coverage-report -->
## Unit-test coverage

For 1a2b3c4 ([CI run](https://github.com/OWNER/REPO/actions/runs/1)).

- Total coverage of `src/app`, lines and branches: **91.2%** (+0.3 vs main at 9f8e7d6)
- Changed-line coverage: **50.0%** (5 of 10 lines)

Uncovered changed lines:

- `src/app/api.py`: 12-15, 40

<details><summary>Line coverage by package, lowest first (3 packages)</summary>

| Package | Lines | vs main |
| --- | --- | --- |
| `app.api` | 84.0% (84 of 100) | -1.0 |
| `app` | 92.5% (37 of 40) | new |
| `app.models` | 100.0% (60 of 60) | 0.0 |

</details>
```

The action is report-only. It never fails the job: every step continues on error, and a missing or unreadable coverage file only skips the report. It sends nothing outside GitHub; it only downloads diff-cover from PyPI. Producing the coverage XML stays with the caller; convert other formats to Cobertura first. For a Go profile use [`boumenot/gocover-cobertura`](https://github.com/boumenot/gocover-cobertura), which merges the lines that a profile from `-coverpkg` lists more than once; with a converter that does not, the total and the package table count those lines as listed, while diff-cover treats such a line as uncovered if any copy was missed.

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
      group: ${{ github.workflow }}-coverage-comment-${{ github.event.pull_request.number }}
      cancel-in-progress: false
      queue: max
    steps:
      - uses: nscaledev/quality-tooling/.github/actions/coverage-report@main
        continue-on-error: true
        timeout-minutes: 5
        with:
          mode: comment
```

The job-level `if` on `coverage-comment` only saves starting a runner; the action checks the same conditions itself. Pin the action by commit SHA instead of `@main` if your repository pins actions.

Keep `continue-on-error` and `timeout-minutes` on both `uses:` steps. Every step inside the action already continues on error, but a composite action cannot set a time limit on its own steps, so a stuck package download or GitHub API call would otherwise hold the job until the job's own time limit and fail it.

The `concurrency` group lets only one comment job per workflow and pull request run at a time, so two quick pushes cannot both create a comment. It queues jobs rather than cancelling them: GitHub orders jobs by when they reach the group, so with `cancel-in-progress: true` a late job for an older commit could cancel the current commit's job and then skip its own stale report, leaving no current comment. `queue: max` keeps every pending job too, so a stale one cannot replace the current one while it waits. If one workflow posts more than one report, add the report's name to the group as well, or the comment jobs cancel each other.

### Compared with main

Set `baseline-artifact` in report mode, and run the job on pushes to the default branch as well as on pull requests, to show how a pull request changes coverage. The "vs main" figures in the example above come from it.

```yaml
on:
  push:
    branches: [main]
  pull_request:

jobs:
  test:
    permissions:
      contents: read
      actions: read # to download the baseline
    steps:
      # ...
      - name: Report coverage
        uses: nscaledev/quality-tooling/.github/actions/coverage-report@main
        with:
          coverage-xml: coverage.xml
          baseline-artifact: coverage-baseline
```

On a push to the default branch, report mode uploads `coverage-xml` under that name and keeps it for 30 days. On a pull request, it downloads the one saved by the newest successful push to the base branch, made by the same workflow in the same repository (a pull request, fork or failed run never counts), and the report shows the change in percentage points: on the total line, and in a "vs main" column of the package table, where a package the baseline lacks shows as `new`. Totals are only compared when both measure the same thing, lines or lines and branches.

The baseline is the base branch's newest successful run, not the commit the pull request branched from, so if the base branch has moved on since, its changes show up in the comparison until the branch is updated. The report names the baseline commit. Upload is unconditional on a push, so pass `baseline-artifact` only when the run measured all of its coverage (for example, leave it empty when some test shards did not report); a red run is skipped anyway. Without a baseline, because none has been saved yet, it expired, the last 10 successful pushes saved none, or the token lacks `actions: read`, the report has no comparison and says why in the job log.

### Fetching less history

Instead of fetching the full history, you can check out with `fetch-depth: 2` and set `compare-branch: HEAD^1`: on a pull request the checkout is the merge commit, and its first parent is the base branch. With `fetch-depth: 1`, `HEAD^1` does not exist and changed lines are not measured.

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
| `baseline-artifact` | report | | Artifact name for the default branch's coverage XML. Uploaded on pushes to the default branch, downloaded on pull requests (needs `actions: read`) to show the change against it. See [Compared with main](#compared-with-main). |
| `github-token` | both | `github.token` | Token to comment with, which needs `pull-requests: write`, and to read the baseline with, which needs `actions: read`. The earlier comment is looked up among those by `github-actions[bot]`, so keep the default token. |

## Outputs

| Output | Description |
| --- | --- |
| `report-path` | Path of the Markdown report in report mode, empty when none was written. |

## Troubleshooting

- **"Changed-line coverage: unavailable"**: diff-cover did not run. The job log says why: usually the base branch is missing from a shallow checkout (`fetch-depth: 0`), or the runner's Python is older than 3.11.
- **Every changed line is uncovered, or "no changed line appears in the coverage report" although the PR changes measured code**: the file paths in the XML do not match the repository paths. Make the coverage tool write paths relative to the repository root, or the `<sources>` element point at it.
- **A new comment on every push**: `marker` differs between the two modes, or `github-token` is not the job token.
- **"The downloaded report does not start with this marker"**: two reports share one `artifact-name`. Give each report its own `marker` and `artifact-name`.
- **The comment shows an older commit**: no report was written for the latest push, for example because the tests stopped before writing the XML, so the earlier comment stays. Its "For <sha>" line says which commit it describes. A run for an older push that finishes after a newer one leaves the comment alone, even when the newer push starts no run of its own (a `paths:` filter or `[skip ci]`); the comment then stays on an earlier commit, or a new pull request gets none until the next push that runs the workflow.

## diff-cover

diff-cover and its dependencies are installed from `requirements.txt`, pinned by hash, into their own virtual environment. That needs Python 3.11 or newer on the runner, as on `ubuntu-24.04`. To upgrade, regenerate the file with the command at its top.

## Tests

```bash
python3 -m unittest discover -s .github/actions/coverage-report/tests -v
```

The `Coverage Report Action` workflow runs these tests, runs the action on a fixture, and posts and updates its own comment on pull requests that change the action.
