import Testing
@testable import TextKit

@Test func collapsesRunsAndTrims() {
    #expect(normalizeSpace("  Hello \t  World \n") == "Hello World")
}

@Test func leavesCleanTextUnchanged() {
    #expect(normalizeSpace("Hello World") == "Hello World")
}
