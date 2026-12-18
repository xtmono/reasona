package textkit;

import static org.junit.jupiter.api.Assertions.assertEquals;

import org.junit.jupiter.api.Test;

class TextKitTest {
    @Test
    void collapsesRunsAndTrims() {
        assertEquals("Hello World", TextKit.normalizeSpace("  Hello \t  World \n"));
    }

    @Test
    void leavesCleanTextUnchanged() {
        assertEquals("Hello World", TextKit.normalizeSpace("Hello World"));
    }
}
