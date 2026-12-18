#include <cstdlib>
#include <iostream>

#include "textkit.h"

namespace {

int failures = 0;

void expect_eq(const std::string& got, const std::string& want, const char* name) {
    if (got != want) {
        std::cerr << name << ": got \"" << got << "\", want \"" << want << "\"\n";
        ++failures;
    }
}

}  // namespace

int main() {
    expect_eq(textkit::normalize_space("  Hello \t  World \n"), "Hello World", "collapses runs and trims");
    expect_eq(textkit::normalize_space("Hello World"), "Hello World", "leaves clean text unchanged");
    return failures == 0 ? EXIT_SUCCESS : EXIT_FAILURE;
}
