// Small text helpers.

/** Collapse every run of whitespace to one space and trim the ends. */
export function normalizeSpace(text) {
  return text.split(/\s+/).filter(Boolean).join(" ");
}
