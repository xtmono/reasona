defmodule TextKit do
  @moduledoc "Small text helpers."

  @doc "Collapse every run of whitespace to one space and trim the ends."
  def normalize_space(text), do: text |> String.split() |> Enum.join(" ")
end
