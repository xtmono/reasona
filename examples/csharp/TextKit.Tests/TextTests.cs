namespace TextKit.Tests;

public class TextTests
{
    [Fact]
    public void CollapsesRunsAndTrims() =>
        Assert.Equal("Hello World", Text.NormalizeSpace("  Hello \t  World \n"));

    [Fact]
    public void LeavesCleanTextUnchanged() =>
        Assert.Equal("Hello World", Text.NormalizeSpace("Hello World"));
}
