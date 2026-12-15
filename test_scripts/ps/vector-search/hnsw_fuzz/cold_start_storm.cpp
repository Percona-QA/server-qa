// Copyright (c) 2026 Percona LLC
// Cold-start concurrency for vector-common/hnsw.h: a graph is built and "persisted", then reloaded (init_from_entry_point: only the entry point is loaded,
// every other node is a lazy stub) and hit by many threads at the same moment, so that nodes are loaded concurrently by searches and inserts.
//
//   readonly  T threads search; every answer must be IDENTICAL to the answer of the fully loaded (warm) graph for the same query
//   mixed     T/2 threads search and T/2 insert new rows into the cold graph; no failed call, sorted answers with valid ids, validate() clean afterwards
//   fault     like mixed, plus a one-shot load_node_cb error (or NOT_FOUND) armed at a random call: if it fired, some caller must have seen an error
//
//   ./cold_start_storm <mode> <cycles> <rows> <threads> [M]
// Build with asserts ON (no -DNDEBUG), with ASan/UBSan or with TSan (see build_cold.sh).
#include <algorithm>
#include <atomic>
#include <cmath>
#include <cstdarg>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <memory>
#include <mutex>
#include <random>
#include <set>
#include <thread>
#include <unordered_map>
#include <vector>
#include "vector-common/hnsw.h"
namespace {
[[noreturn]] void fail(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void fail(const char *fmt, ...) { va_list ap; va_start(ap, fmt); std::fputs("COLD_START_FAIL: ", stderr); std::vfprintf(stderr, fmt, ap); std::fputc('\n', stderr); va_end(ap); std::abort(); }
double l2(const char *a, const char *b, uint32_t d) { const float *x = (const float *)a, *y = (const float *)b; double s = 0; for (uint32_t i = 0; i < d; i++) { double t = double(x[i]) - y[i]; s += t * t; } return std::sqrt(s); }
class Arena { public: void *allocate(size_t n) { void *p = std::malloc(n); std::lock_guard<std::mutex> g(mu_); b_.push_back(p); return p; } ~Arena() { for (void *p : b_) std::free(p); } private: std::mutex mu_; std::vector<void *> b_; };
struct Rng { using result_type = uint64_t; explicit Rng(uint32_t = 42) {} static constexpr result_type min() { return 0; } static constexpr result_type max() { return ~uint64_t(0); }
  result_type operator()() { thread_local std::mt19937_64 e{std::random_device{}()}; return e(); } };
struct Stored { uint8_t layer = 0; std::vector<float> vec; std::vector<uint64_t> nb; };
struct P {
  struct Context {
    size_t dims = 0; std::unordered_map<uint64_t, Stored> nodes; uint64_t ep = 0; std::mutex mu;
    int fault_kind = 0, fault_nth = 0, loads = 0, fired_kind = 0; std::atomic<bool> fired{false};
    Context() = default;
    Context(const Context &o) : dims(o.dims), nodes(o.nodes), ep(o.ep) {}
  };
  template <typename N> HnswResult insert_cb(Context *c, uint64_t id, uint64_t, const char *q, uint8_t layer, N nb) {
    std::lock_guard<std::mutex> g(c->mu); Stored &s = c->nodes[id]; s.layer = layer; s.vec.assign((const float *)q, (const float *)q + c->dims); s.nb.assign(nb.begin(), nb.end()); return HNSW_SUCCESS; }
  template <typename N> HnswResult update_neighbors_cb(Context *c, uint64_t id, N nb) {
    std::lock_guard<std::mutex> g(c->mu); auto it = c->nodes.find(id); if (it == c->nodes.end()) fail("update_neighbors_cb for node %llu with no stored row", (unsigned long long)id); it->second.nb.assign(nb.begin(), nb.end()); return HNSW_SUCCESS; }
  HnswResult update_entry_point_cb(Context *c, uint64_t id) { std::lock_guard<std::mutex> g(c->mu); c->ep = id; return HNSW_SUCCESS; }
  template <typename H> HnswResult load_node_cb(Context *c, H &h, typename H::LoadNodeHandle handle) {
    const uint64_t id = h.load_node_id(handle); Stored n;
    { std::lock_guard<std::mutex> g(c->mu);
      if (c->fault_kind && ++c->loads == c->fault_nth) { const int k = c->fault_kind; c->fault_kind = 0; c->fired_kind = k; c->fired = true; return k == 4 ? HNSW_ERROR_CB : HNSW_NOT_FOUND; }
      auto it = c->nodes.find(id); if (it == c->nodes.end()) return HNSW_NOT_FOUND; n = it->second; }
    h.load_set_layer(handle, n.layer); h.load_set_vec(handle, (const char *)n.vec.data()); h.load_set_base_pk(handle, id); return h.load_node_neighbors(handle, n.nb); }
};
using Graph = HNSW<Arena, P, Rng>;
}
int main(int argc, char **argv) {
  const std::string mode = argc > 1 ? argv[1] : "readonly";
  const int cycles = argc > 2 ? atoi(argv[2]) : 100; const size_t N = argc > 3 ? atoi(argv[3]) : 1500, T = argc > 4 ? atoi(argv[4]) : 8, M = argc > 5 ? atoi(argv[5]) : 16, d = 8;
  const size_t EXTRA = 600, Q = 300;
  std::mt19937 g0(11); std::uniform_real_distribution<float> u(-1, 1);
  std::vector<std::vector<float>> data(N + EXTRA, std::vector<float>(d)); for (auto &v : data) for (auto &x : v) x = u(g0);
  if (const char *dm = std::getenv("DATA")) if (std::string(dm) == "line") {        // collinear points: the shape that loses rows
    std::vector<float> dir(d); for (auto &x : dir) x = u(g0);
    for (size_t i = 0; i < data.size(); i++) for (size_t j = 0; j < d; j++) data[i][j] = float(0.3 + double(i) * 0.0007 * dir[j]);
  }
  // the warm graph: built once, single thread, every node in memory
  P::Context wctx; wctx.dims = d; Graph warm(d, l2, M, 100, 42);
  for (size_t i = 0; i < N; i++) if (warm.insert(i + 1, i + 1, (const char *)data[i].data(), &wctx) != HNSW_SUCCESS) fail("warm insert failed");
  std::vector<size_t> qrows(Q); for (auto &q : qrows) q = g0() % N;
  std::vector<std::vector<uint64_t>> expect(Q);
  for (size_t i = 0; i < Q; i++) { auto r = warm.k_nn_search((const char *)data[qrows[i]].data(), 10, 40, &wctx); if (r.first != HNSW_SUCCESS) fail("warm search failed"); for (auto &h : r.second) expect[i].push_back(h.id); }
  size_t mism = 0, fired_cycles = 0, errors_seen = 0, new_rows = 0, new_lost = 0;
  for (int cyc = 0; cyc < cycles; cyc++) {
    auto ctx = std::make_unique<P::Context>(mode == "mixedwarm" ? P::Context() : wctx); Graph cold(d, l2, M, 100, 1000 + cyc);
    if (mode == "mixedwarm") { ctx->dims = d; for (size_t i = 0; i < N; i++) cold.insert(i + 1, i + 1, (const char *)data[i].data(), ctx.get()); }
    else if (cold.init_from_entry_point(ctx->ep, ctx.get()) != HNSW_SUCCESS) fail("init_from_entry_point failed on a healthy store");
    std::mt19937 rr(cyc);
    if (mode == "fault") { ctx->fault_kind = (rr() % 3 == 0) ? 5 : 4; ctx->fault_nth = 1 + rr() % 400; }
    std::atomic<bool> go{false}; std::atomic<size_t> qnext{0}, inext{0}, errs{0}, bad{0};
    auto searcher = [&]() {
      while (!go.load()) std::this_thread::yield();
      for (;;) {
        const size_t i = qnext.fetch_add(1); if (i >= Q * 3) return; const size_t qi = i % Q;
        auto r = cold.k_nn_search((const char *)data[qrows[qi]].data(), 10, 40, ctx.get());
        if (r.first != HNSW_SUCCESS) { errs++; continue; }
        double last = -1; std::set<uint64_t> ids;
        for (auto &h : r.second) {
          if (h.id == 0 || h.id > N + EXTRA || !ids.insert(h.id).second) fail("cold search returned an invalid or repeated id %llu", (unsigned long long)h.id);
          const double dd = l2((const char *)data[qrows[qi]].data(), (const char *)data[h.id - 1].data(), d); if (dd < last - 1e-4) fail("cold search not sorted by distance"); last = dd;
        }
        if (mode == "readonly") { std::vector<uint64_t> got; for (auto &h : r.second) got.push_back(h.id); if (got != expect[qi]) bad++; }
      }
    };
    auto inserter = [&]() {
      while (!go.load()) std::this_thread::yield();
      for (;;) { const size_t k = inext.fetch_add(1); if (k >= EXTRA / 2) return; const size_t id = N + k + 1;
        const HnswResult rc = cold.insert(id, id, (const char *)data[id - 1].data(), ctx.get()); if (rc != HNSW_SUCCESS) errs++; }
    };
    std::vector<std::thread> th;
    const size_t ns = mode == "readonly" ? T : std::max<size_t>(1, T / 2), ni = mode == "readonly" ? 0 : std::max<size_t>(1, T / 2);
    for (size_t t = 0; t < ns; t++) th.emplace_back(searcher); for (size_t t = 0; t < ni; t++) th.emplace_back(inserter);
    go = true; for (auto &t : th) t.join();
    if (bad) { mism += bad; fail("READONLY MISMATCH: %zu cold-start answers differ from the warm graph (cycle %d)", (size_t)bad, cyc); }
    const bool fired = ctx->fired.load(); if (fired) fired_cycles++; errors_seen += errs;
    if (mode == "fault") { if (fired && ctx->fired_kind == 4 && !errs) fail("INJECTED ERROR SWALLOWED under concurrency: load_node_cb failed once during the cold start (cycle %d) but no caller saw an error", cyc); }
    else if (errs) fail("a call failed with an error although no fault was injected (%zu errors, cycle %d)", (size_t)errs, cyc);
#ifndef NDEBUG
    if (!cold.validate(fired || mode == "fault")) fail("validate() reports an inconsistent graph after the cold-start storm (cycle %d)", cyc);
#endif
    if (mode == "mixed" || mode == "mixedwarm") for (size_t k = 0; k < EXTRA / 2; k++) { new_rows++;
      auto r = cold.k_nn_search((const char *)data[N + k].data(), 1, 200, ctx.get()); if (r.first != HNSW_SUCCESS) fail("search after the storm failed"); if (r.second.empty() || r.second[0].id != N + k + 1) new_lost++; }
  }
  std::printf("%s: %d cold starts, %zu rows, %zu threads, M=%zu: no violation%s%s\n", mode.c_str(), cycles, N, T, M,
              mode == "fault" ? (std::string(", fault fired in ") + std::to_string(fired_cycles) + " cycles, " + std::to_string(errors_seen) + " errors seen by callers").c_str() : "",
              (mode == "mixed" || mode == "mixedwarm") ? (std::string("; rows inserted during the cold start that cannot find themselves afterwards: ") + std::to_string(new_lost) + " of " + std::to_string(new_rows)).c_str() : "");
  return 0;
}
