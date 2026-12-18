#pragma once

#include <string>

namespace textkit {

// Collapse every run of whitespace to one space and trim the ends.
std::string normalize_space(const std::string& text);

}  // namespace textkit
