# server_fuzz: coverage-guided fuzzing of the SQL layer around VECTOR columns

AFL-style fuzzing with SQL programs instead of byte strings, against a private instrumented server. One worker is one server plus one fuzz loop.

Loop:

1. Take a program from the queue (or generate one) and apply 1 to 3 structural mutations (`sqlgen.py`).
2. Create a fresh database and the fixed setup schema, then run the statements one by one. Some programs use 2 to 3 connections and restart or kill the server (`--mc-rate`).
3. Read the edge bitmap the instrumented server wrote (`covrt.c`). An input that reached an edge nobody reached before joins the queue.
4. Check what the program left behind: crashes and sanitizer reports; `SHOW CREATE TABLE` must re-run; every `VECTOR` value must be valid; `CHECK TABLE`; `information_schema` agrees with `SHOW CREATE`; an indexed vector must be its own nearest neighbour; dump and restore work.

Findings are written to `OUT/findings/<signature>/` with the program that triggered them.

`--known-file FILE` (or `FUZZ_KNOWN_FILE`) is an optional suppression list of problems that are already reported: one `<regular expression><TAB><tag>` per line, `#` for comments. A finding whose signature or detail matches goes to `OUT/known/` instead of `OUT/findings/`, so reported problems do not bury new ones. No list is shipped; remove an entry when its fix lands.

## Setup

Needs Python 3 with `pymysql` and `numpy`, GCC, and what a Percona Server build needs (cmake, ninja, ...).

```
export PS_SRC=/path/to/percona-server
./build_fuzz_server.sh            # builds libcovrt.so, then a debug + ASan + trace-pc server in $PS_SRC/bld_fuzz
                                  # (status in bld_fuzz/BUILD_STATUS)
```

With a non-instrumented build the loop still runs, with no coverage feedback (blind mode).

## Run

```
./server_fuzz.py --out DIR --worker 1 --seconds 600 \
    --build $PS_SRC/bld_fuzz --client-build /path/to/release/build
./run_workers.sh DIR N SECONDS --build ... --client-build ...      # N workers that import each other's queues
```

- `--build` is the instrumented server's build directory (or set `PS_FUZZ_BUILD`).
- `--client-build` is a release build whose `mysql` and `mysqldump` run the dump-and-restore check (or set `PS_CLIENT_BUILD`).
- `--seed-dir DIR` turns every `wN/queue/*.prog` of an earlier run into a mutation seed; `--replay FILE` runs one program once and prints what happens.
- `mtr_seed_extract.py OUTDIR --src <source tree>/mysql-test/t` turns the MySQL test suite into seed programs (only statements that cannot damage a long-lived server are kept).

## Shared helpers

`shape_op_grid.py` and `engine_lib.py` start and stop the private servers (`Srv`, `Eng`); only the process handle the tool itself created is ever signalled. `shape_op_grid.py` is also a tool on its own: a grid of nine data shapes against twelve operations at the SQL level, with an own-vector check in every cell (`--shapes`, `--ops`, `--rows`, `--trials`, `--out`). The `sift` and `minilm` shapes read real embeddings from `$VECTOR_POOLS` (`sift128_rand.vec`, `minilm384.vec`); the other shapes need no data files.

Environment: `SCRATCH` (where private servers keep their data directories; default the system temp directory), `ENG_SOCK_DIR` (put the unix sockets elsewhere, for example when the scratch directory is a FUSE mount), `MARIADB_DIR` (only for MariaDB comparisons).

Copyright (c) 2026 Percona LLC
