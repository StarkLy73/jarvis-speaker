cmake_minimum_required(VERSION 3.16)
project(stage1_capture LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(Threads REQUIRED)
find_package(PkgConfig REQUIRED)
pkg_check_modules(ALSA REQUIRED IMPORTED_TARGET alsa)

add_executable(stage1_capture src/main.cpp)
target_include_directories(stage1_capture PRIVATE include)
target_link_libraries(stage1_capture PRIVATE PkgConfig::ALSA Threads::Threads atomic)
target_compile_options(stage1_capture PRIVATE -Wall -Wextra -Wpedantic -Wconversion -Wshadow)
