#!/bin/bash
# Copyright (c) 2026 Percona LLC
# Smoke test for the vector-search tools: build each one in a scratch copy and run it briefly.
# Takes a few minutes, mostly compiling. Leaves the checkout untouched.
#
#   export PS_SRC=/path/to/percona-server        # source tree (headers and vector-common sources)
#   export PS_BLD=/path/to/percona-server/bld    # a build dir of that tree (libmysys, libstrings, libmytime)
#   ./smoke.sh
#
# SMOKE_SERVER=1   also run server_fuzz for 40 s against the mysqld in $PS_BLD (blind mode: no coverage feedback).
#                  Needs python3 with pymysql and numpy.
# KEEP_SMOKE=1     keep the scratch directory (its path is printed) instead of deleting it.
#
# A tool passes when it exits 0 and prints the expected result line. A fuzzer that finds a defect in the tree under
# test also fails here, so a failure is either a broken tool or a real finding: look at the printed log.
set -u

: "${PS_SRC:?set PS_SRC to a Percona Server source tree}"
: "${PS_BLD:?set PS_BLD to a build directory of that tree}"
HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
W=$(mktemp -d "${TMPDIR:-/tmp}/vector-search-smoke.XXXXXX")
cleanup() { if [ -z "${KEEP_SMOKE:-}" ]; then rm -rf "$W"; else echo "scratch directory kept: $W"; fi; }
trap cleanup EXIT
cp -r "$HERE/." "$W/"
export ASAN_OPTIONS=detect_leaks=0:abort_on_error=1 UBSAN_OPTIONS=print_stacktrace=1

failed=0

# check NAME PATTERN DIR CMD...: run CMD in DIR; pass when it exits 0 and its output matches PATTERN
check() {
  local name=$1 pattern=$2 dir=$3 log out rc
  shift 3
  log="$W/log.$(echo "$name" | tr -c 'A-Za-z0-9\n' '_')"
  out=$(cd "$dir" && "$@" 2>&1)
  rc=$?
  printf '%s\n' "$out" >"$log"
  if [ "$rc" -eq 0 ] && printf '%s\n' "$out" | grep -Eq "$pattern"; then
    printf 'PASS  %s\n' "$name"
  else
    printf 'FAIL  %s (exit %s, expected /%s/)\n' "$name" "$rc" "$pattern"
    printf '%s\n' "$out" | tail -5 | sed 's/^/      /'
    failed=$((failed + 1))
  fi
}

echo "== build (in parallel)"
build() { # build NAME DIR CMD...
  local name=$1 dir=$2
  shift 2
  (cd "$dir" && "$@" >"$W/build.$name.log" 2>&1) || { echo "FAIL  build $name (see $W/build.$name.log)"; return 1; }
  echo "PASS  build $name"
}
build hnsw_pbt "$W/hnsw_pbt" bash build.sh &
p1=$!
build hnsw_fuzz "$W/hnsw_fuzz" bash build.sh &
p2=$!
build cold_start_storm "$W/hnsw_fuzz" bash build_cold.sh &
p3=$!
build vector_fuzz "$W/vector_fuzz" bash build.sh &
p4=$!
for p in $p1 $p2 $p3 $p4; do wait "$p" || failed=$((failed + 1)); done
[ "$failed" -eq 0 ] || { echo "build failed: $failed"; KEEP_SMOKE=1; exit 1; }

echo "== run"
check "hnsw_pbt ticket" 'reported table rebuilt' "$W/hnsw_pbt" ./hnsw_pbt ticket
HF_NO_CORRUPT=1 check "hnsw_fuzz 10 s" '0 crashing inputs, 0 distinct findings' "$W/hnsw_fuzz" \
  ./hnsw_fuzz -o out -s seeds -n 10 -S 1
check "cold_start_storm readonly" 'no violation' "$W/hnsw_fuzz" ./cold_start_storm_asan readonly 3 500 4
for t in parse format distance; do
  check "vector_fuzz $t 8 s" '0 crashing inputs, 0 distinct findings' "$W/vector_fuzz" \
    ./vector_fuzz -T "$t" -o "out_$t" -s "seeds_$t" -n 8
done
# negative control: a planted bug (a halved reduction loop) must be found
SECS=30 check "vector_fuzz finds a planted bug" 'NEW FINDING' "$W/vector_fuzz" \
  ./mutate.sh d1 vector_distance.cc 's/for (uint32_t w = W \/ 2;/for (uint32_t w = W \/ 4;/' distance

echo "== python helpers"
for f in "$W"/server_fuzz/*.py "$W"/vector_fuzz/*.py; do
  check "compile $(basename "$f")" '.*' "$W" python3 -m py_compile "$f"
done
check "server_fuzz.py --help" 'usage:' "$W/server_fuzz" python3 server_fuzz.py --help
check "mtr_seed_extract.py --help" 'usage:' "$W/server_fuzz" python3 mtr_seed_extract.py --help

if [ -n "${SMOKE_SERVER:-}" ]; then
  echo "== server_fuzz (blind mode, 40 s)"
  sock=$(mktemp -d /tmp/vss.XXXXXX) # unix socket paths are limited to 107 bytes: keep this short
  ENG_SOCK_DIR=$sock SCRATCH="$W/scratch" check "server_fuzz 40 s" '\] done: ' "$W/server_fuzz" \
    python3 server_fuzz.py --out "$W/sf_out" --worker 1 --seconds 40 --build "$PS_BLD" --client-build "$PS_BLD"
  rm -rf "$sock"
fi

echo
if [ "$failed" -eq 0 ]; then
  echo "all smoke checks passed"
else
  echo "$failed smoke check(s) failed; logs are in $W/log.*"
  KEEP_SMOKE=1
  exit 1
fi
