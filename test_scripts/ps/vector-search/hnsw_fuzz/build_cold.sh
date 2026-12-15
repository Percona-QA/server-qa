#!/bin/bash
# Copyright (c) 2026 Percona LLC
# Cold-start storm builds: asserts ON; ASan+UBSan and TSan variants (TSan: run with  setarch x86_64 -R ./cold_start_storm_tsan ...)
S=${PS_SRC:?set PS_SRC to a Percona Server source tree}
INC="-I$S -I$S/include -I$S/extra/unordered_dense/unordered_dense-4.4.0/include"
g++ -std=c++20 -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -fno-sanitize-recover=undefined -pthread -w $INC cold_start_storm.cpp -o cold_start_storm_asan &
p1=$!
g++ -std=c++20 -O1 -g -fno-omit-frame-pointer -fsanitize=thread -pthread -w $INC cold_start_storm.cpp -o cold_start_storm_tsan &
p2=$!
rc=0
for p in $p1 $p2; do wait "$p" || rc=1; done
exit $rc
