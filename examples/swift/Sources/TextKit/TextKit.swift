/// Collapse every run of whitespace to one space and trim the ends.
public func normalizeSpace(_ text: String) -> String {
    text.split(whereSeparator: { $0.isWhitespace }).joined(separator: " ")
}
