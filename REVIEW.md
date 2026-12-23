# Review instructions

Failure in this repository means a merge to `main` breaks a consuming repository's CI or
nightly run, or puts a secret or an internal log line into a public log, Slack or Linear.
Consumers use `@main`, so either one ships on the next run. That is always Important.

- A claim about behaviour needs a file and a line as evidence.
- If a bug is part of a pattern, say so, so every case gets fixed.
- A change to `scripts/check.sh`, `.github/workflows/`, `.claude/` or an acceptance test is
  Important unless the pull request says why. Check that it does not weaken what passes.
- Renaming or removing a job in `reportportal-action-regression.yml` or
  `test-results-report.yml` is Important: its name is a required check on `main`.
- When an action's inputs or outputs change, check its README inputs and outputs and usage
  examples, and say which callers might break.
- When an action's README says it never fails the job, check that new error paths warn and
  do not exit non-zero.
- Skip lockfiles, generated code, and anything `scripts/check.sh` already checks.
- Style and naming are a Nit. Report five of those at most.
