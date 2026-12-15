# Vector search test tools (Percona Server for MySQL)

Test tools for the HNSW vector index (`VECTOR` columns, `VECTOR KEY ... TYPE hnsw`). They work at three levels, and each level sees failures the others cannot:

| Tool | Level | What it does |
|---|---|---|
| [`hnsw_pbt`](hnsw_pbt/README.md) | library | Property-based tests of `vector-common/hnsw.h`, with its own data generators and a shrinker that cuts a failing case to a minimal one. |
| [`hnsw_fuzz`](hnsw_fuzz/README.md) | library | Coverage-guided fuzzer of `vector-common/hnsw.h`: random index operations checked against graph invariants. Also holds the cold-start concurrency storm. |
| [`vector_fuzz`](vector_fuzz/README.md) | library | Coverage-guided fuzzer of the vector string and distance functions (`vector_conversion.cc`, `vector_distance.cc`). |
| [`server_fuzz`](server_fuzz/README.md) | server | Coverage-guided fuzzer of the SQL layer around `VECTOR` columns, driving an instrumented debug+ASan server. |

The three library tools build against a Percona Server **source tree** and link nothing from a running server. Point them at one with:

```
export PS_SRC=/path/to/percona-server        # needed by every build.sh
export PS_BLD=/path/to/percona-server/bld    # vector_fuzz only: a build dir with libmysys, libstrings, libmytime
```

They need GCC (no libFuzzer or AFL++). `server_fuzz` needs Python 3 with `pymysql` and `numpy`, plus a server built by its own `build_fuzz_server.sh`.

Build outputs (`hnsw_pbt`, `hnsw_fuzz`, `vector_fuzz`, `*.o`, `libcovrt.so`) and campaign directories are git-ignored.

## Smoke test

`./smoke.sh` (with `PS_SRC` and `PS_BLD` set) builds every tool in a scratch copy and runs each one briefly: 19 checks in under 3 minutes, including a negative control that plants a bug and requires `vector_fuzz` to find it. `SMOKE_SERVER=1` adds a 40-second `server_fuzz` run against the `mysqld` in `PS_BLD` (blind mode, no coverage feedback). A fuzzer that finds a defect in the tree under test also fails the smoke test, so read the printed log before assuming the tool is broken.

## Lint

`ruff.toml` in this directory extends the repository settings and relaxes a few style-only rules that the harnesses use on purpose (printf-style formatting, a fuzz loop that must survive any exception from the server under test). Every rule that finds a real defect stays on.
