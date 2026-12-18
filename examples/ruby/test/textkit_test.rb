require "minitest/autorun"
require "textkit"

class TextKitTest < Minitest::Test
  def test_collapses_runs_and_trims
    assert_equal "Hello World", TextKit.normalize_space("  Hello \t  World \n")
  end

  def test_leaves_clean_text_unchanged
    assert_equal "Hello World", TextKit.normalize_space("Hello World")
  end
end
