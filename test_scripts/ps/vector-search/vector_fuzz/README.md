# vector_fuzz: coverage-guided fuzzing of the vector string and distance functions

Fuzzes the REAL `vector-common/vector_conversion.cc` and `vector_distance.cc` of a Percona Server source tree in-process (no server), with ASan + UBSan. GCC only: the engine is the one from `../hnsw_fuzz/hnsw_fuzz.cpp` (trace-pc edge bitmap, fork per input, minimising); AFL++ is not needed.

    ./build.sh                                   # PS_SRC / PS_BLD (both required) select the source tree and its build dir
    ./vector_fuzz -T parse|format|distance -o OUT -s seeds_<target> -n SECONDS [-S RNGSEED] [-k] [-R FILE]    # -R replays one input with a trace, -k also reports the KNOWN classes
    ./mutate.sh NAME FILE 'sed expr' TARGET      # negative control: plant a bug in a copy of the source and require the fuzzer to find it

## Targets and oracles
- **parse** `from_string_to_vector`: the input is a string in an exact-size heap buffer that ends with a NUL (the server's practical contract; an unterminated buffer would report bugs the server cannot reach). No crash/UB; success implies dims <= cap and finite values; differential against an independent strict tokenizer (decimal numbers only, ASCII input).
- **format** `from_vector_to_string`: random float bit patterns, tiny buffers, unaligned input, in-place output, and a **contract mode** that uses the server's own sizing (16 bytes per value, `Item_func_from_vector::per_value_chars`): there it must succeed, never truncate, be closed with `]`, and parse back (within 1e-5).
- **distance** all four metrics on every available SIMD tier (this host: scalar, SSE4.2, AVX2; no AVX-512), odd dimensions, unaligned pointers, extreme values. From the header's own contract: all tiers **bit-identical**; finite inputs give finite euclid/manhattan/dot, euclid and manhattan >= 0; cosine +Inf for a zero vector, NaN for non-finite elements, else in [0, 2]; symmetric (NaN sign/payload ignored); euclid/manhattan near a long double reference.

## Tolerated behaviours (shown with -k)
The oracles deliberately tolerate a few parser and formatter edge cases that are not findings: how the parser treats hexadecimal floats and denormal or underflowing values (and the formatter's output near the smallest normal float), and a length edge case in the formatter's truncation path that SQL cannot reach. `-k` reports them anyway.

## Results (9.7.2-2, source f52fe4b03b9, 2026-10-28)
Eight campaigns of 10 minutes on the corrected harness: parse 293k, format 333k, distance 586k executions, **0 findings**; coverage saturated early (edges: parse 491, format 280, distance 1737). Negative control: 6 of 6 planted bugs found (dropped reduction lane, skipped tail element, removed zero-vector cosine check, parser cap off-by-one, removed infinity check, `snprintf` bound +8). The first campaign produced 126 findings; every one was a mistake in the harness's oracles or one of the known classes above.

## Mutation test of the fuzzer itself (2026-10-29, `auto_mutants.py`)
206 mechanical mutation sites (relational operator swaps, + - *, && ||, integer constants) in the kernel and entry points of `vector_distance.cc` and all of `vector_conversion.cc`; each is built as its own fuzzer binary and must be found within 60 s (distance: distance target; conversion: parse and format).
First pass: 133 of 188 valid mutants killed (71 %), 18 did not compile. The 55 survivors showed three real gaps in the oracles, now closed (a rerun killed 12 of the 55: 145 of 188 = 77 %):
- the distance target had a long double reference for euclidean and manhattan only; `x * y` -> `x + y` in dot and cosine and `1.0 - cos` -> `1.0 + cos` survived. Now a reference for dot (bound relative to sum |a_i b_i|) and cosine.
- the parse target skipped the correctness comparison when the output overlapped the input. Now the overlapping call must equal a separate-buffer run, and the output may start inside the input (shift 0, 4, 8, 12 bytes).
- the format target now has an "output inside the input" mode (`flags & 16`) and compares the overlapping call with a separate-buffer run when nothing can truncate.
The unmodified code stays clean under the new oracles (about 320,000 executions). The 43 remaining survivors are equivalent (out-parameter values on error paths, initialised-then-overwritten variables, array padding, lane-loop bounds that change only rounding, `&&` -> `||` in an overlap test that only takes the safe copy path) or implementation-detail thresholds (`end_cushion` 11 / 12 / 13: the exact point where "..." truncation starts). One cluster might hide a real gap and needs targeted inputs: the thresholds that decide when the sum is redone in double (`sum_out_of_range`, lines 193 / 202 / 203, six mutants). Results: `auto_mutants_final.json`, first pass `auto_mutants_results.v1.jsonl`.

Copyright (c) 2026 Percona LLC
