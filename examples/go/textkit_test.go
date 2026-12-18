package textkit

import "testing"

func TestNormalizeSpaceCollapsesRunsAndTrims(t *testing.T) {
	if got := NormalizeSpace("  Hello \t  World \n"); got != "Hello World" {
		t.Fatalf("got %q", got)
	}
}

func TestNormalizeSpaceLeavesCleanTextUnchanged(t *testing.T) {
	if got := NormalizeSpace("Hello World"); got != "Hello World" {
		t.Fatalf("got %q", got)
	}
}
