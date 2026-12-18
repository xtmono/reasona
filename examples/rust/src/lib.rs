//! Small text helpers.

/// Collapse every run of whitespace to one space and trim the ends.
pub fn normalize_space(text: &str) -> String {
    text.split_whitespace().collect::<Vec<_>>().join(" ")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn collapses_runs_and_trims() {
        assert_eq!(normalize_space("  Hello \t  World \n"), "Hello World");
    }

    #[test]
    fn leaves_clean_text_unchanged() {
        assert_eq!(normalize_space("Hello World"), "Hello World");
    }
}
