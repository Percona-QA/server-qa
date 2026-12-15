# hnsw_fuzz: coverage-guided fuzzer for the HNSW library

Fuzzes `vector-common/hnsw.h` in-process, with GCC only (`-fsanitize-coverage=trace-pc`; no libFuzzer or AFL++).

- **Target.** The input bytes are decoded into index operations: insert, duplicate, line and lattice data, search, streaming search, reload from the persisted state, an insert whose persistor write fails, injected load and neighbour-update faults, concurrent operations. The graph is then checked against invariants. A violated invariant, a failed `assert` (the header is built **without** `NDEBUG`), a sanitizer report, a signal or a hang is a finding.
- **Engine.** GCC calls `__sanitizer_cov_trace_pc()` on every basic block; an edge bitmap decides which mutated inputs join the corpus. One fork per input (isolation, hang timeout, no leaked state). Findings are minimised.

```
export PS_SRC=/path/to/percona-server
./build.sh                       # asserts ON, ASan + UBSan
export ASAN_OPTIONS=detect_leaks=0:abort_on_error=1
HF_NO_CORRUPT=1 ./hnsw_fuzz -o out -s seeds -n 600 -S 1     # hunt for genuine defects
./hnsw_fuzz -o out -s seeds -n 600 -S 1                     # also exercise the corruption operations (see below)
```

Without `HF_NO_CORRUPT=1` a run is expected to report findings within seconds: the corruption operations deliberately feed the library damaged stored nodes.

`seeds/` holds 13 starting inputs (basic, line, lattice, failed insert, duplicates, concurrent, and one per injected fault).

## Options

| Option | Meaning |
|---|---|
| `-o DIR` / `-s DIR` | Output directory (corpus, findings) / seed directory. |
| `-n SECONDS`, `-t SECONDS`, `-S N` | Run time, per-input hang timeout, RNG seed. |
| `-F` | Switch the search-faithfulness oracle off (on by default). |
| `-p` | After every concurrent operation the persisted neighbour lists must equal the in-memory ones. |
| `-r` | Also report the known wrong-answer classes: a stored node unreachable from the entry point over layer-0 edges, and a k-NN search that returns fewer than k rows although k nodes are reachable. Off by default, because the code is known to produce them and they would hide everything else. |
| `-R FILE` | Replay one input with a trace. |
| `-E SECONDS` | Entry-point race stress, no fuzzing: 4 to 12 threads build a tiny graph from nothing, thousands of rounds; the entry point must sit on the highest layer and the persisted entry point must be the in-memory one. |

Environment:

- `HF_NO_CORRUPT=1` leaves out the corrupted-stored-node operations. By default one stored node is served corrupted (a link to itself, a wrong layer, a short or duplicated neighbour list, a NaN or Inf vector, and so on); the structural oracles then trip **by design**, so a bare run reports a finding within seconds. Use `HF_NO_CORRUPT=1` to hunt for genuine defects; keep the default to check that corruption is detected.
- `HF_CRASH_ONLY=1` ends an input quietly when a harness oracle fires; only sanitizer reports, signals, failed asserts and hangs count. Use it with `build_ndebug.sh` (the header compiled without asserts, as in a release server) to ask whether a corrupted node can crash a release build.

## Other builds

- `build_ndebug.sh`: as `build.sh` but with `-DNDEBUG` (`hnsw_fuzz_ndebug`).
- `build_tsan.sh`: ThreadSanitizer (`hnsw_fuzz_tsan`; ASan and TSan cannot be combined). Run it as `setarch x86_64 -R ./hnsw_fuzz_tsan ...`, otherwise TSan may fail to map its shadow memory.

## Cold-start storm

`cold_start_storm.cpp` builds a graph, persists it, reloads it (only the entry point is loaded; every other node is a lazy stub), and has many threads hit it at the same moment.

    ./build_cold.sh                                   # ASan+UBSan and TSan variants
    ./cold_start_storm_asan <mode> <cycles> <rows> <threads> [M]

| Mode | Threads | Must hold |
|---|---|---|
| `readonly` | T search | Every answer is identical to the answer of the fully loaded graph for the same query. |
| `mixed` | T/2 search, T/2 insert | No failed call, sorted answers with valid ids, `validate()` clean afterwards. |
| `fault` | as `mixed` | Plus a one-shot load error armed at a random call: if it fired, some caller saw an error. |

`run_cold.sh` runs the whole matrix (three modes, 8 and 16 threads, several sizes) and writes `cold.out`.

Copyright (c) 2026 Percona LLC
