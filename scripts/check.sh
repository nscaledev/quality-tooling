#!/usr/bin/env bash
# Every action's unit tests. The Stop hook and the `check` CI job both run this file, so a
# Claude session and a pull request pass the same checks. Jobs that run an action end to end
# stay in CI only. Keep it under two minutes: the Stop hook runs it each time Claude stops.
cd "$(dirname "$0")/.." || exit 1

for tool in go uv; do
  command -v "$tool" >/dev/null || { echo "scripts/check.sh needs $tool on PATH" >&2; exit 1; }
done

logs=$(mktemp -d)
failed=()
n=0

step() {
  local name=$1 log="$logs/$((n += 1)).log"
  shift
  if "$@" >"$log" 2>&1; then
    echo "ok      $name"
  else
    echo "FAILED  $name"
    failed+=("$name|$log")
  fi
}

for mod in $(find .github/actions -name go.mod -exec dirname {} \; | sort); do
  step "go test $mod" go -C "$mod" test ./...
done

# pytest also runs the unittest suites, so one runner covers every Python action.
for tests in $(find .github/actions -path '*/tests/test_*.py' -exec dirname {} \; | sort -u); do
  step "pytest $tests" uv run --no-project --python 3.13 \
    --with pytest==9.2.0 --with pyyaml==6.0.5 pytest -q "$tests"
done

[ ${#failed[@]} -eq 0 ] && { echo "All checks passed"; exit 0; }

# The Stop hook shows Claude only the end of this output, so the failure detail goes last.
for entry in "${failed[@]}"; do
  echo
  echo "---- ${entry%%|*} (last 30 lines)"
  tail -n 30 "${entry#*|}"
done
echo
echo "Failed:"
for entry in "${failed[@]}"; do echo "  ${entry%%|*}"; done
exit 1
