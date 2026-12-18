import { test } from "node:test";
import assert from "node:assert/strict";

import { normalizeSpace } from "./textkit.js";

test("collapses runs and trims", () => {
  assert.equal(normalizeSpace("  Hello \t  World \n"), "Hello World");
});

test("leaves clean text unchanged", () => {
  assert.equal(normalizeSpace("Hello World"), "Hello World");
});
