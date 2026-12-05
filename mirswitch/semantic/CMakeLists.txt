# mirswitch/semantic: the semantic adaptor's core (NSDI '26 MirSwitch §3.3, App. A), plain
# C++ (C++14-clean, as libsaivs needs) with no SAI or VPP headers. This file is the standalone GoogleTest build only:
# build/sonic/test-semantic.sh runs it in the sonic-slave-trixie image (cmake, g++ and
# GoogleTest from there). The sources themselves are compiled into libsaivs by
# build/sonic/build-mir.sh (copied into src/sonic-sairedis/vslib/vpp).
cmake_minimum_required(VERSION 3.16)
project(mirsw_semantic LANGUAGES CXX)

set(CMAKE_CXX_STANDARD 17)
set(CMAKE_CXX_STANDARD_REQUIRED ON)
set(CMAKE_CXX_EXTENSIONS OFF)

find_package(GTest REQUIRED)
find_package(Threads REQUIRED)  # MirswPortScan.cpp: mirsw::Ticker
enable_testing()
include(GoogleTest)

# The library gets the strict warnings of sairedis's vslib (CXXFLAGS_COMMON, -Werror), and is
# compiled a second time as vslib does it (-std=c++14 -O2), so what builds here also builds
# in libsaivs.
set(MIRSW_STRICT_FLAGS
    -Wall -Wextra -Werror -Wcast-align=strict -Wcast-qual -Wconversion -Wdisabled-optimization
    -Wfloat-equal -Wformat=2 -Wformat-nonliteral -Wformat-security -Winit-self
    -Wmissing-field-initializers -Wmissing-format-attribute -Wmissing-include-dirs
    -Wpointer-arith -Wredundant-decls -Wshadow -Wstrict-aliasing=3 -Wswitch -Wunreachable-code
    -Wunused -Wvariadic-macros -Wwrite-strings -Wno-unused-parameter -Wformat-y2k
    -Wmissing-noreturn -Wpacked -Wstack-protector)

file(GLOB MIRSW_SOURCES CONFIGURE_DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/*.cpp)
file(GLOB MIRSW_TESTS CONFIGURE_DEPENDS ${CMAKE_CURRENT_SOURCE_DIR}/tests/*.cpp)

add_executable(semantic_tests ${MIRSW_TESTS})
target_compile_options(semantic_tests PRIVATE -Wall -Wextra -Werror)
target_link_libraries(semantic_tests PRIVATE GTest::gtest_main)

if(MIRSW_SOURCES)
    add_library(mirsw_semantic STATIC ${MIRSW_SOURCES})
    target_include_directories(mirsw_semantic PUBLIC ${CMAKE_CURRENT_SOURCE_DIR})
    target_link_libraries(mirsw_semantic PUBLIC Threads::Threads)
    target_compile_options(mirsw_semantic PRIVATE ${MIRSW_STRICT_FLAGS})
    target_link_libraries(semantic_tests PRIVATE mirsw_semantic)

    add_library(mirsw_semantic_cxx14 OBJECT ${MIRSW_SOURCES})
    set_target_properties(mirsw_semantic_cxx14 PROPERTIES CXX_STANDARD 14)
    target_compile_options(mirsw_semantic_cxx14 PRIVATE -ansi -std=c++14 -O2 ${MIRSW_STRICT_FLAGS})
endif()

gtest_discover_tests(semantic_tests)
