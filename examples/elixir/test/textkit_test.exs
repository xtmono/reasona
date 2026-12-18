defmodule TextKitTest do
  use ExUnit.Case, async: true

  test "collapses runs and trims" do
    assert TextKit.normalize_space("  Hello \t  World \n") == "Hello World"
  end

  test "leaves clean text unchanged" do
    assert TextKit.normalize_space("Hello World") == "Hello World"
  end
end
