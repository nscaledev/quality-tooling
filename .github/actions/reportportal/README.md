# ReportPortal

Reports a job's pytest runs to the team's ReportPortal as one launch. ReportPortal is private, so the job joins Teleport with its GitHub identity and opens a local tunnel to the app. The action then installs `pytest-reportportal`, starts a launch, and points every later pytest run in the job at it through `PYTEST_ADDOPTS`. A final call finishes the launch; ReportPortal derives its status from the results.

The action never fails the job. If it is switched off, misconfigured, or ReportPortal does not answer, it prints a warning and the tests run exactly as before.

## Usage (pytest)

```yaml
permissions:
  id-token: write   # lets the job join Teleport

steps:
  - uses: nscaledev/quality-tooling/.github/actions/reportportal@main
    with:
      project: my-project
      launch: e2e-dev
      attributes: env:dev version:1.2.3
      api-key: ${{ secrets.REPORTPORTAL_API_KEY }}

  - run: uv run pytest -m e2e      # unchanged
  - run: uv run pytest -m other    # reports to the same launch

  - if: always()
    id: reportportal-finish
    uses: nscaledev/quality-tooling/.github/actions/reportportal@main
    with:
      mode: finish
      project: my-project
      api-key: ${{ secrets.REPORTPORTAL_API_KEY }}
      junit-paths: reports/*.xml   # optional: check that every test reached the launch
```

The start step exports `PYTEST_ADDOPTS` (appended to any existing value), `RP_API_KEY` and the launch details to every later step, so the test steps need no `env`. Run it after the environment is created (for example after `uv sync`): the plugin is installed into the `.venv` found from `working-directory`, and `uv run` keeps it. With `pytest-xdist` the run is still one launch.

Every pytest step after the start step inherits these options, so each needs the plugin. A step that uses a different Python environment must install the plugin there itself, or run before the start step. Without the plugin pytest rejects `--reportportal` and fails. The start step exports the requirement it installed as `RP_PLUGIN_SPEC` (empty when `install-plugin` is `false`), so such a step can install the same version and fall back to running without the reporting options if that fails.

Leave `launch` empty to only open the tunnel, for example for a Go or Playwright upload step of your own.

### Replaying a run that is too long for the tunnel

The tunnel lasts as long as its Teleport session, 45 minutes, and the pytest plugin cannot reconnect, so a longer step cannot report live. Run it without the plugin reporting, then call the action again after it with `mode: import` and the start step's `launch-uuid`:

```yaml
- name: Replay the hardware results into ReportPortal
  if: ${{ !cancelled() && steps.reportportal.outputs.ready == 'true' }}
  uses: nscaledev/quality-tooling/.github/actions/reportportal@<sha>
  with:
    mode: import
    project: my-project
    launch-uuid: ${{ steps.reportportal.outputs.launch-uuid }}
    junit-paths: tests/reports/hardware.xml
    api-key: ${{ secrets.REPORTPORTAL_API_KEY }}
    tunnel-port: "18889" # the first tunnel may still hold its port
    diag-port: "57265"
```

The step opens a fresh tunnel and adds each test in the JUnit files to the launch through the REST API: its status, real duration, and failure or skip text as a log. A launch takes its status when it is finished and a plain second finish does not change it, so the step first reopens the launch in ReportPortal's rerun mode, which keeps its tests, then finishes it again with a status that counts all of them. The finish step can therefore run before the replay.

Tests are laid out one after another, ending when the step runs, so durations are right and start times are approximate. Tests that ran in parallel are laid out in sequence and look longer than they were. A skipped test is recorded as skipped with no defect, and a launch with a failure is `FAILED`. If the replay fails partway, the launch is finished with the tests that arrived, and `imported` is `false`. The step does not use ReportPortal's JUnit import plugin, whose version has to match the server's.

#### Attaching a failure analysis to the launch

Give the import step a Markdown file in `launch-log-path` and it is posted, rendered as Markdown, as a log on the launch itself, before the launch is finished, so it sits next to the failed tests. The usual file is the failure analysis written by `test-results-report`.

When `test-results-report` runs earlier in the same job, nothing needs wiring: it shares its analysis file and spool as `TEST_RESULTS_REPORT_AI_ANALYSIS_PATH` and `TEST_RESULTS_REPORT_SPOOL_PATH`, and the import uses them when `launch-log-path` and `test-history-path` are empty. When a job runs `test-results-report` more than once, the last run's files are the ones shared, including empty paths when it had none; pass the paths explicitly to import an earlier report's. A shared path is set only for a file that exists. Environment variables do not cross jobs, so a ReportPortal job separate from the test job has to carry the files over as an artifact and pass the paths. Passing them explicitly looks like this:

```yaml
- name: Import the results into ReportPortal
  uses: nscaledev/quality-tooling/.github/actions/reportportal@<sha>
  with:
    mode: import
    project: my-project
    launch-uuid: ${{ steps.reportportal.outputs.launch-uuid }}
    junit-paths: test-results/junit.xml
    launch-log-path: ${{ steps.report.outputs.ai-analysis-path }}
    test-history-path: ${{ steps.report.outputs.test-history-spool-path }}
    api-key: ${{ secrets.REPORTPORTAL_API_KEY }}
```

A missing or empty file (for example a passing run, which has no analysis) is skipped with a notice. If ReportPortal refuses the log, the step warns, still finishes the launch, and `imported` stays `true`; `launch-log-attached` says whether the log arrived.

#### Attaching each failed test's AI annotation

`test-history-path` takes the NDJSON spool `test-results-report` writes when it publishes test history. Each line carries the testcase's raw JUnit `classname` and `name` as `junit`, and a failed test the AI analysis annotated also carries `ai`, the same values Grafana gets as `test.history.ai.*`. After a test is replayed with status `FAILED`, the step looks up its exact `(classname, name)`, the key it already reads from the JUnit file (`classname` or `""`, `name` or `""`), and posts the annotation as an `INFO` log on that test item, one millisecond after the failure log so it always sorts after it. Nothing is matched loosely: a name that differs in case, whitespace or a suffix gets nothing, and so does a passed or skipped test.

The log starts with `AI failure analysis (<match_strategy>)`. `single_pattern` means the analysis found one run-wide pattern and applied it to every failure, not to this test specifically; `text_match` means the pattern matched this test's failure text. The annotation is `INFO` rather than `ERROR` so ReportPortal's auto-analysis and error filters keep working on the real failure text.

The spool is appended to, so it can hold lines from earlier runs or attempts. Only lines whose `run_id` and `run_attempt` match `GITHUB_RUN_ID` and `GITHUB_RUN_ATTEMPT` are used. Without those variables, as when run locally, every line is used and the step says so in a notice. The spool `test-results-report` shares through the job's environment is a copy of only that report's lines, so a test that ran twice in one job gets the annotation of the report that ran last, or none. A `test-history-path` input given by hand is the whole spool, and two reports of the same test in one run both apply.

One test can have several different annotations. For example, a pytest test whose call failed and whose teardown errored is two events in the spool but one testcase in the JUnit file. Each different annotation is attached as its own log, labelled with its match strategy; a repeated one is attached once.

A missing or unreadable spool, or a line that is not JSON, is a notice and the tests import as usual. A refused log is a warning and never stops the launch being finished; `ai-logs-attached` counts the annotation logs that arrived.

#### Setting the defect type from the AI category

Off by default: set `ai-defect-types: 'true'` to turn it on for a project once its AI analysis has proved reliable there. How well a failure can be classified depends on the project's context, and a wrong defect type can hide a real product bug, while the AI log alone only adds a hint.

With it on, when the AI analysis is confident about a failed test, it is filed under the ReportPortal defect type its category names instead of To Investigate. Confident means every annotation of the test has the same category, and each was matched to the test's own failure text (`text_match`), or the test is the only failure both in this import and in the run the analysis saw (counted from the spool, so importing some of a run's JUnit files does not make a run-wide pattern look specific). A run-wide pattern (`single_pattern`) over several failures could hide a real product bug among them, so those tests stay To Investigate with the AI log attached. A filed test is marked auto-analysed (the AA badge) with a comment naming the category, so a person can see where it came from and change it:

| AI category | Defect type |
| --- | --- |
| `code/core logic` | Product Bug |
| `test/false failure` | Automation Bug |
| `infra/external`, `configuration` | System Issue |

`unknown/mixed`, any other category, or annotations with different categories (even two that map to the same defect type) leave the test To Investigate. `ai-defects-set` counts the tests sent with a defect type; ReportPortal applies the finish asynchronously, so it counts requests. The import log line reports the launch log, the AI logs and the defect types requested, so a run can be checked without opening ReportPortal.

Known limit: a `text_match` can rest on a single shared word (for example "database" in both a connection timeout and an application bug), and equal scores go to the first pattern, so a confident category can still be wrong. That is why it is opt-in.

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `enabled` | no | `true` | Anything other than `true` switches reporting off without removing the step. Without an API key the action does nothing anyway. |
| `mode` | no | `start` | `start` opens the tunnel and starts the launch. `finish` ends it; call it last with `if: always()`. `import` opens a tunnel and replays the JUnit files in `junit-paths` into the launch in `launch-uuid`. |
| `project` | yes | | ReportPortal project, one per domain. |
| `launch` | no | | Launch name, for example `e2e-dev`. Empty opens the tunnel only. |
| `launch-uuid` | no | | With `import`, the launch to add the tests to, normally the start step's `launch-uuid` output. It may already be finished. |
| `attributes` | no | | Extra launch attributes, space-separated `key:value`. Values cannot contain spaces. |
| `description` | no | | Launch description. |
| `api-key` | yes | | API key of the CI user. Exported to later steps as `RP_API_KEY`. |
| `install-plugin` | no | `true` | Install `pytest-reportportal` into the test environment. Set `false` if the repository already depends on it. |
| `plugin-version` | no | `5.6.13` | Version of `pytest-reportportal` to install. |
| `working-directory` | no | `.` | Directory whose Python environment gets the plugin. |
| `teleport-token` | no | `github-qa-tools` | Teleport GitHub join token that allows this repository to reach the app. The name is not a secret. |
| `teleport-proxy` | no | `nscale.teleport.sh:443` | Teleport proxy. |
| `teleport-app` | no | `qa-stg-europe-west2-reportportal` | Teleport application name. |
| `tunnel-port` | no | `18888` | Local port for the tunnel. |
| `health-path` | no | `/health` | Path that answers 200 when the app is reachable. |
| `diag-port` | no | `57264` | Diagnostics port of the tunnel process. Differs from the Grafana tunnel's 57263 so both can run in one job. |
| `junit-paths` | no | | Space-separated glob patterns of the JUnit files the job wrote, relative to the job's workspace and not to the `working-directory` input. In `finish` mode the action counts their test cases, compares the count with the launch and sets `complete`; empty skips the check. In `import` mode these are the files that are replayed. |
| `test-history-path` | no | | With `import`, `test-results-report`'s NDJSON spool (`test-history-spool-path`). Each failed test with an exactly matching AI annotation gets it as a log, and, with `ai-defect-types`, its defect type when the category names one. Empty uses the spool `test-results-report` shared earlier in the job. See [Attaching each failed test's AI annotation](#attaching-each-failed-tests-ai-annotation). |
| `launch-log-path` | no | | With `import`, a text file to attach to the launch as a log before it is finished, such as `test-results-report`'s `ai-analysis-path`. A missing or empty file is skipped. Empty uses the analysis `test-results-report` shared earlier in the job. See [Attaching a failure analysis to the launch](#attaching-a-failure-analysis-to-the-launch). |
| `ai-defect-types` | no | `false` | With `import`, `true` lets a confident AI category set a failed test's defect type instead of To Investigate. See [Setting the defect type from the AI category](#setting-the-defect-type-from-the-ai-category). |
| `completeness-timeout` | no | `180` | Seconds the finish step waits for the launch to reach the expected count, a finite number of zero or more. It stops as soon as the count is reached, so a complete run pays nothing, and a launch that never reaches it makes the step wait the full timeout. ReportPortal processes results asynchronously, so the total can trail the end of the run. |

## Outputs

| Output | Description |
|---|---|
| `ready` | `true` when the launch started and later pytest runs report to it. With no `launch`, `true` means the tunnel answered. |
| `launch-uuid` | UUID of the started launch, empty unless reporting is on. |
| `endpoint` | Local endpoint, empty unless the tunnel answered. |
| `pytest-args` | The options appended to `PYTEST_ADDOPTS`, for logging. The API key is not in it. |
| `complete` | `true` when the launch holds at least as many tests as the JUnit files, `false` when it holds fewer or could not be checked (the launch could not be closed or read, no JUnit test cases were found, or a JUnit file could not be read). Empty only when `junit-paths` is unset, `mode` is not `finish`, or no launch was started. |
| `reported-items` | Tests the launch held when checked. Empty when it could not be read. |
| `expected-items` | Test cases counted in the JUnit files. |
| `imported` | With `import`: `true` when the files were replayed into the launch, `false` when they could not be, including when they held no test cases. Empty in other modes. |
| `ai-defects-set` | With `import`: how many failed tests were filed under the defect type their AI annotation category names; `0` unless `ai-defect-types` is `true`. Empty when the import did not run or failed. |
| `ai-logs-attached` | With `import`: how many AI annotation logs from `test-history-path` were attached to failed tests. Empty when the import did not run or failed. |
| `launch-log-attached` | With `import`: `true` when the `launch-log-path` file was attached to the launch, `false` when none was given, it was skipped or ReportPortal refused it. Empty when the import did not run or failed. |

## Conventions

- **Project:** one per domain or team (for example `my-project`), not one for the whole company. Retention, auto-analysis and access are per project.
- **Launch name:** one stable name per pipeline, for example `e2e-dev`. ReportPortal builds history and trends from launches with the same name, and its flaky-test and most-failed tables select launches by name. Put anything that changes per run (release, suite, trigger, branch) in the attributes. A release number in the name would give every release a history of one launch, so no test could show as flaky across releases. ReportPortal numbers launches per name, so `#16` is the sixteenth launch of that name.
- **Attributes:** `repo`, `branch` and `sha` are always added. Add `env`, `suite` (`All` for the whole suite, or the subset's name as a single word such as `smoke`, because attribute values cannot contain spaces), `trigger` (the GitHub event, such as `schedule` or `repository_dispatch`) and `version` (the release, when the run tests one) yourself, because dashboards filter on them. Put the run URL in `description`.
- **Credentials:** every team has its own project, its own CI user and its own API key; never reuse another team's. Once reporting starts, every later step in the job inherits the key, and the CI user's project memberships decide what it can reach, so a key shared across teams would give every repository using it write access to all of their projects. Name the user `ci-<project-name>` (for example `ci-my-project`), add it as a Member of its own team's project only, and keep its key as a secret limited to that team's repositories.

## Lost results

The pytest plugin never fails a run over reporting. In `reportportal_client` (`reportportal_client/core/rp_requests.py`, `HttpRequest.make`) a failed request is caught, logged as a warning that pytest captures, and dropped. `rp_api_retries` defaults to 0, so each request is tried once. Nothing counts or reports what was dropped, so a lost test leaves no trace in the job log. This comes from reading `pytest-reportportal` 5.6.13 and `reportportal-client`; the [plugin](https://github.com/reportportal/agent-python-pytest) and [client](https://github.com/reportportal/client-Python) READMEs do not describe the failure behaviour.

`junit-paths` closes that gap. The finish step counts the test cases in the JUnit files, reads the launch's test total and sets `complete` to `false` with a warning when the launch holds fewer. Use `complete == 'false'` to alert on it. Skipped tests count on both sides. Test cases with the same class and name in one file count once, because pytest writes an extra test case when a fixture teardown fails and ReportPortal receives one item. The same test in two files counts twice, and a file reached by differently spelled paths counts once. A `junit-paths` that matches no test cases also sets `complete` to `false`, because a job that produced no JUnit output is a lost run.

## Onboarding a team

Two things to set up: the people who open the dashboards, and the repositories that report. Each team has its own project, CI user and API key; do not reuse another team's.

### People

People reach ReportPortal through the Teleport app `qa-stg-europe-west2-reportportal`. Members of the Google group `teleport-qa-stg-app-reportportal` get it through the `reportportal-qa-stg-ui` Teleport role, which carries no Kubernetes access (see the `teleport-cloud-iac` README). Add a person to the group with a pull request to `gcloud-iac`: the group is defined in `groups/teleport-apps.yaml` and membership comes from `user-mappings/<team>.yaml`. Atlantis plans and applies it, as that repository's README describes. ReportPortal then enforces sign-in and project membership inside the app, so the person also needs access to the team's project there: ask an SDET with the `superadmin` login to add them to the project.

### Repositories

Any SDET with access to the QA 1Password vault can do these steps. Do not reuse another team's project, user or key.

1. Open ReportPortal through the Teleport app `qa-stg-europe-west2-reportportal`, log in with the `superadmin` credentials from the QA 1Password vault, and create the team's project (one per domain or team).
2. Create a CI user for the team, named `ci-<project-name>`, and add it to that project as a Member. Add it to no other project.
3. Log in as that user, create an API key in its profile, and store it as a secret named `REPORTPORTAL_API_KEY` that only the team's repositories can read. The key is shown once.
4. Add the team's repositories to the `github-qa-tools` bot in `teleport-cloud-iac` (`bots/bot_definitions.tf`) and open a PR.
5. In each repository, add `id-token: write` and the start and finish steps above, with the attributes from Conventions. Pass `junit-paths` to the finish step so a run that lost results is reported (see Lost results). Reporting starts once the secret exists, and stops if you remove it.
6. Run once and check that the launch appears in the team's project.

Because the action never fails the job, a reporting problem leaves only a warning on a green run. Add a last step that alerts when the finish step's `complete` output is `false`, or when the start step's `ready` output is not `true` and reporting was meant to happen. `ready` is also `false` on a fork or Dependabot run, where the secret is empty, and when `enabled` is not `true`; `complete` is empty when `junit-paths` is unset or no launch started, so compare it with `'false'` rather than testing it for `true`. Give the start step an `id`, and put a flag for whether the secret is set on the job:

```yaml
env:
  REPORTPORTAL_KEY_SET: ${{ secrets.REPORTPORTAL_API_KEY != '' }}

steps:
  - id: reportportal-start
    uses: nscaledev/quality-tooling/.github/actions/reportportal@main
    # ...as in Usage...

  # ...tests, then the finish step with id reportportal-finish...

  - if: always() && (steps.reportportal-finish.outputs.complete == 'false' || (env.REPORTPORTAL_KEY_SET == 'true' && steps.reportportal-start.outputs.ready != 'true'))
    run: echo "::warning::ReportPortal did not get every result from this run"   # or post to Slack
```

Remove the alert step too when you set `enabled: false`, since the flag only reflects the secret.

### Dashboard ideas

Some ideas for dashboards, each built on a filter over the attributes above. A filter is `name equals <launch name>` plus an attribute such as `trigger:repository_dispatch` or `trigger:schedule`.

- **Release health:** a launches table (it shows the `version` attribute), a donut of the latest run, a donut of all runs, a pass/fail trend and a duration chart, on a filter for deploy-triggered runs.
- **Nightly health:** the same widgets on a filter for scheduled runs.
- **Test health:** the flaky, most-failed and slowest tables and a test-count growth chart.

## Limits

- Needs Python 3.9 or newer on the runner (the script uses only the standard library). GitHub-hosted runners have it.
- Needs Teleport 18.6.4 or newer for the tunnel (the cluster runs 18.11). The tunnel sets no `TELEPORT_*` environment variables, so it does not interfere with other Teleport steps in the job.
- Pull requests from forks and Dependabot runs get no GitHub identity token, so they cannot join Teleport. They run without reporting.
- Only pytest is supported so far. Go and Playwright results need an upload step of their own; use the action with no `launch` for the tunnel.
- The plugin is installed into `.venv/bin/python` (Linux and macOS layout), using uv or the venv's own pip. A venv created by uv has no pip, so without uv the install fails and the action reports nothing.
- The plugin is installed unpinned by the repository's lockfile. Set `install-plugin: false` and depend on it in your own lock if you need that.
- If the job is killed before the finish step runs, the launch stays in progress until ReportPortal closes it.
- `complete` compares counts, not test names, and passes when the launch holds at least as many tests as expected, so a rerun that adds results can hide a loss. It needs the tunnel at the end of the run: if the launch cannot be reached, `complete` is `false`.
- Leftover JUnit files from an earlier run in a persistent workspace are counted too and inflate `expected-items`, so clean the report directory before the tests run.
- A pytest collection error is written to the JUnit file as a test case with an `<error>`, but ReportPortal never receives an item for it, so the check counts it as one missing test. The run has already failed in that case.
- A launch log is cut at 32,000 characters, with a note that the job summary has the full text. It is attached only in `import` mode and only when the replay succeeded.
- `RP_API_KEY` is exported to every later step in the job. It only grants write access to the projects the CI user belongs to.

## Troubleshooting

- `ReportPortal reporting off` warning: a required input is empty or the port is invalid. The message names the input.
- `ReportPortal unreachable` warning: the tunnel did not come up. Check that the join token allows this repository and that the job has `id-token: write`.
- `ReportPortal launch not started` warning: the API answered with an error, usually because the CI user is not a Member of the project or the project name is wrong.
- `ReportPortal completeness not checked` warning, and `complete` is `false`: no JUnit test cases were found, a file could not be read or parsed, or `completeness-timeout` is not a finite number of seconds. The warning says which. `junit-paths` is relative to the job's workspace, so a wrong path or a different `working-directory` shows up here with `expected-items` of 0.
- `ReportPortal results incomplete` warning, and `complete` is `false`: the launch holds fewer tests than the JUnit files. Look for a pytest step that ran without the plugin or before the start step, or a tunnel that dropped during the run. The warning gives both counts.
- Launch started but no tests in it: check that a pytest step ran after the start step and that it was not given its own `PYTEST_ADDOPTS`.
