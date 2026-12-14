package main

import (
	"os"
	"path/filepath"
	"testing"
)

// A produced analysis is saved verbatim so the ReportPortal import can attach the same text the
// step summary shows, and its path is exposed as ai-analysis-path.
func TestWriteAIAnalysisFileSavesTheStepSummaryAndExposesItsPath(t *testing.T) {
	dir := t.TempDir()
	path := writeAIAnalysisFile(dir, &AIAnalysis{StepSummary: "## Test Failure Analysis\n\nTimeouts in compute.", SlackSummary: "slack only"})
	if path == "" || filepath.Dir(path) != dir {
		t.Fatalf("path = %q, want a file in %s", path, dir)
	}
	if got, err := os.ReadFile(path); err != nil || string(got) != "## Test Failure Analysis\n\nTimeouts in compute.\n" {
		t.Fatalf("file = %q, err = %v", got, err)
	}

	outputPath := filepath.Join(dir, "github-output")
	if err := writeAIAnalysisOutputs(outputPath, path); err != nil {
		t.Fatal(err)
	}
	if got, err := os.ReadFile(outputPath); err != nil || string(got) != "ai-analysis-path="+path+"\n" {
		t.Fatalf("GITHUB_OUTPUT = %q, err = %v", got, err)
	}
}

// No analysis (disabled, failed, timed out) or a blank one writes no file and leaves the output
// empty, so a later step attaches nothing.
func TestWriteAIAnalysisFileWritesNothingWithoutAnAnalysis(t *testing.T) {
	for name, analysis := range map[string]*AIAnalysis{
		"nil":   nil,
		"empty": {},
		"blank": {StepSummary: " \n\t", SlackSummary: "slack only"},
	} {
		t.Run(name, func(t *testing.T) {
			dir := t.TempDir()
			if path := writeAIAnalysisFile(dir, analysis); path != "" {
				t.Fatalf("path = %q, want empty", path)
			}
			if entries, _ := os.ReadDir(dir); len(entries) != 0 {
				t.Fatalf("wrote %d files, want none", len(entries))
			}
		})
	}
}

// The analysis is optional: a directory that cannot take the file yields an empty path, not an error.
func TestWriteAIAnalysisFileReturnsEmptyWhenItCannotWrite(t *testing.T) {
	missing := filepath.Join(t.TempDir(), "missing")
	if path := writeAIAnalysisFile(missing, &AIAnalysis{StepSummary: "## Test Failure Analysis"}); path != "" {
		t.Fatalf("path = %q, want empty", path)
	}
}
