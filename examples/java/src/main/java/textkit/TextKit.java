package textkit;

/** Small text helpers. */
public final class TextKit {
    private TextKit() {
    }

    /** Collapse every run of whitespace to one space and trim the ends. */
    public static String normalizeSpace(String text) {
        return String.join(" ", text.trim().split("\\s+")).trim();
    }
}
