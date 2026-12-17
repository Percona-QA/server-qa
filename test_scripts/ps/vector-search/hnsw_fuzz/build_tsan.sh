#!/bin/bash
# Copyright (c) 2026 Percona LLC
# ThreadSanitizer build of the fuzzer (ASan and TSan cannot be combined). Run it with:  setarch x86_64 -R ./hnsw_fuzz_tsan ...   (TSan fails to map its shadow memory on this kernel otherwise)
S=${PS_SRC:?set PS_SRC to a Percona Server source tree}
g++ -std=c++20 -O1 -g -fno-omit-frame-pointer -fsanitize=thread -fsanitize-coverage=trace-pc -Wall -Wno-unused-function \
    -I$S -I$S/include -I$S/extra/unordered_dense/unordered_dense-4.4.0/include hnsw_fuzz.cpp -o hnsw_fuzz_tsan
