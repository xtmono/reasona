# Small text helpers.
module TextKit
  module_function

  # Collapse every run of whitespace to one space and trim the ends.
  def normalize_space(text)
    text.split.join(" ")
  end
end
