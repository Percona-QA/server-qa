#!/bin/bash
# Copyright (c) 2026 Percona LLC
# GCC only. Asserts stay ON (no NDEBUG): hnsw.h's own assert()s and validate() are part of the oracle.
S=${PS_SRC:?set PS_SRC to a Percona Server source tree}
g++ -std=c++20 -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -fno-sanitize-recover=undefined \
    -fsanitize-coverage=trace-pc -DNDEBUG -Wall -Wno-unused-function \
    -I$S -I$S/include -I$S/extra/unordered_dense/unordered_dense-4.4.0/include hnsw_fuzz.cpp -o hnsw_fuzz_ndebug
