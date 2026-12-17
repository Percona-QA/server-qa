// Copyright (c) 2026 Percona LLC
// Coverage-guided fuzzer for vector-common/hnsw.h, built with GCC only (no libFuzzer / AFL needed).
//
//   target   run_target(bytes): the bytes are decoded into index operations (insert, duplicate, line, lattice, search, streaming search,
//            reload from the persisted state, an insert whose persistor write fails) and the graph is checked against invariants.
//            Any violated invariant, assertion (hnsw.h is built WITHOUT NDEBUG), sanitizer report, signal or hang counts as a finding.
//   engine   GCC's -fsanitize-coverage=trace-pc calls __sanitizer_cov_trace_pc() on every basic block; an edge bitmap decides which
//            mutated inputs join the corpus.  One fork per input (isolation, hang timeout, no state leaks).  Findings are minimised.
//
// Build: see build.sh   Run: ./hnsw_fuzz -o OUT -s SEEDDIR -n SECONDS [-r] [-t TIMEOUT_S] [-S RNGSEED]
//   -F   switch the search-faithfulness oracle off (it is on by default)
//   -p   after every concurrent operation the persisted neighbour lists must equal the in-memory ones
//   -r   also treat the known wrong-answer class as a finding: a stored node unreachable from the entry point over layer-0 edges
//        and a k-NN search that returns fewer than k rows although k nodes are reachable (duplicate vectors).
//        Off by default: the code is known to produce them, which would hide everything else.
#include <algorithm>
#include <cmath>
#include <csignal>
#include <cstdarg>
#include <cstdint>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <fcntl.h>
#include <map>
#include <memory>
#include <random>
#include <set>
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <unordered_map>
#include <unordered_set>
#include <vector>
#include <dirent.h>
#include <chrono>
#include <atomic>
#include <mutex>
#include <thread>

#include "vector-common/hnsw.h"

// ------------------------------------------------------------------------------------------------------------------------------
// coverage hook
// ------------------------------------------------------------------------------------------------------------------------------
static constexpr size_t MAP_SIZE = 1 << 16;
static uint8_t *g_map = nullptr;
extern "C" __attribute__((no_sanitize_coverage, no_sanitize_thread)) void __sanitizer_cov_trace_pc(void) {
  static thread_local uintptr_t prev = 0;      // thread local, and the hook is not TSan-instrumented: the shared edge map is written by several threads on purpose
  if (!g_map) return;
  const uintptr_t cur = reinterpret_cast<uintptr_t>(__builtin_return_address(0));
  const uint32_t h = uint32_t((cur >> 2) ^ (cur >> 14) * 0x9E3779B1u);
  uint8_t &c = g_map[(h ^ prev) & (MAP_SIZE - 1)];
  if (c != 255) c++;
  prev = h >> 1;
}

// ------------------------------------------------------------------------------------------------------------------------------
// the target
// ------------------------------------------------------------------------------------------------------------------------------
namespace {
bool g_trace = false;    // print the decoded operations to stderr
bool g_reach = false;    // unreachable nodes are a finding
bool g_persist_eq = false;
bool g_faithful = true;      // search-faithfulness oracle (disable with -F)   // the persisted neighbour lists must equal the in-memory ones after every concurrent operation
uint32_t g_layer_seed = 0;
std::atomic<uint32_t> g_thread_no{0};

[[noreturn]] void fuzz_fail(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void fuzz_fail(const char *fmt, ...) {
  // HF_CRASH_ONLY=1: a harness oracle that fires ends this input quietly. Only sanitizer reports, signals, failed asserts and hangs remain findings.
  // For corrupted-input campaigns on a release-like (NDEBUG) build, where "the library accepted garbage" is expected and only a crash matters.
  if (std::getenv("HF_CRASH_ONLY")) std::_Exit(0);
  va_list ap; va_start(ap, fmt);
  std::fputs("FUZZ_FAIL: ", stderr);
  std::vfprintf(stderr, fmt, ap);
  std::fputc('\n', stderr);
  va_end(ap);
  std::abort();
}
#define TRACE(...) do { if (g_trace) { std::fprintf(stderr, __VA_ARGS__); std::fputc('\n', stderr); } } while (0)

class Arena {      // thread safe: the concurrent operation inserts from several threads
 public:
  void *allocate(size_t n) { void *p = std::malloc(n); std::lock_guard<std::mutex> g(mu_); blocks_.push_back(p); return p; }
  ~Arena() { for (void *p : blocks_) std::free(p); }
 private:
  std::mutex mu_;
  std::vector<void *> blocks_;
};

// One engine per thread, like the server's wrapper. Seeded from the layer seed and the order in which threads first draw, so a
// single-threaded run is reproducible; thread scheduling is the only chance left in a concurrent one.
struct Rng {
  using result_type = uint64_t;
  explicit Rng(uint32_t = 42) {}
  static constexpr result_type min() { return 0; }
  static constexpr result_type max() { return ~uint64_t(0); }
  result_type operator()() {
    thread_local std::mt19937_64 e(uint64_t(g_layer_seed) * 1000003u + g_thread_no.fetch_add(1) * 7919u + 1);
    return e();
  }
};

struct StoredNode { uint8_t layer = 0; std::vector<float> vec; std::vector<uint64_t> nb; };

// Corrupt ONE stored node as it is served to the graph (the persisted data went bad, or a writer stored something the reader does not expect).
// mode 0 a neighbour id that has no row, 1 a link to itself, 2 stored one layer too LOW, 3 one layer too HIGH (list resized to match, as a consistent
// but wrong row would be), 4 neighbour list one entry short, 5 neighbour list longer by one layer's worth, 6 a duplicated neighbour id,
// 7 layer-0 neighbours copied into the top-layer slots (the server's debug point vec_persist_copy_l0_neighbors_to_l1), 8 a NaN / Inf in the vector,
// 9 huge finite values in the vector (distance overflows). The server validates the blob LENGTH against (level + 2) * M, nothing else.
void corrupt_node(std::unordered_map<uint64_t, StoredNode> &all, StoredNode &n, uint64_t id, int mode, int arg) {
  const size_t slots = n.nb.size(), per = n.layer + 2 ? slots / (n.layer + 2) : 0;       // per = M
  auto first_nonzero = [&]() -> size_t { for (size_t i = 0; i < slots; i++) if (n.nb[i] != 0) return i; return slots; };
  switch (mode) {
    case 0: { const size_t i = first_nonzero(); if (i < slots) n.nb[i] = all.size() + 1000 + arg; break; }
    case 1: { const size_t i = first_nonzero(); if (i < slots) n.nb[i] = id; break; }
    case 2: if (n.layer > 0 && per) { n.layer--; n.nb.resize((n.layer + 2) * per); } break;
    case 3: if (per) { n.layer++; n.nb.resize((n.layer + 2) * per, 0); } break;
    case 4: if (!n.nb.empty()) n.nb.pop_back(); break;
    case 5: n.nb.resize(slots + (per ? per : 1), 0); break;
    case 6: { const size_t i = first_nonzero(); if (i < slots && slots > 1) n.nb[(i + 1) % slots] = n.nb[i]; break; }
    case 7: if (n.layer >= 1 && per) { const size_t l0 = size_t(n.layer) * per; for (size_t i = 0; i < per && l0 + i < slots; i++) n.nb[i] = n.nb[l0 + i]; } break;
    case 8: if (!n.vec.empty()) { const float bad[3] = {std::numeric_limits<float>::quiet_NaN(), std::numeric_limits<float>::infinity(), -std::numeric_limits<float>::infinity()}; n.vec[arg % n.vec.size()] = bad[(arg / 8) % 3]; } break;
    case 9: for (auto &x : n.vec) x = (arg & 1) ? 3.0e38f : -3.0e38f; break;
  }
}

struct Persist {
  struct Context {
    int corrupt_mode = -1, corrupt_nth = 0, corrupt_arg = 0, corrupt_count = 0;
    size_t dims = 0;
    std::unordered_map<uint64_t, StoredNode> nodes;
    uint64_t entry_point = 0;
    std::unordered_set<uint64_t> fail_insert;
    // One-shot fault: the fault_nth-th call of a kind fails once. kind 1 insert_cb, 2 update_neighbors_cb, 3 update_entry_point_cb,
    // 4 load_node_cb returns an error (HNSW_ERROR_CB), 5 load_node_cb says HNSW_NOT_FOUND. Loads share one counter.
    int fault_kind = 0, fault_nth = 0, fired_kind = 0;
    int counters[6] = {0, 0, 0, 0, 0, 0};
    bool fired = false;
    bool maybe_fault(int kind) {
      if (fault_kind != kind || ++counters[kind] != fault_nth) return false;
      fault_kind = 0; fired = true; fired_kind = kind;
      return true;
    }
    int load_fault() {       // 0 = none, else the kind (4 error, 5 not found)
      if (fault_kind != 4 && fault_kind != 5) return 0;
      if (++counters[4] != fault_nth) return 0;
      const int k = fault_kind;
      fault_kind = 0; fired = true; fired_kind = k;
      return k;
    }
    std::mutex mu;
    Context() = default;
    Context(const Context &o) : dims(o.dims), nodes(o.nodes), entry_point(o.entry_point) {}
  };
  template <typename N> HnswResult insert_cb(Context *c, uint64_t id, uint64_t, const char *q, uint8_t layer, N nb) {
    std::lock_guard<std::mutex> g(c->mu);
    if (c->fail_insert.count(id)) { c->fired = true; c->fired_kind = 1; return HNSW_ERROR_CB; }
    if (c->maybe_fault(1)) return HNSW_ERROR_CB;
    StoredNode &r = c->nodes[id];
    r.layer = layer;
    r.vec.assign(reinterpret_cast<const float *>(q), reinterpret_cast<const float *>(q) + c->dims);
    r.nb.assign(nb.begin(), nb.end());
    return HNSW_SUCCESS;
  }
  template <typename N> HnswResult update_neighbors_cb(Context *c, uint64_t id, N nb) {
    std::lock_guard<std::mutex> g(c->mu);
    if (c->maybe_fault(2)) return HNSW_ERROR_CB;
    auto it = c->nodes.find(id);
    if (it == c->nodes.end()) fuzz_fail("update_neighbors_cb for node %llu that has no stored row", (unsigned long long)id);
    it->second.nb.assign(nb.begin(), nb.end());
    return HNSW_SUCCESS;
  }
  HnswResult update_entry_point_cb(Context *c, uint64_t id) { std::lock_guard<std::mutex> g(c->mu); if (c->maybe_fault(3)) return HNSW_ERROR_CB; c->entry_point = id; return HNSW_SUCCESS; }
  template <typename H> HnswResult load_node_cb(Context *c, H &h, typename H::LoadNodeHandle handle) {
    const uint64_t id = h.load_node_id(handle);
    StoredNode n;
    {
      std::lock_guard<std::mutex> g(c->mu);
      const int lf = c->load_fault();
      if (lf == 4) return HNSW_ERROR_CB;
      if (lf == 5) return HNSW_NOT_FOUND;
      auto it = c->nodes.find(id);
      if (it == c->nodes.end()) return HNSW_NOT_FOUND;
      n = it->second;
      if (c->corrupt_mode >= 0 && ++c->corrupt_count == c->corrupt_nth) {
        corrupt_node(c->nodes, n, id, c->corrupt_mode, c->corrupt_arg);
        c->corrupt_mode = -1; c->fired = true; c->fired_kind = 6;
      }
    }
    h.load_set_layer(handle, n.layer);
    h.load_set_vec(handle, reinterpret_cast<const char *>(n.vec.data()));
    h.load_set_base_pk(handle, id);
    return h.load_node_neighbors(handle, n.nb);
  }
};
using Graph = HNSW<Arena, Persist, Rng>;
using Ctx = Persist::Context;

double l2(const char *a, const char *b, uint32_t d) {
  const float *x = reinterpret_cast<const float *>(a), *y = reinterpret_cast<const float *>(b);
  double s = 0;
  for (uint32_t i = 0; i < d; i++) { const double t = double(x[i]) - double(y[i]); s += t * t; }
  return std::sqrt(s);
}

struct Reader {
  const uint8_t *p; size_t n, i = 0;
  uint8_t u8() { return i < n ? p[i++] : 0; }
  bool eof() const { return i >= n; }
};

using Vec = std::vector<float>;

struct World {
  size_t dims, M, ef_c;
  uint32_t seed;
  std::unique_ptr<Ctx> ctx;
  std::unique_ptr<Graph> g;
  std::vector<Vec> rows;                  // every vector ever offered to insert(), id = index + 1
  std::unordered_set<uint64_t> failed;    // ids whose persistor insert was made to fail
  bool fail_next = false;
  size_t inserts = 0;
  size_t reloads = 0;
  bool had_concurrent = false;   // the persisted lists may differ a little from memory after a concurrent operation (documented race): no oracle that reads them

  void init() {
    g_layer_seed = seed;
    ctx = std::make_unique<Ctx>();
    ctx->dims = dims;
    g = std::make_unique<Graph>(dims, l2, M, ef_c, seed);
  }
  bool graph_valid(bool t) { 
#ifdef NDEBUG
    (void)t; return true;      // HNSW::validate() is compiled out of a release build
#else
    return g->validate(t);
#endif
  }
  bool corrupted = false;        // a stored node was served corrupted: answers and structure are garbage by construction; only crashes, sanitizer reports, failed asserts and hangs count
  bool had_fault = false;        // a persistor fault fired at some point: lists, rows and the entry point may legitimately disagree from here on
  bool tainted() const { return !failed.empty() || had_fault; }

  // 0 = no fault fired since the last call, else its kind (see Persist::Context)
  int take_fired() {
    std::lock_guard<std::mutex> g(ctx->mu);
    if (!ctx->fired) return 0;
    ctx->fired = false;
    had_fault = true;
    if (ctx->fired_kind == 6) corrupted = true;
    return ctx->fired_kind;
  }
  void arm_corrupt(int mode, int nth, int arg) {
    std::lock_guard<std::mutex> g(ctx->mu);
    ctx->corrupt_mode = mode; ctx->corrupt_nth = nth; ctx->corrupt_arg = arg; ctx->corrupt_count = 0;
  }
  void arm(int kind, int nth) {
    std::lock_guard<std::mutex> g(ctx->mu);
    ctx->fault_kind = kind; ctx->fault_nth = nth;
    if (kind == 0) ctx->corrupt_mode = -1;      // nothing is armed during a concurrent operation
    for (int &c : ctx->counters) c = 0;
  }

  void insert(const Vec &v) {
    if (inserts >= 400) return;
    inserts++;
    const uint64_t id = rows.size() + 1;
    rows.push_back(v);
    if (fail_next) { ctx->fail_insert.insert(id); failed.insert(id); fail_next = false; }
    const unsigned epl = (ctx->entry_point != 0 && ctx->nodes.count(ctx->entry_point)) ? ctx->nodes.at(ctx->entry_point).layer : 0;
    const HnswResult rc = g->insert(id, id, reinterpret_cast<const char *>(v.data()), ctx.get());
    const int fk = take_fired();
    if (rc == HNSW_SUCCESS && !fk && !tainted()) {       // hnsw.h random_layer(): a new node is at most ONE layer above the entry point of the moment (throttles growth)
      auto it = ctx->nodes.find(id);
      if (it != ctx->nodes.end() && it->second.layer > epl + 1) fuzz_fail("LAYER CAP: node %llu was placed on layer %u, more than one above the entry point's layer %u", (unsigned long long)id, unsigned(it->second.layer), epl);
    }
    TRACE("  insert id %llu -> rc %d%s", (unsigned long long)id, int(rc), fk ? " (a persistor fault fired)" : "");
    if (fk) {
      if (rc == HNSW_SUCCESS && fk != 5 && fk != 6) fuzz_fail("INJECTED ERROR SWALLOWED: insert of id %llu returned success although persistor callback kind %d failed during it", (unsigned long long)id, fk);
    } else if (rc != HNSW_SUCCESS && !corrupted) {
      fuzz_fail("insert of id %llu failed with rc %d (no fault was injected)", (unsigned long long)id, int(rc));
    }
  }

  // layer-0 BFS over the persisted lists: ids reachable from the entry point
  size_t reachable(std::unordered_set<uint64_t> *out = nullptr) const {
    std::unordered_set<uint64_t> seen;
    if (!ctx->nodes.count(ctx->entry_point)) return 0;
    std::vector<uint64_t> todo{ctx->entry_point};
    seen.insert(ctx->entry_point);
    while (!todo.empty()) {
      const uint64_t id = todo.back(); todo.pop_back();
      const StoredNode &n = ctx->nodes.at(id);
      for (size_t s = size_t(n.layer) * M; s < n.nb.size() && s < size_t(n.layer) * M + 2 * M; s++) {
        const uint64_t nb = n.nb[s];
        if (nb && ctx->nodes.count(nb) && seen.insert(nb).second) todo.push_back(nb);
      }
    }
    const size_t r = seen.size();
    if (out) *out = std::move(seen);
    return r;
  }

  void check_graph() {
    if (ctx->nodes.empty()) {
      if (!tainted() && ctx->entry_point != 0 && !graph_valid(false)) fuzz_fail("validate() false on an empty graph");
      return;
    }
    if (!corrupted && !graph_valid(tainted())) fuzz_fail("HNSW::validate() reports an inconsistent in-memory graph");
    uint8_t top = 0;
    for (const auto &kv : ctx->nodes) top = std::max(top, kv.second.layer);
    if (!ctx->nodes.count(ctx->entry_point)) { if (!tainted()) fuzz_fail("entry point %llu has no stored row", (unsigned long long)ctx->entry_point); }
    else if (!tainted() && ctx->nodes.at(ctx->entry_point).layer != top)
      fuzz_fail("entry point has layer %u but the highest stored layer is %u", ctx->nodes.at(ctx->entry_point).layer, top);
    for (const auto &kv : ctx->nodes) {
      const uint64_t id = kv.first; const StoredNode &n = kv.second;
      if (n.nb.size() > (size_t(n.layer) + 2) * M)
        fuzz_fail("node %llu (layer %u) stores %zu neighbour slots, more than (layer+2)*M = %zu", (unsigned long long)id, n.layer, n.nb.size(), (size_t(n.layer) + 2) * M);
      // layer l of a node lives at slots [(top-l)*M, (top-l)*M+M) ; layer 0 is the last 2M
      for (size_t l = 0; l <= n.layer; l++) {
        const size_t lo = l == 0 ? size_t(n.layer) * M : (size_t(n.layer) - l) * M;
        const size_t hi = l == 0 ? lo + 2 * M : lo + M;
        std::set<uint64_t> in_layer;
        for (size_t s = lo; s < hi && s < n.nb.size(); s++) {
          const uint64_t nb = n.nb[s];
          if (!nb) continue;
          if (nb == id) fuzz_fail("node %llu names itself in layer %zu", (unsigned long long)id, l);
          if (!in_layer.insert(nb).second) fuzz_fail("node %llu names node %llu twice in layer %zu", (unsigned long long)id, (unsigned long long)nb, l);
          auto it = ctx->nodes.find(nb);
          if (it == ctx->nodes.end()) {
            if (!tainted()) fuzz_fail("node %llu names node %llu in layer %zu, which has no stored row", (unsigned long long)id, (unsigned long long)nb, l);
            continue;
          }
          if (it->second.layer < l) fuzz_fail("LAYER VIOLATION: node %llu (layer %u) names node %llu in layer %zu, but that node's top layer is %u",
                                              (unsigned long long)id, n.layer, (unsigned long long)nb, l, it->second.layer);
        }
      }
    }
    if (g_reach && !tainted()) {
      std::unordered_set<uint64_t> seen;
      reachable(&seen);
      if (seen.size() != ctx->nodes.size()) {
        uint64_t first = 0;
        for (uint64_t i = 1; i <= rows.size() && !first; i++) if (ctx->nodes.count(i) && !seen.count(i)) first = i;
        fuzz_fail("UNREACHABLE: %zu of %zu stored nodes cannot be reached from the entry point over layer-0 edges (first: id %llu)",
                  ctx->nodes.size() - seen.size(), ctx->nodes.size(), (unsigned long long)first);
      }
    }
  }

  // Every COMPLETE node of the in-memory graph must be stored with exactly the neighbour list it has in memory
  // (hnsw.h's own comments admit a persist-after-unlock race in concurrent inserts).
  void check_persisted_equals_memory() {
    if (tainted()) return;
    g->for_each_node_sorted([&](uint64_t id, uint64_t, const char *, uint8_t, auto nbrs) -> HnswResult {
      std::vector<uint64_t> mem;
      for (uint64_t x : nbrs) mem.push_back(x);
      auto it = ctx->nodes.find(id);
      if (it == ctx->nodes.end()) fuzz_fail("node %llu is in the in-memory graph but has no stored row", (unsigned long long)id);
      if (it->second.nb != mem) fuzz_fail("PERSISTED LIST DIFFERS from the in-memory list of node %llu (%zu vs %zu slots)", (unsigned long long)id, it->second.nb.size(), mem.size());
      return HNSW_SUCCESS;
    });
  }

  // The server's parallel bulk build: threads take `chunk` consecutive rows at a time from a shared counter. Row ids and vectors are fixed
  // before any thread starts (id = position + 1), so only the interleaving is left to chance. `searchers` threads query rows that
  // existed before the operation while the inserts run.
  void concurrent_insert(std::vector<Vec> vs, size_t T, size_t chunk, size_t searchers) {
    if (inserts + vs.size() > 400) vs.resize(inserts >= 400 ? 0 : 400 - inserts);
    if (vs.empty()) return;
    inserts += vs.size();
    had_concurrent = true;
    arm(0, 0);          // faults are attributed per call: none during a concurrent operation
    const size_t base = rows.size(), n = vs.size();
    rows.reserve(base + n + 8);
    for (auto &v : vs) rows.push_back(v);
    std::atomic<size_t> next{0};
    auto worker = [&]() {
      for (;;) {
        const size_t lo = next.fetch_add(chunk);
        if (lo >= n) return;
        for (size_t i = lo; i < std::min(lo + chunk, n); i++) {
          const uint64_t id = base + i + 1;
          const HnswResult rc = g->insert(id, id, reinterpret_cast<const char *>(rows[id - 1].data()), ctx.get());
          if (rc != HNSW_SUCCESS) fuzz_fail("concurrent insert of id %llu failed with rc %d", (unsigned long long)id, int(rc));
        }
      }
    };
    auto searcher = [&](size_t seedn) {
      if (base == 0) return;
      for (size_t i = 0; i < 25; i++) {
        const size_t pick = (seedn * 7 + i * 13) % base;
        const Vec &q = rows[pick];
        auto r = g->k_nn_search(reinterpret_cast<const char *>(q.data()), 5, 20, ctx.get());
        if (r.first != HNSW_SUCCESS) fuzz_fail("k_nn_search during concurrent inserts failed with rc %d", int(r.first));
        std::set<uint64_t> ids;
        double last = -1;
        for (const auto &h : r.second) {
          if (!ids.insert(h.id).second) fuzz_fail("k_nn_search during concurrent inserts returned id %llu twice", (unsigned long long)h.id);
          if (h.id == 0 || h.id > base + n) fuzz_fail("k_nn_search during concurrent inserts returned the invalid id %llu", (unsigned long long)h.id);
          const double d = l2(reinterpret_cast<const char *>(q.data()), reinterpret_cast<const char *>(rows[h.id - 1].data()), uint32_t(dims));
          if (d < last - 1e-4) fuzz_fail("k_nn_search during concurrent inserts: hits not sorted by distance");
          last = d;
        }
        if (r.second.size() > 5) fuzz_fail("k_nn_search during concurrent inserts returned %zu hits for k = 5", r.second.size());
      }
    };
    TRACE("  concurrent: %zu rows, %zu threads, chunk %zu, %zu searcher threads", n, T, chunk, searchers);
    std::vector<std::thread> th;
    for (size_t t = 0; t < T; t++) th.emplace_back(worker);
    for (size_t t = 0; t < searchers; t++) th.emplace_back(searcher, t);
    for (auto &t : th) t.join();
    check_graph();
    if (g_persist_eq) check_persisted_equals_memory();
  }

  // Search faithfulness: with ef_search >= the number of nodes, a layer-0 search is exhaustive over everything reachable from the node it starts at,
  // so k_nn_search must return exactly the k nearest of THAT set. The start node is what the greedy descent through the upper layers ends at; hnsw.h's
  // search_layer_ef_1 is replayed here on the stored lists (scan the slots in order, stop at the first empty one, move to a strictly closer neighbour).
  // This separates "the graph is missing edges" (not the search's fault) from "the search skips nodes it could reach".
  void check_faithful(const Vec &q, size_t k) {
    if (!g_faithful || tainted() || had_concurrent || ctx->nodes.empty() || !ctx->nodes.count(ctx->entry_point)) return;
    if (ctx->fault_kind != 0) return;      // an armed fault must be consumed by the operation the input asked for, not by this extra search
    auto dd = [&](uint64_t id) { return l2(reinterpret_cast<const char *>(q.data()), reinterpret_cast<const char *>(ctx->nodes.at(id).vec.data()), uint32_t(dims)); };
    uint64_t cur = ctx->entry_point;
    double cd = dd(cur);
    const int top = ctx->nodes.at(cur).layer;
    for (int l = top; l > 0; --l) {
      for (;;) {
        const StoredNode &n = ctx->nodes.at(cur);
        if (int(n.layer) < l) return;            // a layer violation: check_graph reports it, the descent is undefined here
        uint64_t best = cur;
        double bd = cd;
        const size_t lo = (size_t(n.layer) - size_t(l)) * M;
        for (size_t s = lo; s < lo + M && s < n.nb.size(); s++) {
          const uint64_t nb = n.nb[s];
          if (!nb) break;
          auto it = ctx->nodes.find(nb);
          if (it == ctx->nodes.end()) continue;
          const double d = dd(nb);
          if (d < bd) { best = nb; bd = d; }
        }
        if (best == cur) break;
        cur = best;
        cd = bd;
      }
    }
    std::unordered_set<uint64_t> seen{cur};
    std::vector<uint64_t> todo{cur};
    while (!todo.empty()) {
      const uint64_t id = todo.back(); todo.pop_back();
      const StoredNode &n = ctx->nodes.at(id);
      for (size_t s = size_t(n.layer) * M; s < n.nb.size() && s < size_t(n.layer) * M + 2 * M; s++) {
        const uint64_t nb = n.nb[s];
        if (!nb) break;
        if (ctx->nodes.count(nb) && seen.insert(nb).second) todo.push_back(nb);
      }
    }
    std::vector<double> want;
    for (uint64_t id : seen) want.push_back(dd(id));
    std::sort(want.begin(), want.end());
    const size_t n_want = std::min(k, want.size());
    const size_t ef = ctx->nodes.size() + k + 5;
    auto r = g->k_nn_search(reinterpret_cast<const char *>(q.data()), k, ef, ctx.get());
    if (r.first != HNSW_SUCCESS) fuzz_fail("SEARCH NOT FAITHFUL: k_nn_search at ef %zu failed with rc %d", ef, int(r.first));
    std::vector<double> got;
    for (const auto &h : r.second) got.push_back(dd(h.id));
    if (got.size() != n_want) fuzz_fail("SEARCH NOT FAITHFUL: at ef %zu (every node) k_nn_search returned %zu hits for k = %zu, but %zu nodes are reachable from its start node", ef, got.size(), k, seen.size());
    for (size_t i = 0; i < n_want; i++)
      if (std::fabs(got[i] - want[i]) > 1e-9) fuzz_fail("SEARCH NOT FAITHFUL: at ef %zu hit %zu is at distance %g but the nearest reachable node %zu is at %g (%zu of %zu nodes reachable from the start node)", ef, i + 1, got[i], i + 1, want[i], seen.size(), ctx->nodes.size());
  }

  void check_hits(const std::vector<Graph::SearchHit> &hits, const Vec &q, size_t k, const char *what) {
    std::set<uint64_t> ids;
    double last = -1;
    for (const auto &h : hits) {
      if (!ids.insert(h.id).second) fuzz_fail("%s returned id %llu twice", what, (unsigned long long)h.id);
      auto it = ctx->nodes.find(h.id);
      if (it == ctx->nodes.end()) fuzz_fail("%s returned id %llu, which has no stored row%s", what, (unsigned long long)h.id, failed.count(h.id) ? " (its insert had failed)" : "");
      const double d = l2(reinterpret_cast<const char *>(q.data()), reinterpret_cast<const char *>(it->second.vec.data()), uint32_t(dims));
      if (d < last - 1e-4) fuzz_fail("%s hits not sorted by distance (%g after %g)", what, d, last);
      last = d;
    }
    if (hits.size() > k && std::strcmp(what, "k_nn_search") == 0) fuzz_fail("%s returned %zu hits for k = %zu", what, hits.size(), k);
  }

  void search(const Vec &q, size_t k, size_t ef) {
    auto r = g->k_nn_search(reinterpret_cast<const char *>(q.data()), k, ef, ctx.get());
    const int fk = take_fired();
    TRACE("  search k=%zu ef=%zu -> rc %d, %zu hits%s", k, ef, int(r.first), r.second.size(), fk ? " (a persistor fault fired)" : "");
    if (fk) {
      if (r.first == HNSW_SUCCESS && fk == 4) fuzz_fail("INJECTED ERROR SWALLOWED: k_nn_search returned success although load_node_cb failed during it");
      if (r.first != HNSW_SUCCESS && fk != 6) {      // a transient error: the same search again must work
        r = g->k_nn_search(reinterpret_cast<const char *>(q.data()), k, ef, ctx.get());
        take_fired();
        if (r.first != HNSW_SUCCESS) fuzz_fail("RETRY FAILS: the same search failed again (rc %d) after one transient callback error", int(r.first));
      }
    } else if (r.first != HNSW_SUCCESS && !corrupted) {
      fuzz_fail("k_nn_search failed with rc %d (no fault was injected)", int(r.first));
    }
    if (!corrupted) { check_hits(r.second, q, k, "k_nn_search"); check_faithful(q, k); }
    if (g_reach && !tainted()) {     // known classes (duplicate vectors, lost nodes): only with -r
      const size_t want = std::min(k, reachable());
      if (r.second.size() < want) fuzz_fail("SHORT ANSWER: k_nn_search returned %zu hits for k = %zu although %zu nodes are reachable (ef %zu)", r.second.size(), k, reachable(), ef);
    }
  }

  void stream(const Vec &q, size_t batch, size_t ef) {
    Graph::NNSearchContext nc;
    int fk = 0;
    bool errored = false;
    std::vector<Graph::SearchHit> hits;
    const HnswResult rc = g->nn_search_start(&nc, reinterpret_cast<const char *>(q.data()), batch, ef, ctx.get());
    fk = take_fired();
    TRACE("  stream batch=%zu ef=%zu -> start rc %d%s", batch, ef, int(rc), fk ? " (a persistor fault fired)" : "");
    if (rc != HNSW_SUCCESS) {
      errored = true;
    } else {
      for (size_t i = 0; i < 120; i++) {
        auto r = g->nn_search_next(&nc);
        if (const int f = take_fired()) fk = f;
        if (r.first == HNSW_NOT_FOUND) break;
        if (r.first != HNSW_SUCCESS) { errored = true; break; }
        hits.push_back(r.second);
      }
    }
    nc.reset();
    if (fk == 4 && !errored) fuzz_fail("INJECTED ERROR SWALLOWED: the streaming search finished normally although load_node_cb failed during it");
    if (!fk && errored && !corrupted) fuzz_fail("the streaming search failed (rc %d) although no fault was injected", int(rc));
    // streaming answers come in batches, each sorted: only duplicates and unknown ids can be checked globally
    std::set<uint64_t> ids;
    for (const auto &h : hits) {
      if (!ids.insert(h.id).second) fuzz_fail("nn_search_next returned id %llu twice", (unsigned long long)h.id);
      if (!ctx->nodes.count(h.id)) fuzz_fail("nn_search_next returned id %llu, which has no stored row%s", (unsigned long long)h.id, failed.count(h.id) ? " (its insert had failed)" : "");
    }
  }

  void reload() {
    reloads++;
    if (ctx->nodes.empty() || ctx->entry_point == 0) return;
    auto ctx2 = std::make_unique<Ctx>(*ctx);
    // A load fault armed before the reload follows the graph into its new life, and the answer comparison below (which would load everything
    // at once) is skipped, so the next searches meet lazy loads and the armed fault.
    const bool lazy_with_fault = ctx->fault_kind == 4 || ctx->fault_kind == 5;
    if (lazy_with_fault) { ctx2->fault_kind = ctx->fault_kind; ctx2->fault_nth = ctx->fault_nth; }
    auto g2 = std::make_unique<Graph>(dims, l2, M, ef_c, seed + 1000 + reloads);
    const HnswResult rc = g2->init_from_entry_point(ctx2->entry_point, ctx2.get());
    int fk = 0;      // did the armed fault fire inside init (the entry point is the first node loaded)?
    { std::lock_guard<std::mutex> lk(ctx2->mu); if (ctx2->fired) { ctx2->fired = false; fk = ctx2->fired_kind; had_fault = true; } }
    TRACE("  reload -> rc %d%s", int(rc), fk ? " (a persistor fault fired)" : "");
    if (fk == 4 && rc == HNSW_SUCCESS) fuzz_fail("INJECTED ERROR SWALLOWED: init_from_entry_point returned success although load_node_cb failed");
    if (rc != HNSW_SUCCESS) {       // an instance that failed to start is unusable (hnsw.h): keep the old graph
      if (!fk && !tainted()) fuzz_fail("init_from_entry_point failed with rc %d on a healthy store", int(rc));
      return;
    }
    if (!tainted() && !lazy_with_fault) {      // the reloaded graph must answer like the original
      const Vec &q = rows[0];
      auto a = g->k_nn_search(reinterpret_cast<const char *>(q.data()), 5, 40, ctx.get());
      auto b = g2->k_nn_search(reinterpret_cast<const char *>(q.data()), 5, 40, ctx2.get());
      if (a.first == HNSW_SUCCESS && b.first == HNSW_SUCCESS && a.second != b.second) fuzz_fail("RELOAD CHANGES THE ANSWER: %zu hits before, %zu after", a.second.size(), b.second.size());
    }
    g = std::move(g2);
    ctx = std::move(ctx2);
  }
};

Vec read_vec(Reader &r, size_t dims) {
  Vec v(dims);
  for (auto &x : v) x = float(int8_t(r.u8())) / 16.0f;     // a 1/16 grid on [-8, 8): equal vectors and collinear points happen by themselves
  return v;
}

void run_target(const uint8_t *data, size_t size) {
  Reader r{data, size};
  World w;
  w.dims = 1 + r.u8() % 6;
  w.M = 2 + r.u8() % 15;
  w.ef_c = 1 + r.u8() % 40;
  w.seed = r.u8() | (uint32_t(r.u8()) << 8);
  TRACE("dims=%zu M=%zu ef_construction=%zu layer-seed=%u", w.dims, w.M, w.ef_c, w.seed);
  w.init();
  for (size_t ops = 0; ops < 200 && !r.eof(); ops++) {
    const uint8_t op = r.u8() % (std::getenv("HF_NO_CORRUPT") ? 14 : 16);      // HF_NO_CORRUPT=1: leave out the corrupted-node ops (their consequences trip the structural oracles by design)
    switch (op) {
      case 0: case 9: {
        TRACE("op insert");
        w.insert(read_vec(r, w.dims));
        break;
      }
      case 1: {      // copies of an earlier row
        const size_t copies = 1 + r.u8() % 4;
        if (w.rows.empty()) break;
        const Vec v = w.rows[r.u8() % w.rows.size()];
        TRACE("op duplicate x%zu", copies);
        for (size_t i = 0; i < copies; i++) w.insert(v);
        break;
      }
      case 2: {      // points on a line
        const Vec base = read_vec(r, w.dims);
        Vec step = read_vec(r, w.dims);
        for (auto &x : step) x /= 8;
        const size_t n = 1 + r.u8() % 40;
        TRACE("op line x%zu", n);
        for (size_t i = 0; i < n; i++) { Vec v = base; for (size_t d = 0; d < w.dims; d++) v[d] += step[d] * float(i); w.insert(v); }
        break;
      }
      case 3: {      // k-NN search from a stored row or a fresh vector
        const bool from_row = r.u8() & 1;
        const uint8_t pick = r.u8();
        const Vec q = (from_row && !w.rows.empty()) ? w.rows[pick % w.rows.size()] : read_vec(r, w.dims);
        const size_t k = 1 + r.u8() % 12, ef = k + r.u8() % 40;
        w.search(q, k, ef);
        break;
      }
      case 4: {      // streaming search
        const bool from_row = r.u8() & 1;
        const uint8_t pick = r.u8();
        const Vec q = (from_row && !w.rows.empty()) ? w.rows[pick % w.rows.size()] : read_vec(r, w.dims);
        const size_t batch = 1 + r.u8() % 8, ef = r.u8() % 48;
        w.stream(q, batch, ef);
        break;
      }
      case 5:
        w.reload();
        break;
      case 6:
        TRACE("op: the next insert's persistor write will fail");
        w.fail_next = true;
        break;
      case 7:
        TRACE("op check graph");
        w.check_graph();
        break;
      case 10: case 11: {      // a concurrent bulk insert of a generated shape
        const size_t T = 2 + r.u8() % 3, chunk = 1 + r.u8() % 8, searchers = r.u8() % 3;
        const uint8_t gen = r.u8() % 3;
        size_t n = 8 + r.u8() % 90;
        std::vector<Vec> vs;
        if (gen == 0) {
          n = std::min<size_t>(n, 30);
          for (size_t i = 0; i < n; i++) vs.push_back(read_vec(r, w.dims));
        } else if (gen == 1) {
          const Vec base = read_vec(r, w.dims);
          Vec step = read_vec(r, w.dims);
          for (auto &x : step) x /= 64;
          for (size_t i = 0; i < n; i++) { Vec v = base; for (size_t d = 0; d < w.dims; d++) v[d] += step[d] * float(i); vs.push_back(v); }
        } else {
          const double a = double(r.u8()) / 256.0, b = double(r.u8()) / 256.0;
          for (size_t i = 0; i < n; i++) { Vec v(w.dims); for (size_t d = 0; d < w.dims; d++) { const double x = a * double(i + d + 1) + b; v[d] = float(x - std::floor(x)); } vs.push_back(v); }
        }
        TRACE("op concurrent insert");
        w.concurrent_insert(vs, T, chunk, searchers);
        break;
      }
      case 12: case 13: {      // arm a one-shot persistor fault
        const int kind = 1 + r.u8() % 5, nth = 1 + r.u8() % 6;
        TRACE("op arm persistor fault: kind %d (1 insert_cb, 2 update_neighbors_cb, 3 update_entry_point_cb, 4 load error, 5 load not found), the %dth call", kind, nth);
        w.arm(kind, nth);
        break;
      }
      case 14: case 15: {      // serve one stored node corrupted at its next-but-n load
        const int mode = r.u8() % 10, nth = 1 + r.u8() % 8, arg = r.u8();
        TRACE("op arm corruption: mode %d (0 bad id, 1 self link, 2 layer-1, 3 layer+1, 4 short list, 5 long list, 6 duplicate id, 7 l0 into top, 8 NaN/Inf, 9 huge), the %dth load", mode, nth);
        w.arm_corrupt(mode, nth, arg);
        break;
      }
      case 8: {      // a lattice: component d of point n is frac(a*(n+d)+b), like a previously reported table
        const double a = double(r.u8()) / 256.0, b = double(r.u8()) / 256.0;
        const size_t n = 1 + r.u8() % 30;
        TRACE("op lattice x%zu", n);
        for (size_t i = 0; i < n; i++) { Vec v(w.dims); for (size_t d = 0; d < w.dims; d++) { const double x = a * double(i + d + 1) + b; v[d] = float(x - std::floor(x)); } w.insert(v); }
        break;
      }
    }
  }
  if (!w.corrupted) w.check_graph();
  if (g_persist_eq && !w.corrupted) w.check_persisted_equals_memory();
  if (!w.rows.empty()) w.search(w.rows[0], 3, 20);
}

// -E SECONDS: many threads build a TINY graph from nothing, over and over, so that several of them want to raise the entry point at the same moment.
// After every round the graph's entry point must sit on the highest layer that exists (hnsw.h: m_entry_point_lock makes "check, persist, publish" one step), and the
// persisted entry point must be the one in memory. A coverage-guided input rarely lines the threads up like this; a thousand rounds a second do.
int run_ep_stress(int seconds, uint64_t seed) {
  std::mt19937_64 rg(seed); size_t rounds = 0, bad = 0;
  const auto t0 = std::chrono::steady_clock::now();
  while (std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count() < seconds) {
    const size_t T = 4 + rg() % 9, per = 2 + rg() % 7, M = 2 + rg() % 2; const size_t dims = 2;
    g_layer_seed = uint32_t(rg());
    auto ctx = std::make_unique<Ctx>(); ctx->dims = dims;
    auto g = std::make_unique<Graph>(dims, l2, M, 4, uint32_t(rg()));
    std::vector<Vec> vs(T * per); for (auto &v : vs) { v.resize(dims); for (auto &x : v) x = float(int(rg() % 256) - 128) / 16.0f; }
    std::atomic<bool> go{false}; std::vector<std::thread> ths;
    for (size_t t = 0; t < T; t++) ths.emplace_back([&, t] {
      while (!go.load()) {}
      for (size_t i = 0; i < per; i++) { const uint64_t id = t * per + i + 1; g->insert(id, id, reinterpret_cast<const char *>(vs[id - 1].data()), ctx.get()); }
    });
    go.store(true); for (auto &th : ths) th.join();
    unsigned maxl = 0; for (const auto &kv : ctx->nodes) maxl = std::max<unsigned>(maxl, kv.second.layer);
    const uint64_t ep = g->entry_point_id(); const auto it = ctx->nodes.find(ep);
    std::string why;
    if (it == ctx->nodes.end()) why = "the entry point has no stored row";
    else if (it->second.layer != maxl) why = "the entry point " + std::to_string(ep) + " is on layer " + std::to_string(it->second.layer) + " but layer " + std::to_string(maxl) + " exists";
    else if (ctx->entry_point != ep) why = "the persisted entry point " + std::to_string(ctx->entry_point) + " is not the in-memory one " + std::to_string(ep);
    rounds++;
    if (!why.empty()) { if (++bad <= 5) std::fprintf(stderr, "ENTRY POINT RACE after %zu rounds (%zu threads x %zu inserts, M=%zu): %s\n", rounds, T, per, M, why.c_str()); }
  }
  std::fprintf(stderr, "done: %zu rounds, %zu with a wrong entry point\n", rounds, bad);
  return bad ? 1 : 0;
}
}  // namespace

// ------------------------------------------------------------------------------------------------------------------------------
// the engine
// ------------------------------------------------------------------------------------------------------------------------------
using Bytes = std::vector<uint8_t>;
namespace {
std::mt19937_64 rng;
uint8_t virgin[MAP_SIZE];          // 255 = bucket never seen
int g_timeout = 10;
std::string g_live;      // stderr of the latest run (the first message of a crash that may not repeat)

uint8_t bucket(uint8_t c) {       // AFL-style hit-count classes, one bit each
  if (c <= 3) return uint8_t(1u << (c - 1));
  if (c <= 7) return 8;
  if (c <= 15) return 16;
  if (c <= 31) return 32;
  if (c <= 127) return 64;
  return 128;
}

struct RunResult { int status = 0; bool crashed = false; bool new_cov = false; size_t edges = 0; };

// stderr_path != nullptr: the child's stderr goes there (and the operations are traced)
RunResult run_one(const Bytes &in, const char *stderr_path) {
  std::memset(g_map, 0, MAP_SIZE);
  RunResult res;
  const pid_t pid = fork();
  if (pid == 0) {
    const int fd = open(stderr_path ? stderr_path : (g_live.empty() ? "/dev/null" : g_live.c_str()), O_WRONLY | O_CREAT | O_TRUNC, 0644);
    if (fd >= 0) { dup2(fd, 2); close(fd); }
    const int nul = open("/dev/null", O_WRONLY);
    if (nul >= 0) { dup2(nul, 1); close(nul); }
    g_trace = stderr_path != nullptr;
    alarm(g_timeout);
    run_target(in.data(), in.size());
    _exit(0);
  }
  int st = 0;
  waitpid(pid, &st, 0);
  res.status = st;
  res.crashed = !(WIFEXITED(st) && WEXITSTATUS(st) == 0);
  if (!res.crashed) {
    for (size_t i = 0; i < MAP_SIZE; i++) {
      if (!g_map[i]) continue;
      res.edges++;
      const uint8_t b = bucket(g_map[i]);
      if (!(virgin[i] & b)) continue;       // virgin[i] holds the buckets not seen yet (bit set = unseen)
      virgin[i] &= uint8_t(~b);
      res.new_cov = true;
    }
  }
  return res;
}

std::string slurp(const char *path) {
  std::string s; FILE *f = std::fopen(path, "r"); if (!f) return s;
  char buf[4096]; size_t n;
  while ((n = std::fread(buf, 1, sizeof buf, f)) > 0) s.append(buf, n);
  std::fclose(f);
  return s;
}

// A short description of why the input failed: the FUZZ_FAIL text, an assertion, a sanitizer report, a hang or the signal.
// A concurrent input may not fail on every run: rerun up to `tries` times and describe the first failure seen ("" = it did not fail).
std::string describe(const std::string &log, int status) {
  std::string sig;
  size_t p;
  if ((p = log.find("FUZZ_FAIL: ")) != std::string::npos) {
    sig = log.substr(p + 11, log.find('\n', p) - p - 11);
    std::string norm;      // numbers make equal bugs look different
    for (char c : sig) { if (std::isdigit((unsigned char)c)) { if (norm.empty() || norm.back() != '#') norm += '#'; } else norm += c; }
    return "FUZZ_FAIL: " + norm;
  }
  if ((p = log.find("Assertion `")) != std::string::npos) return "assert: " + log.substr(p, log.find('\n', p) - p);
  auto frame = [&](size_t from) {
    size_t q = log.find("hnsw.h:", from);
    if (q == std::string::npos) return std::string();
    size_t s0 = log.rfind(" in ", q);
    return " @" + log.substr(s0 == std::string::npos ? q : s0, log.find('\n', q) - (s0 == std::string::npos ? q : s0));
  };
  if ((p = log.find("ThreadSanitizer: ")) != std::string::npos) return (log.substr(p, log.find('\n', p) - p) + frame(p)).substr(0, 220);
  if ((p = log.find("ERROR: AddressSanitizer: ")) != std::string::npos) return (log.substr(p, log.find('\n', p) - p) + frame(p)).substr(0, 200);
  if ((p = log.find("runtime error: ")) != std::string::npos) return "ubsan: " + log.substr(p, log.find('\n', p) - p).substr(0, 200);
  if (WIFSIGNALED(status) && WTERMSIG(status) == SIGALRM) return "HANG: no result within " + std::to_string(g_timeout) + " s";
  if (WIFSIGNALED(status)) return "killed by signal " + std::to_string(WTERMSIG(status)) + " without a message";
  return "exit status " + std::to_string(WEXITSTATUS(status)) + " without a message";
}

// Rerun up to `tries` times (a concurrent input may not fail every time) and describe the first failure seen ("" = it did not fail).
std::string signature(const Bytes &in, const std::string &tmp, std::string *full = nullptr, int tries = 1) {
  for (int t = 0; t < tries; t++) {
    const RunResult rr = run_one(in, tmp.c_str());
    if (!rr.crashed) continue;
    const std::string log = slurp(tmp.c_str());
    if (full) *full = log;
    return describe(log, rr.status);
  }
  return "";
}

Bytes mutate(const Bytes &a, const std::vector<Bytes> &corpus) {
  Bytes b = a;
  const int rounds = 1 + int(rng() % 4);
  for (int k = 0; k < rounds; k++) {
    const int m = int(rng() % 9);
    if (b.empty()) b.push_back(uint8_t(rng()));
    const size_t pos = rng() % b.size();
    switch (m) {
      case 0: b[pos] ^= uint8_t(1u << (rng() % 8)); break;
      case 1: b[pos] = uint8_t(rng()); break;
      case 2: b[pos] = uint8_t(b[pos] + int(rng() % 33) - 16); break;
      case 3: { const uint8_t iv[] = {0, 1, 2, 16, 127, 128, 240, 255}; b[pos] = iv[rng() % 8]; break; }
      case 4: if (b.size() < 2048) { const size_t n = 1 + rng() % 8; for (size_t i = 0; i < n; i++) b.insert(b.begin() + pos, uint8_t(rng())); } break;
      case 5: if (b.size() > 4) { const size_t n = std::min<size_t>(1 + rng() % 16, b.size() - pos); b.erase(b.begin() + pos, b.begin() + pos + n); } break;
      case 6: if (b.size() < 2000) { const size_t n = std::min<size_t>(1 + rng() % 32, b.size() - pos); Bytes chunk(b.begin() + pos, b.begin() + pos + n); b.insert(b.begin() + rng() % b.size(), chunk.begin(), chunk.end()); } break;
      case 7: if (corpus.size() > 1) { const Bytes &o = corpus[rng() % corpus.size()]; if (!o.empty()) { const size_t from = rng() % o.size(), n = std::min<size_t>(1 + rng() % 64, o.size() - from); if (b.size() + n < 2048) b.insert(b.begin() + pos, o.begin() + from, o.begin() + from + n); } } break;
      case 8: if (b.size() < 2040) { b.insert(b.begin() + pos, uint8_t(rng() % 16)); } break;     // an op byte
    }
  }
  if (b.size() > 2048) b.resize(2048);
  return b;
}

Bytes minimise(Bytes in, const std::string &sig, const std::string &tmp, double budget_s) {
  const auto t0 = std::chrono::steady_clock::now();
  auto over = [&] { return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count() > budget_s; };
  auto still = [&](const Bytes &c) { return signature(c, tmp, nullptr, 3) == sig; };
  for (size_t chunk = in.size() / 2; chunk >= 1 && !over(); chunk /= 2) {
    for (size_t pos = 0; pos + chunk <= in.size() && !over();) {
      Bytes c(in.begin(), in.begin() + pos); c.insert(c.end(), in.begin() + pos + chunk, in.end());
      if (!c.empty() && still(c)) in = c; else pos += chunk;
    }
    if (chunk == 1) break;
  }
  for (size_t i = 0; i < in.size() && !over(); i++) {       // simplify the bytes that remain
    if (in[i] == 0) continue;
    Bytes c = in; c[i] = 0;
    if (still(c)) in = c;
  }
  return in;
}

void write_file(const std::string &path, const Bytes &b) { FILE *f = std::fopen(path.c_str(), "wb"); if (f) { std::fwrite(b.data(), 1, b.size(), f); std::fclose(f); } }
Bytes read_file(const std::string &path) { Bytes b; FILE *f = std::fopen(path.c_str(), "rb"); if (!f) return b; int c; while ((c = std::fgetc(f)) != EOF) b.push_back(uint8_t(c)); std::fclose(f); return b; }
std::vector<std::string> list_dir(const std::string &d) {
  std::vector<std::string> out; DIR *dp = opendir(d.c_str()); if (!dp) return out;
  while (dirent *e = readdir(dp)) if (e->d_name[0] != '.') out.push_back(d + "/" + e->d_name);
  closedir(dp); std::sort(out.begin(), out.end()); return out;
}
}  // namespace

int main(int argc, char **argv) {
  std::string out = "fuzz_out", seeds;
  int seconds = 60; uint64_t rseed = 1; bool replay = false; std::string replay_file; int ep_stress = 0;
  for (int i = 1; i < argc; i++) {
    const std::string a = argv[i];
    if (a == "-o" && i + 1 < argc) out = argv[++i];
    else if (a == "-s" && i + 1 < argc) seeds = argv[++i];
    else if (a == "-n" && i + 1 < argc) seconds = std::atoi(argv[++i]);
    else if (a == "-t" && i + 1 < argc) g_timeout = std::atoi(argv[++i]);
    else if (a == "-S" && i + 1 < argc) rseed = std::strtoull(argv[++i], nullptr, 10);
    else if (a == "-r") g_reach = true;
    else if (a == "-p") g_persist_eq = true;
    else if (a == "-F") g_faithful = false;
    else if (a == "-R" && i + 1 < argc) { replay = true; replay_file = argv[++i]; }
    else if (a == "-E" && i + 1 < argc) ep_stress = std::atoi(argv[++i]);
    else { std::fprintf(stderr, "usage: %s [-o OUT] [-s SEEDDIR] [-n SECONDS] [-t TIMEOUT] [-S RNGSEED] [-r] [-p] [-F] [-R FILE (replay one input with a trace)] [-E SECONDS (entry-point race stress, no fuzzing)]\n", argv[0]); return 2; }
  }
  if (ep_stress) return run_ep_stress(ep_stress, rseed);
  g_map = static_cast<uint8_t *>(mmap(nullptr, MAP_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0));
  rng.seed(rseed);
  if (replay) {
    g_trace = true;
    const Bytes in = read_file(replay_file);
    std::fprintf(stderr, "replaying %zu bytes\n", in.size());
    run_target(in.data(), in.size());
    std::fprintf(stderr, "no finding\n");
    return 0;
  }
  mkdir(out.c_str(), 0755);
  mkdir((out + "/corpus").c_str(), 0755);
  mkdir((out + "/findings").c_str(), 0755);
  std::memset(virgin, 0xFF, sizeof virgin);
  const std::string tmp = out + "/.stderr";
  g_live = out + "/.live";
  std::vector<Bytes> corpus;
  std::map<std::string, int> found;     // signature -> count
  size_t execs = 0, crashes = 0;
  auto t0 = std::chrono::steady_clock::now();
  auto elapsed = [&] { return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count(); };

  auto handle = [&](const Bytes &in, const RunResult &r) {
    if (!r.crashed) {
      if (r.new_cov) { corpus.push_back(in); write_file(out + "/corpus/id" + std::to_string(corpus.size()) + ".bin", in); }
      return;
    }
    crashes++;
    const std::string first_log = slurp(g_live.c_str());
    const std::string first_sig = describe(first_log, r.status);
    std::string full;
    const std::string again = signature(in, tmp, &full, 6);
    const bool flaky = again.empty();
    const std::string sig = flaky ? "FLAKY (did not repeat in 6 reruns) " + first_sig : first_sig;
    if (found[sig]++) return;
    if (flaky) full = first_log;
    std::printf("[%6.0fs] NEW FINDING: %s  (%zu bytes) - minimising\n", elapsed(), sig.c_str(), in.size());
    std::fflush(stdout);
    const Bytes small = flaky ? in : minimise(in, first_sig, tmp, 120);
    std::string log = flaky ? first_log : "";
    if (!flaky && signature(small, tmp, &log, 6).empty()) log = first_log;
    const std::string base = out + "/findings/f" + std::to_string(found.size());
    write_file(base + ".bin", small);
    FILE *f = std::fopen((base + ".txt").c_str(), "w");
    if (f) { std::fprintf(f, "%s\ninput: %zu bytes (from %zu)\n\n%s\n", sig.c_str(), small.size(), in.size(), log.substr(0, 6000).c_str()); std::fclose(f); }
    std::printf("           minimised to %zu bytes: %s.bin / .txt\n", small.size(), base.c_str());
    std::fflush(stdout);
  };

  std::vector<std::string> files = list_dir(out + "/corpus");
  if (!seeds.empty()) for (const auto &f : list_dir(seeds)) files.push_back(f);
  for (const auto &f : files) { const Bytes b = read_file(f); if (b.empty()) continue; execs++; handle(b, run_one(b, nullptr)); }
  if (corpus.empty()) { corpus.push_back(Bytes{2, 6, 8, 1, 0, 0, 0, 10, 20, 0, 30, 40, 3, 0, 0, 3, 5, 7}); }
  std::printf("start: %zu corpus inputs from %zu files\n", corpus.size(), files.size());
  size_t last_report = 0;
  while (elapsed() < seconds) {
    const size_t pick = (rng() % 3 == 0) ? rng() % corpus.size() : corpus.size() - 1 - rng() % std::min<size_t>(corpus.size(), 16);
    const Bytes in = mutate(corpus[pick], corpus);
    execs++;
    handle(in, run_one(in, nullptr));
    if (execs - last_report >= 2000) {
      last_report = execs;
      size_t seen = 0; for (size_t i = 0; i < MAP_SIZE; i++) seen += virgin[i] != 0xFF;
      std::printf("[%6.0fs] execs %zu (%.0f/s)  corpus %zu  edges seen %zu  crashing inputs %zu  distinct findings %zu\n", elapsed(), execs, execs / std::max(1.0, elapsed()), corpus.size(), seen, crashes, found.size());
      std::fflush(stdout);
    }
  }
  std::printf("done: %zu execs, corpus %zu, %zu crashing inputs, %zu distinct findings\n", execs, corpus.size(), crashes, found.size());
  for (const auto &kv : found) std::printf("  %6d x %s\n", kv.second, kv.first.c_str());
  return 0;
}
