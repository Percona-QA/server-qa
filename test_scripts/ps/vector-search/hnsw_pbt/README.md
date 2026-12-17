# hnsw_pbt: property-based tests of the HNSW library

Tests `vector-common/hnsw.h` directly, with no server. The style follows property-based testing engines such as [Hegel](https://hegel.dev/): state a property, generate many inputs, and shrink a failing input to a minimal one. The data generators and the shrinker are hand-written here; the Hegel library itself is not used.

The main property: **every inserted node is reachable from the entry point over layer-0 edges.** The graph is read back through a recording persistor (the same idea as `unittest/gunit/hnsw_test_utils.h`), so no private member of `HNSW` is touched.

    export PS_SRC=/path/to/percona-server
    ./build.sh
    ./hnsw_pbt ticket | search | shrink <family> | <mode> ...

## Modes

| Mode | What it checks |
|---|---|
| `ticket` | Rebuilds one reported table (8 dimensions, `RAND(n..n+7)`, ids 1..N) and reports unreachable ids. |
| `search` | Scans data families x sizes x seeds and prints how often the property fails. |
| `shrink <family>` | Finds the first failing dataset of a family and shrinks it: rows, then dimensions, then values. |
| `file <path.f32> <dims> [M] [ef]` | Reachability of real vectors (row-major float32), inserted in file order. |
| `collinear [N] [M]` | A server repro's collinear data in-process; seeds x orders. |
| `concurrent [N] [M] [range]` | Server-style parallel bulk insert of the collinear line. |
| `conc2 <family> <N> <M> <T> <range> [repeats]` | Concurrent build; checks reachability and self-search. |
| `interleave [N] [M] [T] [range]` | One thread, inserting in the block-interleaved order that T scan threads produce. |
| `inedge` | How well "has no inbound edge" predicts "unreachable". |
| `perturb <shrink log or ticket> [noise seeds]` | Adds noise to a failing example: does the failure survive when ties are broken? |
| `persist` | Persist-and-reload checks over several data shapes. |
| `p2stress <family> <rows> <threads> <range> <reps>` | Concurrent build; counts nodes whose persisted neighbour list differs from memory. |
| `crashmore <family> <rows> <dims> <M> <points> <seeds>` | Many crash points, several layer seeds. |
| `failins` | Persisted dangling references after failed inserts. |
| `stream <family or file:path:dims[:cap]> <N> <M>` | Full drain of the streaming search with different batch sizes and `ef`. |
| `props <family or file:path:dims[:cap]> <N> <M> [dim]` | Exact metamorphic properties of `k_nn_search`. |
| `mixed <family> <N> <M> <insert threads> <search threads> [reps]` | Searches that run while rows are inserted. |

A failing property is a finding about the tree you built against, not a defect of the tool: for example `ticket` reports unreachable ids on a tree that still has the known graph-quality problem and none on a tree that fixed it.

Copyright (c) 2026 Percona LLC
