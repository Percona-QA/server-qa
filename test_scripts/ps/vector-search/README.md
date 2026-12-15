# Vector search test tools (Percona Server for MySQL)

Test tools for the HNSW vector index (`VECTOR` columns, `VECTOR KEY ... TYPE hnsw`). They work at three levels, and each level sees failures the others cannot:

| Tool | Level | What it does |
|---|---|---|
| [`hnsw_pbt`](hnsw_pbt/README.md) | library | Property-based tests of `vector-common/hnsw.h`, with its own data generators and a shrinker that cuts a failing case to a minimal one. |
| [`hnsw_fuzz`](hnsw_fuzz/README.md) | library | Coverage-guided fuzzer of `vector-common/hnsw.h`: random index operations checked against graph invariants. Also holds the cold-start concurrency storm. |
| [`vector_fuzz`](vector_fuzz/README.md) | library | Coverage-guided fuzzer of the vector string and distance functions (`vector_conversion.cc`, `vector_distance.cc`). |
| [`server_fuzz`](server_fuzz/README.md) | server | Coverage-guided fuzzer of the SQL layer around `VECTOR` columns, driving a private server. |

The three library tools build against a Percona Server **source tree** and link nothing from a running server. Each tool's own README has the full list of options.

## Requirements

- **Linux, x86_64, GCC with C++20 support.** Tested on Ubuntu 24.04 with GCC 13.3. The fuzzers use GCC's `-fsanitize-coverage=trace-pc`, so there is no libFuzzer or AFL++ dependency, and Clang is not supported.
- **A Percona Server source tree that contains `vector-common/hnsw.h`.** Tested with a 9.7 tree. `vector_fuzz` also needs a build directory of that tree (it links `libmysys`, `libstrings` and `libmytime`).
- **`server_fuzz` only:** Python 3 with `pymysql` and `numpy` (tested with 3.12; the repository's lint targets 3.9), and a `mysqld` build. For coverage feedback that build must be the instrumented one from `server_fuzz/build_fuzz_server.sh` (cmake and ninja, plus whatever a Percona Server build needs). Any release build works in blind mode, without feedback.

## Quick start

Each block runs from this directory and shows what a healthy result looks like. Set the paths once:

```
export PS_SRC=/path/to/percona-server        # source tree, needed by every build.sh
export PS_BLD=/path/to/percona-server/bld    # a build dir of that tree: vector_fuzz and server_fuzz
export ASAN_OPTIONS=detect_leaks=0:abort_on_error=1
```

**1. `hnsw_pbt`** (about 20 seconds)

```
(cd hnsw_pbt && ./build.sh && ./hnsw_pbt ticket)
```

The first line is `reported table rebuilt in-process: ...`, followed by one row per table size. `0 unreachable` on every row is healthy. A non-zero count lists the unreachable row ids: that is the tool reporting a problem in the tree you built against, not a tool error.

**2. `hnsw_fuzz`** (one minute)

```
(cd hnsw_fuzz && ./build.sh && HF_NO_CORRUPT=1 ./hnsw_fuzz -o out -s seeds -n 60)
```

Healthy ends with `done: N execs, corpus N, 0 crashing inputs, 0 distinct findings`. Keep `HF_NO_CORRUPT=1` for a first run: without it the corruption operations deliberately feed the library damaged nodes and report findings within seconds (see the `hnsw_fuzz` README).

**3. `vector_fuzz`** (about one minute)

```
(cd vector_fuzz && ./build.sh && ./vector_fuzz -T parse -o out -s seeds_parse -n 60)
```

Same closing line as `hnsw_fuzz`. The other targets are `-T format` and `-T distance`, each with its own `seeds_<target>` directory.

**4. `server_fuzz`** (one minute, blind mode on any release build)

```
(cd server_fuzz && ./server_fuzz.py --out /tmp/sf --seconds 60 --build $PS_BLD --client-build $PS_BLD)
```

The run ends with `[w0] done: N execs, queue 0, K finding signatures`, where K counts distinct findings: 0 on a clean tree, and a release build of a tree with known problems may report a few (look in `/tmp/sf/findings/`). In blind mode the queue and edge counts stay at 0 because there is no coverage feedback. If the server does not start with "socket file path is too long", point `ENG_SOCK_DIR` at a short directory such as `/tmp/sfs` (create it first).

## Which tool when

| Question | Tool | Setup |
|---|---|---|
| Can every inserted vector be found again? Where does it break first, and what is the smallest failing case? | `hnsw_pbt` | Source tree only |
| Does the index library survive random operations, failed inserts, corrupted stored nodes, concurrent inserts and cold starts? | `hnsw_fuzz` (and its cold-start storm) | Source tree only |
| Does vector parsing, formatting or `DISTANCE()` misbehave on odd input or on a particular SIMD tier? | `vector_fuzz` | Source tree and build dir |
| Does the server survive odd SQL around `VECTOR` columns, restarts and dump and restore? | `server_fuzz` | A server build; instrumented for coverage feedback |
| Would the fuzzer notice a bug if there were one? | `vector_fuzz/mutate.sh` and `auto_mutants.py` plant bugs and require the fuzzer to find them | Same as `vector_fuzz` |

A sensible order is `hnsw_pbt`, then the two library fuzzers, then `server_fuzz`: each step costs more to set up and covers more of the system.

## Reading the results

- **A finding describes the tree you built against.** The tools report problems in the code under test. For example, `hnsw_pbt` prints unreachable ids on a tree that still has a graph-quality problem and none on a tree that fixed it.
- **Where findings go.** The fuzzers write corpus and findings under the `-o` directory (`corpus/`, `findings/`); `server_fuzz` writes `OUT/findings/<signature>/` with the SQL program that triggered it. Replay one library input with `-R FILE`, or one server program with `--replay FILE`.
- **Already-reported problems.** `server_fuzz --known-file` files matching findings under `OUT/known/` so they do not bury new ones. No list is shipped.
- **Expected noise.** `hnsw_fuzz` without `HF_NO_CORRUPT=1` reports findings by design. A fuzzer that finds a defect also fails the smoke test, so read the log before deciding the tool is broken.

## Smoke test

`./smoke.sh` (with `PS_SRC` and `PS_BLD` set) builds every tool in a scratch copy and runs each one briefly: 19 checks in under 3 minutes, including a negative control that plants a bug and requires `vector_fuzz` to find it. `SMOKE_SERVER=1` adds a 40-second `server_fuzz` run against the `mysqld` in `PS_BLD` (blind mode).

Build outputs (`hnsw_pbt`, `hnsw_fuzz`, `vector_fuzz`, `*.o`, `libcovrt.so`) and campaign directories are git-ignored.

## For contributors: lint

`ruff.toml` in this directory extends the repository settings and relaxes a few style-only rules that the harnesses use on purpose (printf-style formatting, a fuzz loop that must survive any exception from the server under test). Every rule that finds a real defect stays on.

Copyright (c) 2026 Percona LLC

Licensed under the GNU General Public License, version 2 only (GPL-2.0-only);
see the LICENSE file.
