package textkit

import kotlin.test.Test
import kotlin.test.assertEquals

class TextKitTest {
    @Test
    fun collapsesRunsAndTrims() {
        assertEquals("Hello World", normalizeSpace("  Hello \t  World \n"))
    }

    @Test
    fun leavesCleanTextUnchanged() {
        assertEquals("Hello World", normalizeSpace("Hello World"))
    }
}
