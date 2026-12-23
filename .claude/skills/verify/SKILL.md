---
description: Run a changed action's real entry point offline, with fixtures and a local listener, and show the output. Use after changing anything in .github/actions, before committing.
---

# Verify a changed action

Unit tests are not enough: run the action the way a workflow does, then give it one input that
must fail. Do this for each action you changed, and show the output of both runs.

Use fake values only. Never point these commands at a real Slack, Linear, ReportPortal or
GitHub endpoint. Run everything from the repository root in bash. You need Go, `python3` and `uv`.

## Set up

```bash
export OUT=$(mktemp -d) FIX="$PWD/.github/actions/test-results-report/testdata"
export GITHUB_OUTPUT=$OUT/output GITHUB_ENV=$OUT/env GITHUB_STEP_SUMMARY=$OUT/summary.md RUNNER_TEMP=$OUT
touch "$GITHUB_OUTPUT" "$GITHUB_ENV" "$GITHUB_STEP_SUMMARY"
python3 .claude/skills/verify/listener.py 18889 > "$OUT/ok.log" &
python3 .claude/skills/verify/listener.py 18890 500 > "$OUT/500.log" &
```

Port 18889 answers 200 and port 18890 answers 500. Each log shows the requests that arrived.
When you finish, run `kill $(jobs -p)`.

## test-results-report

```bash
(cd .github/actions/test-results-report && INPUT_TEST_RESULTS_PATH=$FIX/current-junit.xml \
  INPUT_PUBLISH_TEST_HISTORY=false INPUT_SEND_SLACK=true INPUT_FAIL_ON_SLACK_ERROR=true \
  INPUT_SLACK_WEBHOOK_URL=http://127.0.0.1:18889/services/x go run .)
cat "$GITHUB_STEP_SUMMARY"; tail -1 "$OUT/ok.log"
```

Must fail: the same command with port 18890 exits non-zero.

AI analysis and Grafana need real services. Their tests fake `npx` and the Grafana MCP server
(`ai_status_test.go`, `grafana_test.go`); extend those when you change that code.

## slack-test-notifications

```bash
(cd .github/actions/slack-test-notifications && SLACK_WEBHOOK_URL=http://127.0.0.1:18889/services/x \
  ENVIRONMENT=dev go run slack-notify.go "$FIX/ginkgo-results.json" https://example.com/run)
tail -1 "$OUT/ok.log"
```

Must fail: the same command with port 18890 exits non-zero.

## linear-test-failures

The Linear address is fixed in the code, so a closed proxy port keeps the run offline. This
shows parsing, the failure limit and the never-fail promise. It does not show a created issue.

```bash
(cd .github/actions/linear-test-failures && HTTPS_PROXY=http://127.0.0.1:9 LINEAR_API_KEY=lin_api_fake \
  LINEAR_TEAM_ID=00000000-0000-0000-0000-000000000000 \
  go run linear-issue-creator.go "$FIX/ginkgo-results.json" https://example.com/run dev); echo "exit $?"
```

Must warn, not fail: with `LINEAR_API_KEY=wrong` it prints `Configuration error` and exits 0.

## uni-find-staging-constellation

```bash
(cd .github/actions/uni-find-staging-constellation && GITHUB_API_URL=http://127.0.0.1:18889 \
  GH_TOKEN=fake SERVICE=uni-region go run .)
cat "$GITHUB_OUTPUT"
```

The output is `tag=v1.16.4`. Must fail: without `SERVICE` it exits non-zero.

## coverage-report

```bash
python3 .github/actions/coverage-report/coverage_report.py report \
  --xml=.github/actions/coverage-report/tests/fixtures/cobertura.xml --output="$OUT/coverage.md" \
  --title=Coverage --marker='<!-- verify -->' --head-sha=abc --run-url=https://example.com/run
cat "$OUT/coverage.md"
```

Must warn, not fail: `--xml=missing.xml` prints a warning and exits 0. The steps in `action.yml`
run only in CI (`coverage-report.yml`).

## reportportal

```bash
ENDPOINT=http://127.0.0.1:18889 INPUT_PROJECT=p INPUT_LAUNCH=l INPUT_API_KEY=fake INPUT_INSTALL_PLUGIN=false \
  REPOSITORY_NAME=r BRANCH_NAME=b COMMIT_SHA=abc python3 .github/actions/reportportal/scripts/reportportal.py start
tail -1 "$OUT/ok.log"
```

Must warn, not fail: with port 18890 it prints a `::warning` with `HTTP 500` and exits 0. The
tunnel runs only in CI (`reportportal-action-regression.yml`).

## If you changed an `action.yml`

These commands skip the YAML. Run `actionlint` on any workflow you changed, and say in the pull
request which CI job runs the changed step. If no job does, say that too.
