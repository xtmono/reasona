// Package textkit holds small text helpers.
package textkit

import "strings"

// NormalizeSpace collapses every run of whitespace to one space and trims the ends.
func NormalizeSpace(text string) string {
	return strings.Join(strings.Fields(text), " ")
}
