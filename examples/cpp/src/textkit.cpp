#include "textkit.h"

#include <sstream>

namespace textkit {

std::string normalize_space(const std::string& text) {
    std::istringstream in(text);
    std::string word;
    std::string out;
    while (in >> word) {
        if (!out.empty()) {
            out += ' ';
        }
        out += word;
    }
    return out;
}

}  // namespace textkit
