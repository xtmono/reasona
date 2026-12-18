namespace TextKit;

/// <summary>Small text helpers.</summary>
public static class Text
{
    /// <summary>Collapse every run of whitespace to one space and trim the ends.</summary>
    public static string NormalizeSpace(string text) =>
        string.Join(' ', text.Split((char[]?)null, StringSplitOptions.RemoveEmptyEntries));
}
