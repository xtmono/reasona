cmake_minimum_required(VERSION 3.20)
project(textkit CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)

add_library(textkit src/textkit.cpp)
target_include_directories(textkit PUBLIC src)
target_compile_options(textkit PRIVATE -Wall -Wextra -Werror)

enable_testing()
add_executable(test_textkit tests/test_textkit.cpp)
target_link_libraries(test_textkit PRIVATE textkit)
add_test(NAME textkit COMMAND test_textkit)
