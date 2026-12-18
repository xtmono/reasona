package textkit

/** Collapse every run of whitespace to one space and trim the ends. */
fun normalizeSpace(text: String): String = text.trim().split(Regex("\\s+")).filter { it.isNotEmpty() }.joinToString(" ")
