package main

import (
	"context"
	"os"
	"path/filepath"
	"regexp"
	"strings"
	"testing"
)

// The ReportPortal action's tests replay testdata/spool-golden-junit.xml against the golden spool, so
// the two languages agree on the join key and the ai fields. Regenerate with UPDATE_GOLDEN=1 go test.
const goldenSpoolPath = "testdata/spool-golden.ndjson"

const goldenAIAnalysis = `## Test Failure Analysis

### Patterns
| Category | What failed | Why it failed | Likely reason | Impact | Next check |
| --- | --- | --- | --- | ---: | --- |
| infra/external | test_file_storage_cleanup | DELETE /file-storage returned 404 | File storage cleanup raced after network deletion | 1 failed | Check file-storage cleanup ordering. |
| product/quota | test_gateway_quota | POST /quota returned 429 | Gateway quota exhausted by an earlier suite | 1 failed | Check the gateway quota for the test org. |`

func TestTestHistorySpoolMatchesTheGoldenFile(t *testing.T) {
	t.Parallel()
	resultsPath := "testdata/spool-golden-junit.xml"
	current, err := readAndParse(resultsPath, formatJUnit)
	if err != nil {
		t.Fatal(err)
	}
	spoolPath := filepath.Join(t.TempDir(), "events.ndjson")
	publishTestHistoryWithAI(context.Background(), Config{
		TestResultsPath:        resultsPath,
		Format:                 formatJUnit,
		PublishTestHistory:     true,
		TestHistoryPublishMode: "otlp", // no endpoint: the spool is written, nothing is posted
		TestHistoryOutputPath:  spoolPath,
		TestHistoryRepo:        "nscaledev/golden",
		TestHistorySuite:       "golden",
		TestHistoryFramework:   "pytest",
		TestHistoryEnv:         "test",
		TestHistoryRunID:       "1001",
		TestHistoryRunAttempt:  1,
	}, current, &AIAnalysis{StepSummary: goldenAIAnalysis})

	got := withoutStartedAt(t, readPlainTestFile(t, spoolPath))
	if os.Getenv("UPDATE_GOLDEN") != "" {
		if err := os.WriteFile(goldenSpoolPath, []byte(got), 0o600); err != nil {
			t.Fatal(err)
		}
	}
	want := readPlainTestFile(t, goldenSpoolPath)
	if got != want {
		t.Fatalf("spool differs from %s\n got: %s\nwant: %s", goldenSpoolPath, got, want)
	}
}

// startedAtField is the only spool field that depends on the clock. It is blanked; every other byte,
// junit and ai included, is compared as written.
var startedAtField = regexp.MustCompile(`"started_at":"[^"]*"`)

func withoutStartedAt(t *testing.T, spool string) string {
	t.Helper()
	if count := len(startedAtField.FindAllString(spool, -1)); count != strings.Count(spool, "\n") {
		t.Fatalf("expected one started_at per spool line, found %d:\n%s", count, spool)
	}
	return startedAtField.ReplaceAllString(spool, `"started_at":""`)
}
