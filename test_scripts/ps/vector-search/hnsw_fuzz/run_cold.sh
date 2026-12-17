#!/bin/bash
# Copyright (c) 2026 Percona LLC
# cold-start storms: ASan/UBSan/asserts and TSan, three modes, 8 and 16 threads, several row counts and M
cd "$(dirname "$0")"
export ASAN_OPTIONS=detect_leaks=0:abort_on_error=1 UBSAN_OPTIONS=print_stacktrace=1 TSAN_OPTIONS="exitcode=66:report_signal_unsafe=0:second_deadlock_stack=0"
: > cold.out
run() { echo "== $*" >> cold.out; timeout 1500 "$@" >> cold.out 2>&1 || echo "FAILED (exit $?): $*" >> cold.out; }
for m in readonly mixed fault; do
  run ./cold_start_storm_asan $m 300 1500 8
  run ./cold_start_storm_asan $m 200 3000 16 8
  run setarch x86_64 -R ./cold_start_storm_tsan $m 100 1500 8
done
echo ALL_DONE >> cold.out
