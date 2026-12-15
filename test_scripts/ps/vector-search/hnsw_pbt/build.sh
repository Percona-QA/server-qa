#!/bin/bash
# Copyright (c) 2026 Percona LLC
# Standalone build against the server tree's headers (vector-common/hnsw.h); nothing from the server is linked.
S=${PS_SRC:?set PS_SRC to a Percona Server source tree}
g++ -std=c++20 -O2 -DNDEBUG -Wall -Wno-unused-function -I$S -I$S/include -I$S/extra/unordered_dense/unordered_dense-4.4.0/include hnsw_pbt.cpp -o hnsw_pbt
