# quality-tooling

Reusable GitHub Actions for test reporting across nscale repositories. Each action lives in
`.github/actions/<name>/` with its own README.

## Checks

Run `bash scripts/check.sh` before you finish. It runs every action's unit tests and is the
same command the `check` CI job runs.

CI also runs jobs that `check.sh` does not, because they run an action end to end inside
GitHub Actions: every job in `reportportal-action-regression.yml` and
`test-results-report.yml`. Their job names are required check names on `main`, so renaming or
removing one blocks every merge until branch protection is updated first.

## Rules

- Consumers use these actions from `@main` with no version pin, so every merge ships to every
  consuming repository on its next run. Keep inputs and outputs backwards compatible, or say
  in the pull request which callers must change.
- An action whose README says it never fails the job must keep that promise, because callers
  do not guard the step. Report its own errors as warnings.
- The repository is public, so workflow logs are public. Never print a secret, a token or an
  internal log line in a step summary, a warning or a test fixture.
- Change `main` only through a pull request. Branch protection requires it.
- Commit messages use conventional prefixes (`feat(<action>):`, `fix(<action>):`, `ci:`,
  `docs:`) and say what changed.
