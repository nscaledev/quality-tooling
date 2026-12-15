package main

import (
	"context"
	"encoding/json"
	"io"
	"net/http"
	"net/http/httptest"
	"os"
	"path/filepath"
	"strings"
	"testing"
	"time"
)

// The failing testcase has a classname and a name with spaces and brackets; the passing one has no
// classname attribute, which the join key must carry as "" rather than the parser's suite fallback.
const aiSpoolResultsXML = `<testsuite name="unit">` +
	`<testcase classname="pkg.mod" name="fails[a b]" time="0.25"><failure message="POST /storage returned 404">cleanup raced</failure></testcase>` +
	`<testcase name="passes" time="0.1"/>` +
	`</testsuite>`

// publishWithSpool runs test-history publishing to a stand-in OTLP collector and returns the spool
// lines and the OTLP log records, in event order.
func publishWithSpool(t *testing.T, aiAnalysis *AIAnalysis) ([]map[string]any, []map[string]string) {
	t.Helper()
	dir := t.TempDir()
	resultsPath := filepath.Join(dir, "results.xml")
	spoolPath := filepath.Join(dir, ".test-history", "events.ndjson")
	if err := os.WriteFile(resultsPath, []byte(aiSpoolResultsXML), 0o600); err != nil {
		t.Fatal(err)
	}
	current, err := readAndParse(resultsPath, formatJUnit)
	if err != nil {
		t.Fatal(err)
	}
	var otlpBody []byte
	server := httptest.NewServer(http.HandlerFunc(func(writer http.ResponseWriter, request *http.Request) {
		otlpBody, _ = io.ReadAll(request.Body)
		writer.WriteHeader(http.StatusAccepted)
	}))
	defer server.Close()

	result := publishTestHistoryWithAI(context.Background(), Config{
		TestResultsPath:         resultsPath,
		Format:                  formatJUnit,
		PublishTestHistory:      true,
		TestHistoryPublishMode:  "otlp",
		TestHistoryOTLPEndpoint: server.URL + "/v1/logs",
		TestHistoryOutputPath:   spoolPath,
		TestHistoryRunID:        "run-1",
		TestHistoryTimeout:      2 * time.Second,
	}, current, aiAnalysis)
	if !result.Posted || result.EventCount != 2 {
		t.Fatalf("publish result = %+v", result)
	}

	var spool []map[string]any
	for _, line := range strings.Split(strings.TrimSpace(readPlainTestFile(t, spoolPath)), "\n") {
		var event map[string]any
		if err := json.Unmarshal([]byte(line), &event); err != nil {
			t.Fatalf("spool line %q: %v", line, err)
		}
		spool = append(spool, event)
	}
	var payload map[string]any
	if err := json.Unmarshal(otlpBody, &payload); err != nil {
		t.Fatalf("decode OTLP body: %v", err)
	}
	var records []map[string]string
	for _, record := range otlpLogRecordsFromPayload(t, payload) {
		records = append(records, otlpAttributeMap(t, record.(map[string]any)["attributes"]))
	}
	if len(spool) != 2 || len(records) != 2 {
		t.Fatalf("spool lines = %d, OTLP records = %d, want 2 each", len(spool), len(records))
	}
	return spool, records
}

// otlpAI collects a record's test.history.ai.* attributes under their spool field names.
func otlpAI(attributes map[string]string) map[string]any {
	ai := map[string]any{}
	for key, value := range attributes {
		if field, found := strings.CutPrefix(key, "test.history.ai."); found {
			ai[field] = value
		}
	}
	return ai
}

func TestTestHistorySpoolCarriesTheSameAIAnnotationAsOTLPOnlyOnTheAnnotatedFailure(t *testing.T) {
	t.Parallel()
	longReason := strings.Repeat("cleanup raced after network deletion ", 12) // over the 300-character limit
	spool, records := publishWithSpool(t, &AIAnalysis{StepSummary: `## Test Failure Analysis

### Patterns
| Category | What failed | Why it failed | Likely reason | Impact | Next check |
| --- | --- | --- | --- | ---: | --- |
| infra/external | File storage cleanup | Delete returned 404 | ` + longReason + ` | 1 failed | Check file-storage cleanup. |`})

	failedAI, ok := spool[0]["ai"].(map[string]any)
	if !ok {
		t.Fatalf("failed event has no ai object: %+v", spool[0])
	}
	if want := otlpAI(records[0]); len(want) != 6 || !jsonEqual(failedAI, want) {
		t.Fatalf("spool ai = %+v, OTLP ai = %+v", failedAI, want)
	}
	if reason := failedAI["likely_reason"].(string); len(reason) != 300 || !strings.HasSuffix(reason, "...") {
		t.Fatalf("likely_reason not truncated as in OTLP: %d chars", len(reason))
	}
	if failedAI["match_strategy"] != "single_pattern" {
		t.Fatalf("match_strategy = %v", failedAI["match_strategy"])
	}
	if _, found := spool[1]["ai"]; found {
		t.Fatalf("passed event has ai: %+v", spool[1])
	}
	if ai := otlpAI(records[1]); len(ai) != 0 {
		t.Fatalf("passed OTLP record has ai attributes: %+v", ai)
	}
}

func TestTestHistorySpoolHasNoAIWhenTheAnalysisIsOff(t *testing.T) {
	t.Parallel()
	spool, _ := publishWithSpool(t, nil)
	for _, event := range spool {
		if _, found := event["ai"]; found {
			t.Fatalf("event has ai without an analysis: %+v", event)
		}
	}
}

// The join key is the testcase's raw attributes, which the ReportPortal import reads as
// (classname or "", name or ""): no suite fallback, no trimming.
func TestTestHistorySpoolJUnitKeyIsTheRawTestcaseAttributes(t *testing.T) {
	t.Parallel()
	spool, _ := publishWithSpool(t, nil)
	for index, want := range []map[string]any{
		{"classname": "pkg.mod", "name": "fails[a b]"},
		{"classname": "", "name": "passes"},
	} {
		if got := spool[index]["junit"]; !jsonEqual(got, want) {
			t.Fatalf("event %d junit = %+v, want %+v", index, got, want)
		}
	}
}

func jsonEqual(a, b any) bool {
	left, errLeft := json.Marshal(a)
	right, errRight := json.Marshal(b)
	return errLeft == nil && errRight == nil && string(left) == string(right)
}
