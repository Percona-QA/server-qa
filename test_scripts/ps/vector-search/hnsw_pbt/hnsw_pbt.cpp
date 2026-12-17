// Copyright (c) 2026 Percona LLC
// Spike: property-based testing of vector-common/hnsw.h WITHOUT a server.
//
// Property under test (the one the known graph-quality problems violate): every node that was inserted is reachable from the
// entry point through layer-0 neighbour edges.  The graph is read back through a recording persistor (the same
// idea as unittest/gunit/hnsw_test_utils.h), so no private member of HNSW is touched.
//
// Modes:
//   ticket            rebuild a previously reported table (8-dim, RAND(n..n+7), ids 1..N) and report unreachable ids
//   search            scan dataset families x sizes x seeds, print how often the property fails
//   shrink <family>   find the first failing dataset of a family and shrink it (rows, then dimensions, then values)
//
// Build:  see build.sh      Run:  ./hnsw_pbt ticket | search | shrink lattice
#include <algorithm>
#include <atomic>
#include <chrono>
#include <mutex>
#include <thread>
#include <cmath>
#include <cstdio>
#include <cstdlib>
#include <functional>
#include <map>
#include <random>
#include <string>
#include <unordered_map>
#include <unordered_set>
#include <vector>

#include "vector-common/hnsw.h"

namespace {

// ---- minimal stand-ins for the server-side pieces hnsw.h is templated on --------------------------------------
class Arena {
 public:
  void *allocate(size_t n) {
    void *p = std::malloc(n);
    blocks_.push_back(p);
    return p;
  }
  ~Arena() {
    for (void *p : blocks_) std::free(p);
  }

 private:
  std::vector<void *> blocks_;
};

struct StoredNode {
  uint8_t layer = 0;
  std::vector<float> vec;
  std::vector<uint64_t> neighbor_ids;  // (layer + 2) * M slots, layer 0 LAST, 0 = empty
};

struct Recorder {
  struct Context {
    size_t dims = 0;
    std::unordered_map<uint64_t, StoredNode> nodes;
    uint64_t entry_point = 0;
  };
  template <typename NeighborIds>
  HnswResult insert_cb(Context *c, uint64_t id, uint64_t, const char *q, uint8_t layer, NeighborIds nb) {
    StoredNode &r = c->nodes[id];
    r.layer = layer;
    r.vec.assign(reinterpret_cast<const float *>(q), reinterpret_cast<const float *>(q) + c->dims);
    r.neighbor_ids.assign(nb.begin(), nb.end());
    return HNSW_SUCCESS;
  }
  template <typename NeighborIds>
  HnswResult update_neighbors_cb(Context *c, uint64_t id, NeighborIds nb) {
    c->nodes.at(id).neighbor_ids.assign(nb.begin(), nb.end());
    return HNSW_SUCCESS;
  }
  HnswResult update_entry_point_cb(Context *c, uint64_t id) {
    c->entry_point = id;
    return HNSW_SUCCESS;
  }
  template <typename Hnsw>
  HnswResult load_node_cb(Context *, Hnsw &, typename Hnsw::LoadNodeHandle) {
    return HNSW_ERROR_CB;  // never needed: the whole graph stays in memory
  }
};

using Graph = HNSW<Arena, Recorder, std::mt19937>;

double l2(const char *a, const char *b, uint32_t d) {
  const float *x = reinterpret_cast<const float *>(a), *y = reinterpret_cast<const float *>(b);
  double s = 0;
  for (uint32_t i = 0; i < d; i++) {
    const double t = double(x[i]) - double(y[i]);
    s += t * t;
  }
  return std::sqrt(s);
}

// ---- datasets -------------------------------------------------------------------------------------------------
using Data = std::vector<std::vector<float>>;

// MySQL's RAND(seed), verified against the server for RAND(1,2,3,512,513).
std::vector<double> mysql_rand(uint32_t n, int count) {
  const uint32_t mx = 0x3FFFFFFF;
  uint32_t s1 = uint32_t(n * 0x10001u + 55555555u) % mx, s2 = uint32_t(n * 0x10000001u) % mx;
  std::vector<double> out;
  for (int i = 0; i < count; i++) {
    s1 = uint32_t((uint64_t(s1) * 3 + s2) % mx);
    s2 = uint32_t((uint64_t(s1) + s2 + 33) % mx);
    out.push_back(double(s1) / mx);
  }
  return out;
}

struct Spec {
  std::string family;
  size_t n, d;
  uint32_t seed;
};

Data make_data(const Spec &s) {
  std::mt19937 g(s.seed);
  std::uniform_real_distribution<double> u(0, 1);
  std::normal_distribution<double> gauss(0, 1);
  Data out(s.n, std::vector<float>(s.d));
  if (s.family == "uniform") {
    for (auto &v : out) for (auto &x : v) x = float(u(g));
  } else if (s.family == "ticket-lattice") {  // exactly a previously reported table: component i of row n is RAND(n + i)
    for (size_t n = 1; n <= s.n; n++) {
      for (size_t i = 0; i < s.d; i++) out[n - 1][i] = float(mysql_rand(uint32_t(n + i), 1)[0]);
    }
  } else if (s.family == "lattice") {  // generic version of the ticket's shape: component i of row n is frac(a*(n+i)+b)
    const double a = u(g), b = u(g);
    for (size_t n = 1; n <= s.n; n++) for (size_t i = 0; i < s.d; i++) { const double x = a * double(n + i) + b; out[n - 1][i] = float(x - std::floor(x)); }
  } else if (s.family == "line") {
    std::vector<double> dir(s.d), c0(s.d);
    for (auto &x : dir) x = u(g) * 2 - 1;
    for (auto &x : c0) x = u(g);
    for (size_t n = 0; n < s.n; n++) for (size_t i = 0; i < s.d; i++) out[n][i] = float(c0[i] + double(n) / s.n * dir[i]);
  } else if (s.family.rfind("clusters", 0) == 0) {  // clusters<k>: k tight clusters (sigma 1e-3), distinct points
    const size_t k = std::atoi(s.family.c_str() + 8);
    std::vector<std::vector<double>> ctr(k, std::vector<double>(s.d));
    for (auto &c : ctr) for (auto &x : c) x = u(g);
    for (size_t n = 0; n < s.n; n++) for (size_t i = 0; i < s.d; i++) out[n][i] = float(ctr[n % k][i] + gauss(g) * 1e-3);
  } else if (s.family.rfind("dups", 0) == 0) {  // dups<c>: every vector appears c times, shuffled
    const size_t c = std::atoi(s.family.c_str() + 4);
    Data base(std::max<size_t>(1, s.n / c), std::vector<float>(s.d));
    for (auto &v : base) for (auto &x : v) x = float(u(g));
    for (size_t n = 0; n < s.n; n++) out[n] = base[n % base.size()];
    std::shuffle(out.begin(), out.end(), g);
  } else {
    std::fprintf(stderr, "unknown family %s\n", s.family.c_str());
    std::exit(2);
  }
  return out;
}


// ---- concurrent variant: what the server's bulk build does (parallel scan threads, one shared graph, no persistence) ----
class MtArena {
 public:
  void *allocate(size_t n) { void *p = std::malloc(n); std::lock_guard<std::mutex> g(mu_); blocks_.push_back(p); return p; }
  ~MtArena() { for (void *p : blocks_) std::free(p); }
 private:
  std::mutex mu_;
  std::vector<void *> blocks_;
};
struct NullPersistor {
  struct Context {};
  template <typename N> HnswResult insert_cb(Context *, uint64_t, uint64_t, const char *, uint8_t, N) { return HNSW_SUCCESS; }
  template <typename N> HnswResult update_neighbors_cb(Context *, uint64_t, N) { return HNSW_SUCCESS; }
  HnswResult update_entry_point_cb(Context *, uint64_t) { return HNSW_SUCCESS; }
  template <typename H> HnswResult load_node_cb(Context *, H &, typename H::LoadNodeHandle) { return HNSW_ERROR_CB; }
};
struct MtRng {  // thread-safe by construction, like the server's ut::random_64 wrapper: one engine per thread
  using result_type = uint64_t;
  explicit MtRng(uint32_t = 42) {}
  static constexpr result_type min() { return 0; }
  static constexpr result_type max() { return ~uint64_t(0); }
  result_type operator()() { thread_local std::mt19937_64 e{std::random_device{}()}; return e(); }
};
using MtGraph = HNSW<MtArena, NullPersistor, MtRng>;

// Insert `data` (ids 1..n) with T threads; threads take `range` consecutive rows at a time from a shared counter.
// Returns the number of rows whose own vector (k=1, ef_search) does not return the row.
size_t build_concurrent(const Data &data, size_t M, size_t ef, size_t T, size_t range, size_t probe_ef) {
  const size_t d = data[0].size();
  MtGraph g(uint32_t(d), l2, M, ef, 42);
  NullPersistor::Context pc;
  std::atomic<size_t> next{0};
  auto worker = [&]() {
    for (;;) {
      const size_t lo = next.fetch_add(range);
      if (lo >= data.size()) return;
      for (size_t i = lo; i < std::min(lo + range, data.size()); i++) {
        if (g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &pc) != HNSW_SUCCESS) { std::fprintf(stderr, "insert failed\n"); std::exit(3); }
      }
    }
  };
  std::vector<std::thread> th;
  for (size_t t = 0; t < T; t++) th.emplace_back(worker);
  for (auto &t : th) t.join();
  size_t miss = 0;
  for (size_t i = 0; i < data.size(); i++) {
    auto r = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 1, probe_ef, &pc);
    if (r.first != HNSW_SUCCESS || r.second.empty() || r.second[0].id != i + 1) miss++;
  }
  return miss;
}


// Recorder behind one mutex so the concurrent build can also be checked for layer-0 reachability (BFS), not only by search.
struct LockedRecorder {
  using Context = Recorder::Context;
  std::mutex mu;
  Recorder r;
  template <typename N> HnswResult insert_cb(Context *c, uint64_t id, uint64_t pk, const char *q, uint8_t l, N nb) { std::lock_guard<std::mutex> g(mu); return r.insert_cb(c, id, pk, q, l, nb); }
  template <typename N> HnswResult update_neighbors_cb(Context *c, uint64_t id, N nb) { std::lock_guard<std::mutex> g(mu); return r.update_neighbors_cb(c, id, nb); }
  HnswResult update_entry_point_cb(Context *c, uint64_t id) { std::lock_guard<std::mutex> g(mu); return r.update_entry_point_cb(c, id); }
  template <typename H> HnswResult load_node_cb(Context *, H &, typename H::LoadNodeHandle) { return HNSW_ERROR_CB; }
};
using LockedGraph = HNSW<MtArena, LockedRecorder, MtRng>;

struct ConcResult { size_t unreachable, self_miss, zero_inbound; };
ConcResult build_concurrent_checked(const Data &data, size_t M, size_t ef, size_t T, size_t range, size_t probe_ef) {
  const size_t d = data[0].size();
  LockedGraph g(uint32_t(d), l2, M, ef, 42);
  Recorder::Context ctx; ctx.dims = d;
  std::atomic<size_t> next{0}, seqno{0};
  std::vector<size_t> s0(data.size() + 2, 0), s1(data.size() + 2, 0), thr(data.size() + 2, 0);
  std::atomic<size_t> tid_gen{0};
  std::mutex serialise;
  auto worker = [&]() {
    const size_t me = ++tid_gen;
    for (;;) {
      const size_t lo = next.fetch_add(range);
      if (lo >= data.size()) return;
      for (size_t i = lo; i < std::min(lo + range, data.size()); i++)
      {
        std::unique_lock<std::mutex> ser(serialise, std::defer_lock);
        if (std::getenv("CONC_SERIALISE")) ser.lock();  // control: same threads and order, but one insert at a time
        thr[i + 1] = me; s0[i + 1] = ++seqno;
        if (g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) { std::fprintf(stderr, "insert failed\n"); std::exit(3); }
        s1[i + 1] = ++seqno;
      }
    }
  };
  std::vector<std::thread> th;
  for (size_t t = 0; t < T; t++) th.emplace_back(worker);
  for (auto &t : th) t.join();
  ConcResult out{0, 0, 0};
  std::vector<uint64_t> todo{ctx.entry_point};
  std::unordered_map<uint64_t, bool> seen{{ctx.entry_point, true}};
  while (!todo.empty()) {
    const uint64_t id = todo.back(); todo.pop_back();
    const StoredNode &n = ctx.nodes.at(id);
    for (size_t s = size_t(n.layer) * M; s < size_t(n.layer) * M + 2 * M && s < n.neighbor_ids.size(); s++) {
      const uint64_t nb = n.neighbor_ids[s];
      if (nb && !seen[nb]) { seen[nb] = true; todo.push_back(nb); }
    }
  }
  std::vector<size_t> lost;
  for (size_t i = 1; i <= data.size(); i++) if (!seen.count(i)) { out.unreachable++; lost.push_back(i); }
  {
    std::vector<uint32_t> in(data.size() + 2, 0);
    for (auto &kv : ctx.nodes) { const StoredNode &o = kv.second; for (size_t t = size_t(o.layer) * M; t < size_t(o.layer) * M + 2 * M && t < o.neighbor_ids.size(); t++) if (o.neighbor_ids[t]) in[o.neighbor_ids[t]]++; }
    for (size_t i = 1; i <= data.size(); i++) if (in[i] == 0) out.zero_inbound++;
  }
  if (std::getenv("CONC_DUMP") && !lost.empty()) {  // run-length view of the lost ids: islands or scattered nodes?
    std::printf("\n    lost ids as runs [first..last]:");
    size_t shown = 0, runs = 0;
    for (size_t a = 0; a < lost.size();) { size_t b = a; while (b + 1 < lost.size() && lost[b + 1] == lost[b] + 1) b++; runs++; if (shown++ < 24) std::printf(" [%zu..%zu]", lost[a], lost[b]); a = b + 1; }
    std::printf("  (%zu runs, %zu ids)\n    ", runs, lost.size());
  }
  if (std::getenv("CONC_WHY") && !lost.empty()) {  // chronology of the first lost nodes
    auto info = [&](uint64_t id) { std::printf("%llu(T%zu s%zu-%zu)", (unsigned long long)id, thr[id], s0[id], s1[id]); };
    for (size_t k = 0; k < std::min<size_t>(3, lost.size()); k++) {
      const uint64_t L = lost[k]; const StoredNode &n = ctx.nodes.at(L);
      std::printf("\n  LOST "); info(L); std::printf(" layer %u\n    its own neighbours (layer 0):", n.layer);
      for (size_t sl = size_t(n.layer) * M; sl < size_t(n.layer) * M + 2 * M && sl < n.neighbor_ids.size(); sl++) if (n.neighbor_ids[sl]) { std::printf(" "); info(n.neighbor_ids[sl]); }
      std::printf("\n    inbound edges from:");
      size_t inb = 0;
      for (auto &kv : ctx.nodes) { const StoredNode &o = kv.second; for (size_t sl = size_t(o.layer) * M; sl < size_t(o.layer) * M + 2 * M && sl < o.neighbor_ids.size(); sl++) if (o.neighbor_ids[sl] == L) { std::printf(" "); info(kv.first); inb++; } }
      std::printf("%s\n", inb ? "" : " (none)");
      for (int64_t dd : {1, 2}) { const uint64_t X = L + dd; if (!ctx.nodes.count(X)) continue; const StoredNode &xn = ctx.nodes.at(X);
        std::printf("    node L+%lld = ", (long long)dd); info(X); std::printf(" layer %u, first 10 layer-0 neighbours:", xn.layer);
        size_t c = 0; for (size_t sl = size_t(xn.layer) * M; sl < size_t(xn.layer) * M + 2 * M && sl < xn.neighbor_ids.size() && c < 10; sl++) if (xn.neighbor_ids[sl]) { std::printf(" %llu", (unsigned long long)xn.neighbor_ids[sl]); c++; }
        std::printf("  [total %zu]\n", (size_t)std::count_if(xn.neighbor_ids.begin() + size_t(xn.layer) * M, xn.neighbor_ids.begin() + std::min(xn.neighbor_ids.size(), size_t(xn.layer) * M + 2 * M), [](uint64_t v) { return v != 0; })); }
      std::printf("    nearest ids in line order:");
      for (int64_t d2 = -3; d2 <= 3; d2++) if (d2 && int64_t(L) + d2 >= 1 && size_t(int64_t(L) + d2) <= data.size()) { std::printf(" "); info(uint64_t(int64_t(L) + d2)); }
      std::printf("\n");
    }
  }
  for (size_t i = 0; i < data.size(); i++) {
    auto r = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 1, probe_ef, &ctx);
    if (r.first != HNSW_SUCCESS || r.second.empty() || r.second[0].id != i + 1) out.self_miss++;
  }
  return out;
}


// ---- persist-and-reload checks -----------------------------------------------------------------------------------
// A persistor that keeps every node AND an ordered log of every write, and that can really reload (load_node_cb follows the
// contract documented in hnsw.h: load_set_layer, load_set_vec, load_set_base_pk, load_node_neighbors).  base_pk == id here.
struct LogEntry { int kind; uint64_t id; uint8_t layer; std::vector<float> vec; std::vector<uint64_t> nb; };  // kind 0 insert, 1 neighbours, 2 entry point
struct RelPersistor {
  struct Context {
    size_t dims = 0;
    std::unordered_map<uint64_t, StoredNode> nodes;
    uint64_t entry_point = 0;
    std::vector<LogEntry> log;
    bool keep_log = false;
    std::mutex mu;
    std::atomic<size_t> loads{0};
    std::unordered_set<uint64_t> not_found;  // fault injection: load_node_cb says HNSW_NOT_FOUND for these ids
    size_t fail_every = 0;                   // fault injection: every Nth load_node_cb call fails once with HNSW_ERROR_CB
    std::atomic<size_t> load_calls{0};
    std::unordered_set<uint64_t> fail_insert;   // fault injection: insert_cb for these ids fails with HNSW_ERROR_CB and stores nothing (the aux row insert failed)
    std::atomic<size_t> not_found_returned{0};
    Context() = default;
    Context(const Context &o) : dims(o.dims), nodes(o.nodes), entry_point(o.entry_point) {}  // a reloaded copy: no log, no faults
  };
  template <typename N> HnswResult insert_cb(Context *c, uint64_t id, uint64_t, const char *q, uint8_t layer, N nb) {
    std::lock_guard<std::mutex> g(c->mu);
    if (c->fail_insert.count(id)) return HNSW_ERROR_CB;
    StoredNode &r = c->nodes[id];
    r.layer = layer;
    r.vec.assign(reinterpret_cast<const float *>(q), reinterpret_cast<const float *>(q) + c->dims);
    r.neighbor_ids.assign(nb.begin(), nb.end());
    if (c->keep_log) c->log.push_back({0, id, layer, r.vec, r.neighbor_ids});
    return HNSW_SUCCESS;
  }
  template <typename N> HnswResult update_neighbors_cb(Context *c, uint64_t id, N nb) {
    std::lock_guard<std::mutex> g(c->mu);
    c->nodes.at(id).neighbor_ids.assign(nb.begin(), nb.end());
    if (c->keep_log) c->log.push_back({1, id, 0, {}, c->nodes.at(id).neighbor_ids});
    return HNSW_SUCCESS;
  }
  HnswResult update_entry_point_cb(Context *c, uint64_t id) {
    std::lock_guard<std::mutex> g(c->mu);
    c->entry_point = id;
    if (c->keep_log) c->log.push_back({2, id, 0, {}, {}});
    return HNSW_SUCCESS;
  }
  template <typename H> HnswResult load_node_cb(Context *c, H &h, typename H::LoadNodeHandle handle) {
    const uint64_t id = h.load_node_id(handle);
    const size_t call = ++c->load_calls;
    if (c->fail_every && call % c->fail_every == 0) return HNSW_ERROR_CB;
    StoredNode n;
    {
      std::lock_guard<std::mutex> g(c->mu);
      c->loads++;
      if (c->not_found.count(id)) return HNSW_NOT_FOUND;
      auto it = c->nodes.find(id);
      if (it == c->nodes.end()) { c->not_found_returned++; return HNSW_NOT_FOUND; }
      n = it->second;
    }
    h.load_set_layer(handle, n.layer);
    h.load_set_vec(handle, reinterpret_cast<const char *>(n.vec.data()));
    h.load_set_base_pk(handle, id);
    return h.load_node_neighbors(handle, n.neighbor_ids);
  }
};
using RGraph = HNSW<MtArena, RelPersistor, std::mt19937>;
using RGraphMt = HNSW<MtArena, RelPersistor, MtRng>;

// BFS over the PERSISTED layer-0 lists: nodes present but not reachable from the entry point, and neighbour ids that name no stored node.
struct PersistedStats { size_t nodes = 0, unreachable = 0, dangling = 0, layer_viol = 0; bool entry_ok = false; };  // layer_viol: an edge at layer l (>=1) whose target's top layer is below l
PersistedStats persisted_stats(const std::unordered_map<uint64_t, StoredNode> &nodes, uint64_t ep, size_t M) {
  PersistedStats st; st.nodes = nodes.size(); st.entry_ok = nodes.count(ep) > 0;
  for (const auto &kv : nodes) {   // layer invariant, whatever is reachable: layer l (>=1) of a node lives at slots [(top-l)*M, (top-l)*M + M)
    const StoredNode &n = kv.second;
    for (size_t l = 1; l <= n.layer; l++) for (size_t sl = (size_t(n.layer) - l) * M; sl < (size_t(n.layer) - l) * M + M && sl < n.neighbor_ids.size(); sl++) {
      const uint64_t nb = n.neighbor_ids[sl]; if (!nb) continue;
      auto it = nodes.find(nb); if (it != nodes.end() && it->second.layer < l) st.layer_viol++;
    }
  }
  if (!st.entry_ok) return st;
  std::unordered_set<uint64_t> seen{ep};
  std::vector<uint64_t> todo{ep};
  while (!todo.empty()) {
    const uint64_t id = todo.back(); todo.pop_back();
    const StoredNode &n = nodes.at(id);
    for (size_t sl = size_t(n.layer) * M; sl < size_t(n.layer) * M + 2 * M && sl < n.neighbor_ids.size(); sl++) {
      const uint64_t nb = n.neighbor_ids[sl];
      if (!nb) continue;
      if (!nodes.count(nb)) { st.dangling++; continue; }
      if (seen.insert(nb).second) todo.push_back(nb);
    }
  }
  st.unreachable = nodes.size() - seen.size();
  return st;
}

static bool g_crash_verbose = false;
template <typename G>
size_t own_vector_misses(G &g, typename RelPersistor::Context &ctx, const Data &data, const std::vector<size_t> &rows, size_t ef_search, size_t *errors = nullptr) {
  size_t miss = 0;
  for (size_t i : rows) {
    auto r = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 1, ef_search, &ctx);
    if (r.first != HNSW_SUCCESS) { if (errors) (*errors)++; miss++; continue; }
    // a miss = nothing returned, or the best hit is not an identical vector (with exact duplicates ANY copy is a correct answer)
    if (r.second.empty() || data[r.second[0].id - 1] != data[i]) miss++;
  }
  return miss;
}
std::vector<size_t> sample_rows(size_t n, size_t cap) { std::vector<size_t> v; const size_t step = std::max<size_t>(1, n / cap); for (size_t i = 0; i < n; i += step) v.push_back(i); return v; }

// P1: build, reload a fresh graph from the stored state, and compare. Searches must return identical hit lists, and every node the
// reloaded graph loads must carry exactly the stored neighbour list.
struct RoundTrip { size_t g1_miss, g2_miss, result_diff, queries, loaded, list_diff, errors; bool init_ok; };
RoundTrip check_roundtrip(const Data &data, size_t M, size_t ef, uint32_t seed) {
  RelPersistor::Context ctx1; ctx1.dims = data[0].size();
  RGraph g1(uint32_t(ctx1.dims), l2, M, ef, seed);
  for (size_t i = 0; i < data.size(); i++) if (g1.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx1) != HNSW_SUCCESS) std::exit(3);
  RelPersistor::Context ctx2(ctx1);
  RGraph g2(uint32_t(ctx1.dims), l2, M, ef, seed);
  RoundTrip r{0, 0, 0, 0, 0, 0, 0, true};
  if (g2.init_from_entry_point(ctx1.entry_point, &ctx2) != HNSW_SUCCESS) { r.init_ok = false; return r; }
  const auto rows = sample_rows(data.size(), 1500);
  r.g1_miss = own_vector_misses(g1, ctx1, data, rows, 40);
  r.g2_miss = own_vector_misses(g2, ctx2, data, rows, 40, &r.errors);
  for (size_t i : rows) {
    auto a = g1.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &ctx1);
    auto b = g2.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &ctx2);
    r.queries++;
    if (a.first != b.first || a.second != b.second) r.result_diff++;
  }
  g2.for_each_node_sorted([&](uint64_t id, uint64_t, const char *, uint8_t, auto nbrs) -> HnswResult {
    r.loaded++;
    std::vector<uint64_t> mem; for (uint64_t x : nbrs) mem.push_back(x);
    if (mem != ctx1.nodes.at(id).neighbor_ids) r.list_diff++;
    return HNSW_SUCCESS;
  });
  return r;
}

// P2: build concurrently, then compare what was persisted with what is in memory (the code comments admit a persist-after-unlock race).
struct ConcPersist { size_t nodes, list_diff, mem_unreach, persisted_unreach, result_diff, queries, layer_viol; };
ConcPersist check_concurrent_persist(const Data &data, size_t M, size_t ef, size_t T, size_t range) {
  RelPersistor::Context ctx; ctx.dims = data[0].size();
  RGraphMt g(uint32_t(ctx.dims), l2, M, ef, 42);
  std::atomic<size_t> next{0};
  auto worker = [&]() { for (;;) { const size_t lo = next.fetch_add(range); if (lo >= data.size()) return;
    for (size_t i = lo; i < std::min(lo + range, data.size()); i++) if (g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) std::exit(3); } };
  std::vector<std::thread> th; for (size_t t = 0; t < T; t++) th.emplace_back(worker); for (auto &t : th) t.join();
  ConcPersist r{0, 0, 0, 0, 0, 0, 0};
  std::unordered_map<uint64_t, StoredNode> mem;
  g.for_each_node_sorted([&](uint64_t id, uint64_t, const char *, uint8_t layer, auto nbrs) -> HnswResult {
    StoredNode n; n.layer = layer; for (uint64_t x : nbrs) n.neighbor_ids.push_back(x);
    r.nodes++; if (n.neighbor_ids != ctx.nodes.at(id).neighbor_ids) r.list_diff++;
    mem[id] = std::move(n); return HNSW_SUCCESS; });
  r.mem_unreach = persisted_stats(mem, ctx.entry_point, M).unreachable;
  { const PersistedStats ps = persisted_stats(ctx.nodes, ctx.entry_point, M); r.persisted_unreach = ps.unreachable; r.layer_viol = ps.layer_viol; }
  {  // does a restart change the answers?  10-NN lists from the live graph vs a graph reloaded from what was persisted
    RelPersistor::Context c2(ctx); RGraphMt g2(uint32_t(ctx.dims), l2, M, ef, 42);
    if (g2.init_from_entry_point(c2.entry_point, &c2) == HNSW_SUCCESS)
      for (size_t i : sample_rows(data.size(), 1000)) { r.queries++;
        auto a = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &ctx); auto b = g2.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &c2);
        if (a.first != b.first || a.second != b.second) r.result_diff++; }
  }
  return r;
}

// P3: build half, reload, insert the other half into the reloaded graph (inserts now lazily load nodes during neighbour search and
// reverse-link pruning); compare with simply continuing the first graph.
struct ReloadInsert { size_t cont_unreach, reload_unreach, cont_miss, reload_miss, reload_errors; bool init_ok; };
ReloadInsert check_reload_then_insert(const Data &data, size_t M, size_t ef, uint32_t seed) {
  const size_t half = data.size() / 2;
  RelPersistor::Context ctx; ctx.dims = data[0].size();
  RGraph g1(uint32_t(ctx.dims), l2, M, ef, seed);
  for (size_t i = 0; i < half; i++) if (g1.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) std::exit(3);
  RelPersistor::Context ctxA(ctx), ctxB(ctx);  // A: keep going on the same graph; B: reload into a fresh graph
  ReloadInsert r{0, 0, 0, 0, 0, true};
  for (size_t i = half; i < data.size(); i++) if (g1.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctxA) != HNSW_SUCCESS) std::exit(3);
  RGraph g2(uint32_t(ctx.dims), l2, M, ef, seed + 1000);
  if (g2.init_from_entry_point(ctxB.entry_point, &ctxB) != HNSW_SUCCESS) { r.init_ok = false; return r; }
  for (size_t i = half; i < data.size(); i++) if (g2.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctxB) != HNSW_SUCCESS) std::exit(3);
  r.cont_unreach = persisted_stats(ctxA.nodes, ctxA.entry_point, M).unreachable;
  r.reload_unreach = persisted_stats(ctxB.nodes, ctxB.entry_point, M).unreachable;
  const auto rows = sample_rows(data.size(), 1500);
  r.cont_miss = own_vector_misses(g1, ctxA, data, rows, 40);
  r.reload_miss = own_vector_misses(g2, ctxB, data, rows, 40, &r.reload_errors);
  return r;
}

// P4: crash at an arbitrary persistor write. Replay the first k writes into an empty store, reload, and ask whether every insert that had
// FINISHED before k can still find itself, compared with a crash exactly at the end of that insert (a clean boundary).
struct CrashRes { size_t points, entry_bad, dangling_max, extra_miss_total, extra_miss_worst, errors, init_fail, layer_viol_max; };
CrashRes check_crash_replay(const Data &data, size_t M, size_t ef, uint32_t seed, size_t npoints) {
  RelPersistor::Context ctx; ctx.dims = data[0].size(); ctx.keep_log = true;
  RGraph g1(uint32_t(ctx.dims), l2, M, ef, seed);
  std::vector<size_t> done_at;  // log size right after insert i returned
  for (size_t i = 0; i < data.size(); i++) { if (g1.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) std::exit(3); done_at.push_back(ctx.log.size()); }
  auto replay = [&](size_t k) { RelPersistor::Context c; c.dims = ctx.dims;
    for (size_t j = 0; j < k; j++) { const LogEntry &e = ctx.log[j];
      if (e.kind == 0) { StoredNode &n = c.nodes[e.id]; n.layer = e.layer; n.vec = e.vec; n.neighbor_ids = e.nb; }
      else if (e.kind == 1) { auto it = c.nodes.find(e.id); if (it != c.nodes.end()) it->second.neighbor_ids = e.nb; }
      else c.entry_point = e.id; }
    return c; };
  auto probe = [&](size_t k, size_t completed, size_t *errors, bool *init_ok) -> size_t {  // misses among the first `completed` rows
    RelPersistor::Context c = replay(k); *init_ok = true;
    if (c.entry_point == 0) return 0;
    RGraph g(uint32_t(ctx.dims), l2, M, ef, seed + 7);
    if (g.init_from_entry_point(c.entry_point, &c) != HNSW_SUCCESS) { *init_ok = false; return 0; }
    std::vector<size_t> rows; const size_t step = std::max<size_t>(1, completed / 150); for (size_t i = 0; i < completed; i += step) rows.push_back(i);
    return own_vector_misses(g, c, data, rows, 40, errors); };
  CrashRes r{0, 0, 0, 0, 0, 0, 0, 0};
  std::mt19937 rng(seed * 31 + 5);
  for (size_t p = 0; p < npoints; p++) {
    const size_t i = 20 + rng() % (data.size() - 21);                       // crash during insert number i (0-based)
    const size_t lo = done_at[i - 1], hi = done_at[i];
    if (hi - lo < 2) continue;
    const size_t k = lo + 1 + rng() % (hi - lo - 1);                        // strictly inside that insert's writes
    r.points++;
    RelPersistor::Context c = replay(k);
    const PersistedStats st = persisted_stats(c.nodes, c.entry_point, M);
    if (!st.entry_ok) r.entry_bad++;
    r.dangling_max = std::max(r.dangling_max, st.dangling); r.layer_viol_max = std::max(r.layer_viol_max, st.layer_viol);
    bool ok1, ok2; size_t e1 = 0, e2 = 0;
    const size_t mid = probe(k, i, &e1, &ok1), before = probe(lo, i, &e2, &ok2), after = probe(hi, i, &e2, &ok2);   // rows 0..i-1 had finished
    if (g_crash_verbose && mid > std::max(before, after)) {
      static bool printed = false;
      if (!printed) { printed = true;
        auto missing = [&](size_t kk) { RelPersistor::Context cc = replay(kk); RGraph g(uint32_t(ctx.dims), l2, M, ef, seed + 7); std::vector<size_t> out;
          if (cc.entry_point == 0 || g.init_from_entry_point(cc.entry_point, &cc) != HNSW_SUCCESS) return out;
          for (size_t j = 0; j < i; j++) { auto q = g.k_nn_search(reinterpret_cast<const char *>(data[j].data()), 1, 40, &cc); if (q.first != HNSW_SUCCESS || q.second.empty() || data[q.second[0].id - 1] != data[j]) out.push_back(j + 1); }
          return out; };
        const auto mm = missing(k), bb = missing(lo), aa = missing(hi);
        std::printf("  EXAMPLE: crash during insert of row %zu (the %zu-th of its %zu persistor writes, M=%zu); rows 1..%zu had finished\n", i + 1, k - lo, hi - lo, M, i);
        std::printf("    rows that cannot find themselves: before the insert %zu, after the insert %zu, at the crash %zu\n    only at the crash:", bb.size(), aa.size(), mm.size());
        for (size_t row : mm) if (std::find(bb.begin(), bb.end(), row) == bb.end() && std::find(aa.begin(), aa.end(), row) == aa.end()) std::printf(" %zu", row);
        std::printf("\n    writes of this insert (in order):");
        for (size_t j = lo; j < hi; j++) std::printf(" %s%llu%s", ctx.log[j].kind == 0 ? "new#" : ctx.log[j].kind == 1 ? "nb#" : "entry#", (unsigned long long)ctx.log[j].id, j == k - 1 ? "<-crash" : "");
        std::printf("\n"); }
    }
    r.errors += e1; if (!ok1) r.init_fail++;
    const size_t worst_clean = std::max(before, after);   // a COMPLETE insert may itself prune an old row's last edge; only count what a half-done insert adds
    if (mid > worst_clean) { r.extra_miss_total += mid - worst_clean; r.extra_miss_worst = std::max(r.extra_miss_worst, mid - worst_clean); }
  }
  return r;
}


// P5: faults while reloading. (a) every Nth load_node_cb fails once with HNSW_ERROR_CB: a retried search must give the fault-free answer.
// (b) some persisted nodes are missing (HNSW_NOT_FOUND, "never properly persisted"): searches and further inserts must complete and never name a missing id.
struct FaultRes { size_t queries, err_results, never_ok, diff_after_retry, nf_removed, nf_named, nf_errors, nf_insert_fail; };
FaultRes check_faults(const Data &data, size_t M, size_t ef, uint32_t seed) {
  RelPersistor::Context ctx1; ctx1.dims = data[0].size();
  RGraph g1(uint32_t(ctx1.dims), l2, M, ef, seed);
  for (size_t i = 0; i < data.size(); i++) if (g1.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx1) != HNSW_SUCCESS) std::exit(3);
  FaultRes r{0, 0, 0, 0, 0, 0, 0, 0};
  const auto rows = sample_rows(data.size(), 400);
  {  // (a)
    RelPersistor::Context c(ctx1); c.fail_every = 7;
    RGraph g2(uint32_t(ctx1.dims), l2, M, ef, seed);
    if (g2.init_from_entry_point(c.entry_point, &c) != HNSW_SUCCESS) { c.fail_every = 0; if (g2.init_from_entry_point(c.entry_point, &c) != HNSW_SUCCESS) return r; }
    for (size_t i : rows) {
      r.queries++;
      auto ref = g1.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &ctx1);
      bool ok = false; std::vector<RGraph::SearchHit> got;
      for (int attempt = 0; attempt < 400 && !ok; attempt++) { auto x = g2.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &c); if (x.first == HNSW_SUCCESS) { ok = true; got = x.second; } else r.err_results++; }
      if (!ok) r.never_ok++; else if (got != ref.second) r.diff_after_retry++;
    }
  }
  {  // (b)
    RelPersistor::Context c(ctx1);
    std::mt19937 rng(seed + 99); std::unordered_set<uint64_t> gone;
    for (size_t k = 0; k < std::max<size_t>(1, data.size() / 50); k++) { const uint64_t id = 1 + rng() % data.size(); if (id != c.entry_point) gone.insert(id); }
    for (uint64_t id : gone) c.nodes.erase(id);
    r.nf_removed = gone.size();
    RGraph g3(uint32_t(ctx1.dims), l2, M, ef, seed);
    if (g3.init_from_entry_point(c.entry_point, &c) != HNSW_SUCCESS) return r;
    for (size_t i : rows) {
      auto x = g3.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &c);
      if (x.first != HNSW_SUCCESS) { r.nf_errors++; continue; }
      for (auto &h : x.second) if (gone.count(h.id)) r.nf_named++;
    }
    for (size_t j = 0; j < 40; j++) { const size_t i = j * data.size() / 40; const uint64_t nid = data.size() + 1 + j;   // new rows after the damage
      if (g3.insert(nid, nid, reinterpret_cast<const char *>(data[i].data()), &c) != HNSW_SUCCESS) r.nf_insert_fail++; }
  }
  return r;
}


// P6: a failed insert. The aux row insert for some rows fails AFTER the node is linked into the in-memory graph (HNSW marks it NODE_FAILED); the
// other inserts carry on and keep persisting neighbour lists. Does the PERSISTED graph then name rows that do not exist? (The server treats
// a load that meets such an id as permanent corruption: HNSW_NOT_FOUND -> DB_INDEX_CORRUPT -> dict_set_corrupted.)
struct FailedInsert { size_t failed, dangling_refs, dangling_targets, targets_from_failed, searches, searches_hit, nf_events, nodes_naming; };
FailedInsert check_failed_insert(const Data &data, size_t M, size_t ef, uint32_t seed, size_t every, size_t T) {
  RelPersistor::Context ctx; ctx.dims = data[0].size();
  for (size_t i = every; i < data.size(); i += every) ctx.fail_insert.insert(i + 1);   // every Nth row's aux insert fails
  RGraphMt g(uint32_t(ctx.dims), l2, M, ef, seed);
  std::atomic<size_t> failed{0}, next{0};
  auto worker = [&]() { for (;;) { const size_t lo = next.fetch_add(64); if (lo >= data.size()) return;
    for (size_t i = lo; i < std::min(lo + 64, data.size()); i++) { const HnswResult rc = g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx); if (rc != HNSW_SUCCESS) failed++; } } };
  std::vector<std::thread> th; for (size_t t = 0; t < T; t++) th.emplace_back(worker); for (auto &t : th) t.join();
  FailedInsert r{failed.load(), 0, 0, 0, 0, 0, 0, 0};
  std::unordered_set<uint64_t> targets, naming;
  for (const auto &kv : ctx.nodes) for (uint64_t nb : kv.second.neighbor_ids) if (nb && !ctx.nodes.count(nb)) { r.dangling_refs++; targets.insert(nb); naming.insert(kv.first); }
  r.dangling_targets = targets.size(); r.nodes_naming = naming.size();
  for (uint64_t t : targets) if (ctx.fail_insert.count(t)) r.targets_from_failed++;
  // what a restart would do: reload and search; every search that walks to a dangling id would trip the server's "index corrupt" rule
  RelPersistor::Context c2(ctx); RGraphMt g2(uint32_t(ctx.dims), l2, M, ef, seed + 1);
  if (g2.init_from_entry_point(c2.entry_point, &c2) == HNSW_SUCCESS)
    for (size_t i : sample_rows(data.size(), 500)) { r.searches++; const size_t before = c2.not_found_returned; g2.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 10, 40, &c2); if (c2.not_found_returned > before) r.searches_hit++; }
  r.nf_events = c2.not_found_returned;
  return r;
}

// ---- the property ---------------------------------------------------------------------------------------------
constexpr size_t kDefaultM = 25, kDefaultEf = 200;  // the server's defaults: hnsw::default_M, default_ef_construction
struct Case {
  Data data;
  size_t M = kDefaultM, ef = kDefaultEf;
  size_t probe_ef = 0;  // >0: also run the self-search probe (k=1) at this ef_search
  uint32_t seed = 42;  // layer-assignment RNG seed; part of the case so shrinking is not defeated by RNG coupling
};

struct Built {
  Recorder::Context ctx;
  std::vector<uint64_t> unreachable;  // node ids not reachable from the entry point over layer-0 edges
  size_t edges0 = 0;
  size_t self_miss = 0;  // rows whose own vector does not return the row (k=1) at probe_ef
  std::vector<uint64_t> born_orphans;   // nodes with NO inbound layer-0 edge right after their own insert finished
  size_t zero_inbound = 0;              // nodes with no inbound layer-0 edge at the end
};

Built build(const Case &c) {
  const uint32_t rng_seed = c.seed;
  const Data &data = c.data;
  const size_t kM = c.M;
  Built b;
  const size_t d = data.empty() ? 1 : data[0].size();
  b.ctx.dims = d;
  Graph g(d, l2, c.M, c.ef, rng_seed);
  for (size_t i = 0; i < data.size(); i++) {
    const auto rc = g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &b.ctx);
    if (rc != HNSW_SUCCESS) { std::fprintf(stderr, "insert failed\n"); std::exit(3); }
    if (i > 0) {  // does anything point at the node we just inserted?  (its reverse links live in its neighbours' lists)
      const StoredNode &nn = b.ctx.nodes.at(i + 1);
      bool has_in = false;
      for (size_t sl = size_t(nn.layer) * kM; sl < size_t(nn.layer) * kM + 2 * kM && sl < nn.neighbor_ids.size() && !has_in; sl++) {
        const uint64_t nb = nn.neighbor_ids[sl];
        if (!nb) continue;
        const StoredNode &o = b.ctx.nodes.at(nb);
        for (size_t t = size_t(o.layer) * kM; t < size_t(o.layer) * kM + 2 * kM && t < o.neighbor_ids.size(); t++) if (o.neighbor_ids[t] == i + 1) { has_in = true; break; }
      }
      if (!has_in) b.born_orphans.push_back(i + 1);
    }
  }
  // BFS over layer-0 slots of every node (they are the LAST 2*M slots; lower layers come first).
  std::vector<uint64_t> todo{b.ctx.entry_point};
  std::unordered_map<uint64_t, bool> seen{{b.ctx.entry_point, true}};
  while (!todo.empty()) {
    const uint64_t id = todo.back();
    todo.pop_back();
    const StoredNode &n = b.ctx.nodes.at(id);
    for (size_t s = size_t(n.layer) * kM; s < size_t(n.layer) * kM + 2 * kM && s < n.neighbor_ids.size(); s++) {
      const uint64_t nb = n.neighbor_ids[s];
      if (nb == 0) continue;
      b.edges0++;
      if (!seen[nb]) { seen[nb] = true; todo.push_back(nb); }
    }
  }
  for (size_t i = 1; i <= data.size(); i++) if (!seen.count(i)) b.unreachable.push_back(i);
  {
    std::vector<uint32_t> in(data.size() + 2, 0);
    for (auto &kv : b.ctx.nodes) { const StoredNode &o = kv.second; for (size_t t = size_t(o.layer) * kM; t < size_t(o.layer) * kM + 2 * kM && t < o.neighbor_ids.size(); t++) if (o.neighbor_ids[t]) in[o.neighbor_ids[t]]++; }
    for (size_t i = 1; i <= data.size(); i++) if (in[i] == 0) b.zero_inbound++;
  }
  if (c.probe_ef) {
    for (size_t i = 0; i < data.size(); i++) {
      auto r = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 1, c.probe_ef, &b.ctx);
      if (r.first != HNSW_SUCCESS || r.second.empty() || r.second[0].id != i + 1) b.self_miss++;
    }
  }
  return b;
}

// The property fails if some layer-RNG seed loses a node.  Deleting rows shifts every later layer draw, so a fixed
// seed would make most shrink steps "stop failing"; for small cases we therefore also try other seeds and keep the one
// that fails (the server's layer RNG is random anyway, so "fails for some draw" is the relevant property).
static std::chrono::steady_clock::time_point g_deadline = std::chrono::steady_clock::time_point::max();
static size_t g_builds = 0;
static bool time_up() { return std::chrono::steady_clock::now() > g_deadline; }
bool violates(Case &c) {
  g_builds++;
  if (c.data.size() < 2) return false;
  if (!build(c).unreachable.empty()) return true;
  if (c.data.size() > 400) return false;
  const uint32_t keep = c.seed;
  for (uint32_t s = 1; s <= 32; s++) { c.seed = s; if (!build(c).unreachable.empty()) return true; }
  c.seed = keep;
  return false;
}

size_t distinct_rows(const Data &d) { std::vector<std::vector<float>> v = d; std::sort(v.begin(), v.end()); return size_t(std::unique(v.begin(), v.end()) - v.begin()); }

// ---- shrinking: rows (ddmin), M, rows again, ef_construction, dimensions, values -------------------------------------
// Slippage guard: if the original rows were all distinct, no step may create duplicate vectors (a different bug).
bool distinct_ok(const Case &c, bool need_distinct) { return !need_distinct || distinct_rows(c.data) == c.data.size(); }

Case shrink_rows(Case c, bool need_distinct) {
  size_t chunks = 2;
  while (c.data.size() >= 2) {
    if (time_up()) { std::printf("    (time budget used up: stopping the row step at %zu rows, not minimal)\n", c.data.size()); break; }
    const size_t sz = (c.data.size() + chunks - 1) / chunks;
    bool reduced = false;
    for (size_t start = 0; start < c.data.size(); start += sz) {
      Case cand = c;
      cand.data.clear();
      for (size_t i = 0; i < c.data.size(); i++) if (i < start || i >= start + sz) cand.data.push_back(c.data[i]);
      if (!cand.data.empty() && distinct_ok(cand, need_distinct) && violates(cand)) { c = cand; chunks = std::max<size_t>(chunks - 1, 2); reduced = true; std::printf("    rows -> %zu (builds so far %zu)\n", c.data.size(), g_builds); break; }
    }
    if (!reduced) { if (chunks >= c.data.size()) break; chunks = std::min(c.data.size(), chunks * 2); }
  }
  return c;
}

Case shrink_m(Case c) {
  for (size_t m : {2, 3, 4, 6, 8, 12, 16}) {
    if (m >= c.M) break;
    Case cand = c; cand.M = m; cand.ef = std::max<size_t>(m, std::min(cand.ef, c.ef));
    if (violates(cand)) return cand;
  }
  return c;
}

Case shrink_ef(Case c) {
  Case cand = c; cand.ef = c.M;
  return violates(cand) ? cand : c;
}

Case shrink_dims(Case c, bool need_distinct) {
  for (size_t j = c.data.empty() ? 0 : c.data[0].size(); j-- > 0;) {
    if (c.data[0].size() <= 1) break;
    Case cand = c;
    for (auto &v : cand.data) v.erase(v.begin() + j);
    if (distinct_ok(cand, need_distinct) && violates(cand)) c = cand;
  }
  return c;
}

Case shrink_values(Case c, bool need_distinct) {
  for (int decimals : {3, 2, 1}) {  // coarser and coarser, as long as the failure stays (and rows stay distinct)
    Case cand = c;
    const double sc = std::pow(10.0, decimals);
    for (auto &v : cand.data) for (auto &x : v) x = float(std::round(x * sc) / sc);
    if (distinct_ok(cand, need_distinct) && violates(cand)) c = cand;
  }
  return c;
}

void print_data(const Data &d) {
  for (size_t i = 0; i < d.size(); i++) {
    std::printf("  id %-3zu [", i + 1);
    for (size_t j = 0; j < d[i].size(); j++) std::printf("%s%g", j ? ", " : "", d[i][j]);
    std::printf("]\n");
  }
}

void explain(const Case &c) {
  const Data &d = c.data;
  const size_t kM = c.M;
  const Built b = build(c);
  std::printf("  unreachable from the entry point (id %llu): ", (unsigned long long)b.ctx.entry_point);
  for (auto id : b.unreachable) std::printf("%llu ", (unsigned long long)id);
  std::printf("\n  layer-0 adjacency (id -> neighbours):\n");
  for (size_t id = 1; id <= d.size(); id++) {
    const StoredNode &n = b.ctx.nodes.at(id);
    std::printf("    %zu (layer %d) ->", id, n.layer);
    for (size_t s = size_t(n.layer) * kM; s < size_t(n.layer) * kM + 2 * kM; s++) if (n.neighbor_ids[s]) std::printf(" %llu", (unsigned long long)n.neighbor_ids[s]);
    std::printf("\n");
  }
}

}  // namespace

int main(int argc, char **argv) {
  setvbuf(stdout, nullptr, _IOLBF, 0);  // progress must be visible when stdout is a file
  const std::string mode = argc > 1 ? argv[1] : "ticket";
  if (mode == "ticket") {
    std::printf("reported table rebuilt in-process: 8-dim, RAND(n..n+7), M=%zu ef_construction=%zu\n", kDefaultM, kDefaultEf);
    for (size_t n : {520, 800, 1000, 1500, 3000, 6000}) {
      Case d{make_data({"ticket-lattice", n, 8, 0})};
      Built b = build(d);
      std::printf("  %5zu rows: %zu unreachable", n, b.unreachable.size());
      if (!b.unreachable.empty() && b.unreachable.size() <= 8) { std::printf(" ["); for (auto id : b.unreachable) std::printf(" %llu", (unsigned long long)id); std::printf(" ]"); }
      size_t fails = 0;
      for (uint32_t s = 1; s <= 8; s++) { Case e = d; e.seed = s; fails += !build(e).unreachable.empty(); }
      std::printf("   | layer-RNG seeds 1..8: %zu of 8 lose nodes\n", fails);
    }
  } else if (mode == "file") {  // file <path.f32> <dims> [M] [ef]: reachability of REAL vectors (row-major float32), inserted in file order
    if (argc < 4) { std::fprintf(stderr, "usage: file <path.f32> <dims> [M] [ef]\n"); return 2; }
    const size_t dims = std::atoi(argv[3]);
    Case c;
    c.M = argc > 4 ? std::atoi(argv[4]) : kDefaultM;
    c.ef = argc > 5 ? std::atoi(argv[5]) : kDefaultEf;
    FILE *f = std::fopen(argv[2], "rb");
    if (!f) { std::perror("open"); return 2; }
    std::vector<float> row(dims);
    while (std::fread(row.data(), sizeof(float), dims, f) == dims) c.data.push_back(row);
    std::fclose(f);
    Built b = build(c);
    std::printf("%s: %zu rows x %zu dims, M=%zu ef_construction=%zu -> %zu unreachable (%.3f%%), %zu distinct vectors\n", argv[2], c.data.size(), dims, c.M, c.ef, b.unreachable.size(), 100.0 * b.unreachable.size() / std::max<size_t>(1, c.data.size()), distinct_rows(c.data));
    if (!b.unreachable.empty()) { std::printf("  first unreachable ids:"); for (size_t i = 0; i < std::min<size_t>(12, b.unreachable.size()); i++) std::printf(" %llu", (unsigned long long)b.unreachable[i]); std::printf("\n"); }
  } else if (mode == "collinear") {  // collinear [N] [M] : the server repro's data (v_i=[i/10 x4]) in-process; seeds x orders
    const size_t N = argc > 2 ? std::atoi(argv[2]) : 20000, M = argc > 3 ? std::atoi(argv[3]) : 16;
    Data base;
    for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); base.push_back({x, x, x, x}); }
    std::printf("collinear line, %zu rows, 4-d, M=%zu ef_construction=%zu; probe = own-vector search k=1 at ef_search 40\n", N, M, kDefaultEf);
    std::printf("%-10s %-5s | %11s %10s\n", "order", "seed", "unreachable", "self-miss");
    for (const char *order : {"asc", "desc", "shuffled"}) {
      for (uint32_t s = 1; s <= 6; s++) {
        Case c; c.M = M; c.seed = s; c.probe_ef = 40; c.data = base;
        if (std::string(order) == "desc") std::reverse(c.data.begin(), c.data.end());
        if (std::string(order) == "shuffled") { std::mt19937 r(s); std::shuffle(c.data.begin(), c.data.end(), r); }
        Built b = build(c);
        std::printf("%-10s %-5u | %5zu (%4.1f%%) %5zu (%4.1f%%)\n", order, s, b.unreachable.size(), 100.0 * b.unreachable.size() / N, b.self_miss, 100.0 * b.self_miss / N);
        std::fflush(stdout);
      }
    }
  } else if (mode == "concurrent") {  // concurrent [N] [M] [range] : server-style parallel bulk insert of the collinear line
    const size_t N = argc > 2 ? std::atoi(argv[2]) : 20000, M = argc > 3 ? std::atoi(argv[3]) : 16, range = argc > 4 ? std::atoi(argv[4]) : 128;
    Data base;
    for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); base.push_back({x, x, x, x}); }
    std::printf("collinear line, %zu rows, 4-d, M=%zu ef_construction=%zu, threads take %zu-row ranges; self-search k=1 ef_search 40\n", N, M, kDefaultEf, range);
    std::printf("%-8s | self-miss over 5 repeats\n", "threads");
    for (size_t T : {1, 2, 4, 8, 16}) {
      std::printf("%-8zu |", T);
      for (int r = 0; r < 5; r++) { const size_t m = build_concurrent(base, M, kDefaultEf, T, range, 40); std::printf(" %5zu (%4.1f%%)", m, 100.0 * m / N); std::fflush(stdout); }
      std::printf("\n");
    }
  } else if (mode == "conc2") {  // conc2 <family> <N> <M> <T> <range> [repeats] : concurrent build, checks reachability AND self-search
    const std::string fam = argc > 2 ? argv[2] : "collinear";
    const size_t N = argc > 3 ? std::atoi(argv[3]) : 20000, M = argc > 4 ? std::atoi(argv[4]) : 16, T = argc > 5 ? std::atoi(argv[5]) : 4, range = argc > 6 ? std::atoi(argv[6]) : 128, reps = argc > 7 ? std::atoi(argv[7]) : 5;
    Data base;
    if (fam == "collinear") { for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); base.push_back({x, x, x, x}); } }
    else if (fam.rfind("file:", 0) == 0) {  // file:<path.f32>:<dims>[:<max rows>] : real vectors, file order
      const size_t c1 = fam.find(':', 5), c2 = fam.find(':', c1 + 1);
      const std::string path = fam.substr(5, c1 - 5); const size_t dims = std::atoi(fam.c_str() + c1 + 1); const size_t cap = c2 == std::string::npos ? ~size_t(0) : std::atoi(fam.c_str() + c2 + 1);
      FILE *f = std::fopen(path.c_str(), "rb"); if (!f) { std::perror("open"); return 2; }
      std::vector<float> row(dims); while (base.size() < cap && std::fread(row.data(), sizeof(float), dims, f) == dims) base.push_back(row); std::fclose(f);
    }
    else base = make_data({fam, N, 4, 1});
    std::printf("%-34s rows=%zu M=%zu T=%zu range=%-4zu |", fam.substr(0, 34).c_str(), base.size(), M, T, range);
    for (size_t r = 0; r < reps; r++) { const ConcResult c = build_concurrent_checked(base, M, kDefaultEf, T, range, 40); std::printf("  unreach %4zu / zero-inbound %4zu / self-miss %4zu", c.unreachable, c.zero_inbound, c.self_miss);
#ifdef HNSW_RETRY_COUNTER
      std::printf(" (retries so far %zu)", (size_t)hnsw_debug_retry_count.load());
#endif
      std::fflush(stdout); }
    std::printf("\n");
  } else if (mode == "interleave") {  // interleave [N] [M] [T] [range] : ONE thread, inserting in the block-interleaved order T scan threads would produce
    const size_t N = argc > 2 ? std::atoi(argv[2]) : 20000, M = argc > 3 ? std::atoi(argv[3]) : 16, T = argc > 4 ? std::atoi(argv[4]) : 4, range = argc > 5 ? std::atoi(argv[5]) : 128;
    Data base;
    for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); base.push_back({x, x, x, x}); }
    // T streams; each takes the next unclaimed `range`-row block and inserts it row by row; the streams advance round-robin, one row each.
    std::vector<size_t> order; order.reserve(N);
    std::vector<size_t> cur(T), end(T); size_t next_block = 0;
    auto claim = [&](size_t t) { cur[t] = next_block; end[t] = std::min(next_block + range, N); next_block += range; };
    for (size_t t = 0; t < T; t++) claim(t);
    const bool random_pick = argc > 6 && std::string(argv[6]) == "random";  // random: any stream may be the next to insert (uneven speeds, like real threads)
    std::mt19937 pick(argc > 7 ? std::atoi(argv[7]) : 1);
    size_t rr = 0;
    while (order.size() < N) {
      size_t t;
      if (random_pick) {  // stream t is picked with weight skew^t (skew 1 = equal speeds)
        const double skew = argc > 8 ? std::atof(argv[8]) : 1.0; double tot = 0, w = 1; for (size_t k = 0; k < T; k++) { tot += w; w *= skew; }
        double r = std::uniform_real_distribution<double>(0, tot)(pick); t = 0; w = 1; for (; t + 1 < T; t++) { if (r < w) break; r -= w; w *= skew; }
      } else t = rr++ % T;
      if (cur[t] >= N) continue;
      order.push_back(cur[t]++);
      if (cur[t] >= end[t]) { if (next_block < N) claim(t); else cur[t] = N; }
    }
    Data re; for (size_t pos : order) re.push_back(base[pos]);
    std::printf("single thread, block-interleaved order (T=%zu streams, range=%zu), %zu rows, M=%zu\n", T, range, N, M);
    for (uint32_t sd = 1; sd <= 5; sd++) { Case c; c.M = M; c.seed = sd; c.probe_ef = 40; c.data = re; Built b = build(c); std::printf("  layer seed %u: unreachable %zu, self-miss %zu\n", sd, b.unreachable.size(), b.self_miss); std::fflush(stdout); }
  } else if (mode == "inedge") {  // inedge : how well does "has no inbound edge" predict "unreachable"?  sequential builds, several data shapes
    struct Row { const char *fam; size_t n, d, M; };
    const Row rows[] = {{"uniform", 2000, 8, 25}, {"line", 2000, 8, 25}, {"ticket-lattice", 1500, 8, 25}, {"ticket-lattice", 3000, 8, 25}, {"lattice", 2000, 2, 25},
                        {"clusters5", 2000, 2, 25}, {"clusters10", 2000, 2, 25}, {"dups3", 2000, 8, 25}, {"dups20", 500, 2, 25}, {"dups20", 2000, 2, 25}};
    std::printf("%-15s %-5s %-2s %-3s | %9s %12s %12s | %-34s %s\n", "family", "rows", "d", "M", "unreach", "zero-inbound", "born-orphan", "P(unreachable | born orphan)", "P(born orphan | unreachable)");
    for (const Row &r : rows) {
      size_t un = 0, zi = 0, bo = 0, both = 0, seeds = 0;
      for (uint32_t sd = 1; sd <= 4; sd++) {
        Case c{make_data({r.fam, r.n, r.d, sd})}; c.M = r.M; c.seed = sd;
        Built b = build(c);
        std::vector<uint64_t> u = b.unreachable, o = b.born_orphans; std::sort(u.begin(), u.end()); std::sort(o.begin(), o.end());
        std::vector<uint64_t> inter; std::set_intersection(u.begin(), u.end(), o.begin(), o.end(), std::back_inserter(inter));
        un += u.size(); zi += b.zero_inbound; bo += o.size(); both += inter.size(); seeds++;
      }
      char a[64], bb[64];
      std::snprintf(a, sizeof a, bo ? "%.0f%% (%zu of %zu)" : "n/a (none born)", bo ? 100.0 * both / bo : 0.0, both, bo);
      std::snprintf(bb, sizeof bb, un ? "%.0f%% (%zu of %zu)" : "n/a (none lost)", un ? 100.0 * both / un : 0.0, both, un);
      std::printf("%-15s %-5zu %-2zu %-3zu | %9zu %12zu %12zu | %-34s %s\n", r.fam, r.n, r.d, r.M, un, zi, bo, a, bb);
      std::fflush(stdout);
    }
    std::printf("(totals over 4 dataset seeds per row; sequential ascending insert)\n");
  } else if (mode == "perturb") {  // perturb <shrink log | "ticket"> [noise seeds] : add noise to a failing example; does the failure survive when ties are broken?
    const std::string src = argc > 2 ? argv[2] : "ticket";
    const size_t nseeds = argc > 3 ? std::atoi(argv[3]) : 20;
    Case base; std::string label = src;
    if (src == "ticket") { base = Case{make_data({"ticket-lattice", 1500, 8, 0})}; label = "ticket data 1500x8 M=25"; }
    else {
      FILE *f = std::fopen(src.c_str(), "r"); if (!f) { std::perror("open"); return 2; }
      char line[8192]; bool in = false; size_t M = 0, ef = 0, rows = 0, dim = 0; unsigned ls = 0;
      while (std::fgets(line, sizeof line, f)) {
        if (!in) { if (std::sscanf(line, "MINIMAL EXAMPLE: %zu rows, %zu dim, M=%zu, ef_construction=%zu, layer seed %u", &rows, &dim, &M, &ef, &ls) == 5) in = true; continue; }
        if (std::strncmp(line, "  id ", 5) != 0) break;
        const char *q = std::strchr(line, '['); std::vector<float> v;
        for (++q; *q && *q != ']';) { char *e; v.push_back(std::strtof(q, &e)); q = e; while (*q == ',' || *q == ' ') q++; }
        base.data.push_back(v);
      }
      std::fclose(f); base.M = M; base.ef = ef; base.seed = ls;
      char b[160]; std::snprintf(b, sizeof b, "%zu rows x %zu-d M=%zu ef=%zu (%s)", rows, dim, M, ef, src.c_str()); label = b;
      if (base.data.size() != rows) { std::fprintf(stderr, "parsed %zu rows, expected %zu\n", base.data.size(), rows); return 2; }
    }
    std::printf("%s   [exact duplicate rows: %zu of %zu are repeats]\n", label.c_str(), base.data.size() - distinct_rows(base.data), base.data.size());
    std::printf("  noise (absolute, gaussian) | builds that lose a node (8 layer seeds x %zu noise seeds) | average rows lost per build\n", nseeds);
    for (double eps : {0.0, 1e-6, 1e-5, 1e-4, 1e-3, 1e-2}) {
      size_t fails = 0, total = 0, lost = 0;
      for (size_t ns = 0; ns < (eps == 0.0 ? 1 : nseeds); ns++) {
        Case c = base; std::mt19937 g(1000 + ns); std::normal_distribution<double> nd(0, 1);
        if (eps > 0) for (auto &v : c.data) for (auto &x : v) x = float(double(x) + eps * nd(g));
        for (uint32_t sd = 1; sd <= 8; sd++) { c.seed = sd; Built b = build(c); total++; fails += !b.unreachable.empty(); lost += b.unreachable.size(); }
      }
      std::printf("  %-26g | %3zu of %-3zu (%3.0f%%)                                            | %.1f\n", eps, fails, total, 100.0 * fails / total, double(lost) / total);
      std::fflush(stdout);
    }
  } else if (mode == "persist") {  // persist : persist-and-reload checks P1..P4 over several data shapes
    struct Row { const char *fam; size_t n, d, M; };
    const Row rows[] = {{"uniform", 1000, 8, 16}, {"line", 1000, 8, 16}, {"lattice", 1000, 2, 16}, {"ticket-lattice", 1500, 8, 25}, {"clusters5", 1000, 2, 16}, {"dups20", 500, 2, 16}, {"dups3", 1500, 8, 16}};
    std::printf("P1 round trip: fresh graph reloaded from the stored state, 1500 own-vector searches + 10-NN hit lists compared with the original\n");
    std::printf("%-15s %-5s %-3s | %-7s %-9s %-9s %-10s %-9s %-9s\n", "family", "rows", "M", "init ok", "orig miss", "reld miss", "10NN diff", "loaded", "list diff");
    for (const Row &r : rows) { Data d = make_data({r.fam, r.n, r.d, 1}); const RoundTrip x = check_roundtrip(d, r.M, kDefaultEf, 7);
      std::printf("%-15s %-5zu %-3zu | %-7s %-9zu %-9zu %-10zu %-9zu %-9zu\n", r.fam, r.n, r.M, x.init_ok ? "yes" : "NO", x.g1_miss, x.g2_miss, x.result_diff, x.loaded, x.list_diff); std::fflush(stdout); }
    std::printf("\nP3 reload halfway then insert the rest (unreachable by persisted BFS, own-vector misses): continued graph vs reloaded graph\n");
    std::printf("%-15s %-5s %-3s | %-9s %-9s | %-9s %-9s %-7s\n", "family", "rows", "M", "cont unr", "reld unr", "cont miss", "reld miss", "errors");
    for (const Row &r : rows) { Data d = make_data({r.fam, r.n, r.d, 1}); size_t cu = 0, ru = 0, cm = 0, rm = 0, er = 0; bool ok = true;
      for (uint32_t sd = 1; sd <= 4; sd++) { const ReloadInsert x = check_reload_then_insert(d, r.M, kDefaultEf, sd); cu += x.cont_unreach; ru += x.reload_unreach; cm += x.cont_miss; rm += x.reload_miss; er += x.reload_errors; ok = ok && x.init_ok; }
      std::printf("%-15s %-5zu %-3zu | %-9zu %-9zu | %-9zu %-9zu %-7zu%s\n", r.fam, r.n, r.M, cu, ru, cm, rm, er, ok ? "" : "  INIT FAILED"); std::fflush(stdout); }
    std::printf("(totals over 4 layer seeds)\n\nP4 crash at an arbitrary persistor write, replay + reload (30 crash points per row): rows that had FINISHED inserting and can no longer find themselves, beyond a clean crash\n");
    std::printf("%-15s %-5s %-3s | %-7s %-10s %-9s %-11s %-11s %-9s\n", "family", "rows", "M", "points", "entry bad", "init fail", "dangling<=", "extra miss", "worst");
    for (const Row &r : rows) { Data d = make_data({r.fam, std::min<size_t>(r.n, 700), r.d, 1}); const CrashRes x = check_crash_replay(d, r.M, kDefaultEf, 7, 30);
      std::printf("%-15s %-5zu %-3zu | %-7zu %-10zu %-9zu %-11zu %-11zu %-9zu\n", r.fam, std::min<size_t>(r.n, 700), r.M, x.points, x.entry_bad, x.init_fail, x.dangling_max, x.extra_miss_total, x.extra_miss_worst); std::fflush(stdout); }
    std::printf("\nP5 faults while reloading: (a) every 7th node load fails once (retry must give the fault-free answer); (b) 2%% of persisted nodes missing (NOT_FOUND)\n");
    std::printf("%-15s %-5s %-3s | %-8s %-11s %-9s %-10s | %-8s %-10s %-9s %-11s\n", "family", "rows", "M", "queries", "error rets", "never ok", "diff retry", "removed", "named gone", "errors", "insert fail");
    for (const Row &r : rows) { Data d = make_data({r.fam, std::min<size_t>(r.n, 1000), r.d, 1}); const FaultRes x = check_faults(d, r.M, kDefaultEf, 7);
      std::printf("%-15s %-5zu %-3zu | %-8zu %-11zu %-9zu %-10zu | %-8zu %-10zu %-9zu %-11zu\n", r.fam, std::min<size_t>(r.n, 1000), r.M, x.queries, x.err_results, x.never_ok, x.diff_after_retry, x.nf_removed, x.nf_named, x.nf_errors, x.nf_insert_fail); std::fflush(stdout); }
    std::printf("\nP2 concurrent build, then persisted lists vs in-memory lists (T threads, 128-row blocks)\n");
    std::printf("%-15s %-5s %-2s | %-9s %-9s %-11s %-11s\n", "family", "rows", "T", "nodes", "list diff", "mem unreach", "stored unr");
    for (const char *fam : {"uniform", "line", "ticket-lattice"}) for (size_t T : {1, 4, 8}) { const size_t n = 4000; Data d = make_data({fam, n, 8, 1}); const ConcPersist x = check_concurrent_persist(d, 16, kDefaultEf, T, 128);
      std::printf("%-15s %-5zu %-2zu | %-9zu %-9zu %-11zu %-11zu\n", fam, n, T, x.nodes, x.list_diff, x.mem_unreach, x.persisted_unreach); std::fflush(stdout); }
  } else if (mode == "p2stress") {  // p2stress <family> <rows> <threads> <range> <reps> : concurrent build, count nodes whose persisted list differs from memory
    const std::string fam = argv[2]; const size_t n = std::atoi(argv[3]), T = std::atoi(argv[4]), range = std::atoi(argv[5]), reps = std::atoi(argv[6]);
    Data d = make_data({fam, n, 8, 1}); size_t tot_diff = 0, worst = 0, mu = 0, pu = 0, more_after = 0, rd = 0, qq = 0, lv = 0;
    for (size_t r = 0; r < reps; r++) { const ConcPersist x = check_concurrent_persist(d, 16, kDefaultEf, T, range); tot_diff += x.list_diff; worst = std::max(worst, x.list_diff); mu += x.mem_unreach; pu += x.persisted_unreach; if (x.persisted_unreach > x.mem_unreach) more_after++; rd += x.result_diff; qq += x.queries; lv += x.layer_viol; }
    std::printf("%-14s %6zu rows T=%-2zu range=%-3zu | lists differing: %4zu total (worst build %3zu) | unreachable in memory %5zu vs after reload %5zu | builds WORSE after reload: %zu of %zu | 10-NN answers that change on restart: %zu of %zu | persisted layer-invariant violations: %zu\n", fam.c_str(), n, T, range, tot_diff, worst, mu, pu, more_after, reps, rd, qq, lv);
  } else if (mode == "crashmore") {  // crashmore <family> <rows> <dims> <M> <points> <seeds> : many crash points, several layer seeds
    g_crash_verbose = std::getenv("CRASH_VERBOSE") != nullptr;
    const std::string fam = argv[2]; const size_t n = std::atoi(argv[3]), d = std::atoi(argv[4]), M = std::atoi(argv[5]), pts = std::atoi(argv[6]), seeds = std::atoi(argv[7]);
    size_t P = 0, extra = 0, worst = 0, entry_bad = 0, init_fail = 0, hit = 0, dang = 0, lvm = 0;
    for (uint32_t sd = 1; sd <= seeds; sd++) { Data data = make_data({fam, n, d, sd}); const CrashRes x = check_crash_replay(data, M, kDefaultEf, sd, pts);
      P += x.points; extra += x.extra_miss_total; worst = std::max(worst, x.extra_miss_worst); entry_bad += x.entry_bad; init_fail += x.init_fail; dang = std::max(dang, x.dangling_max); lvm = std::max(lvm, x.layer_viol_max); hit += x.extra_miss_total > 0; }
    std::printf("%-14s %4zu rows %zu-d M=%-2zu | crash points %5zu over %zu seeds | entry bad %zu, init fail %zu, dangling<= %zu, layer violations<= %zu | completed rows lost beyond a clean crash: %zu total, worst %zu, seeds affected %zu of %zu\n", fam.c_str(), n, d, M, P, seeds, entry_bad, init_fail, dang, lvm, extra, worst, hit, seeds);
  } else if (mode == "failins") {  // failins : persisted dangling references after failed inserts (rows whose aux insert fails after in-memory linking)
    std::printf("%-15s %-5s %-3s %-6s %-2s | %-7s | %-12s %-13s %-14s %-12s | %-9s %-12s\n", "family", "rows", "M", "fail 1/N", "T", "failed", "dangling refs", "dangling ids", "ids from fails", "nodes naming", "searches", "would trip");
    struct Row { const char *fam; size_t n, d, M; };
    for (const Row &r : {Row{"uniform", 2000, 8, 16}, Row{"uniform", 2000, 8, 32}, Row{"line", 2000, 8, 16}, Row{"ticket-lattice", 2000, 8, 16}, Row{"clusters5", 2000, 2, 16}})
      for (size_t every : {200, 50, 20}) for (size_t T : {1, 8}) {
        size_t f = 0, dr = 0, dt = 0, tf = 0, nn = 0, se = 0, sh = 0;
        for (uint32_t sd = 1; sd <= 4; sd++) { Data d = make_data({r.fam, r.n, r.d, sd}); const FailedInsert x = check_failed_insert(d, r.M, kDefaultEf, sd, every, T); f += x.failed; dr += x.dangling_refs; dt += x.dangling_targets; tf += x.targets_from_failed; nn += x.nodes_naming; se += x.searches; sh += x.searches_hit; }
        std::printf("%-15s %-5zu %-3zu 1/%-5zu %-2zu | %-7zu | %-12zu %-13zu %-14zu %-12zu | %-9zu %-12zu\n", r.fam, r.n, r.M, every, T, f, dr, dt, tf, nn, se, sh); std::fflush(stdout); }
    std::printf("(totals over 4 dataset seeds)\n");
  } else if (mode == "stream") {  // stream <family|file:path:dims[:cap]> <N> <M> : full drain of the streaming search with different batch sizes / ef
    const std::string fam = argc > 2 ? argv[2] : "uniform"; const size_t N = argc > 3 ? std::atoi(argv[3]) : 4000, M = argc > 4 ? std::atoi(argv[4]) : 16;
    Data data;
    if (fam == "collinear") { for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); data.push_back({x, x, x, x}); } }
    else if (fam.rfind("file:", 0) == 0) {
      const size_t c1 = fam.find(':', 5), c2 = fam.find(':', c1 + 1); const std::string path = fam.substr(5, c1 - 5); const size_t dims = std::atoi(fam.c_str() + c1 + 1); const size_t cap = c2 == std::string::npos ? ~size_t(0) : std::atoi(fam.c_str() + c2 + 1);
      FILE *f = std::fopen(path.c_str(), "rb"); if (!f) { std::perror("open"); return 2; }
      std::vector<float> row(dims); while (data.size() < cap && std::fread(row.data(), sizeof(float), dims, f) == dims) data.push_back(row); std::fclose(f);
    } else { const size_t dim = argc > 5 ? std::atoi(argv[5]) : 8; data = make_data({fam, N, dim, 1}); }
    RelPersistor::Context ctx; ctx.dims = data[0].size(); RGraph g(uint32_t(ctx.dims), l2, M, kDefaultEf, 7);
    for (size_t i = 0; i < data.size(); i++) if (g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) std::exit(3);
    const size_t reach = data.size() - persisted_stats(ctx.nodes, ctx.entry_point, M).unreachable;
    std::printf("%s: %zu rows x %zu dims, M=%zu, %zu reachable by layer-0 BFS. Full drain of nn_search_next() for 30 queries (rows of the table).\n", fam.substr(0, 40).c_str(), data.size(), ctx.dims, M, reach);
    std::printf("%-9s %-7s | %-18s %-18s %-12s %-14s\n", "ef_search", "batch", "avg rows returned", "min rows returned", "duplicates", "order breaks");
    const auto rows = sample_rows(data.size(), 30);
    for (size_t ef : {40, 200}) for (size_t B : {size_t(1), size_t(10), size_t(100), size_t(1000), data.size()}) {
      size_t tot = 0, mn = ~size_t(0), dups = 0, brk = 0;
      for (size_t qi : rows) {
        RGraph::NNSearchContext nc; if (g.nn_search_start(&nc, reinterpret_cast<const char *>(data[qi].data()), B, ef, &ctx) != HNSW_SUCCESS) { std::fprintf(stderr, "start failed\n"); return 3; }
        std::unordered_set<uint64_t> seen; double last = -1; size_t n = 0;
        for (;;) { auto r = g.nn_search_next(&nc); if (r.first != HNSW_SUCCESS) break; n++;
          if (!seen.insert(r.second.id).second) dups++;
          const double d = l2(reinterpret_cast<const char *>(data[qi].data()), reinterpret_cast<const char *>(data[r.second.id - 1].data()), uint32_t(ctx.dims)); if (d < last - 1e-9) brk++; last = std::max(last, d); }
        tot += n; mn = std::min(mn, n); nc.reset(); }
      std::printf("%-9zu %-7zu | %7.1f (%5.1f%%)    %7zu (%5.1f%%)    %-12zu %-14zu\n", ef, B, double(tot) / rows.size(), 100.0 * tot / rows.size() / reach, mn, 100.0 * mn / reach, dups, brk); std::fflush(stdout);
    }
  } else if (mode == "props") {  // props <family|file:path:dims[:cap]> <N> <M> [dim] : exact metamorphic properties of k_nn_search
    const std::string fam = argc > 2 ? argv[2] : "uniform"; const size_t N = argc > 3 ? std::atoi(argv[3]) : 3000, M = argc > 4 ? std::atoi(argv[4]) : 16;
    Data data;
    if (fam == "collinear") { for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); data.push_back({x, x, x, x}); } }
    else if (fam.rfind("file:", 0) == 0) {
      const size_t c1 = fam.find(':', 5), c2 = fam.find(':', c1 + 1); const std::string path = fam.substr(5, c1 - 5); const size_t dims = std::atoi(fam.c_str() + c1 + 1); const size_t cap = c2 == std::string::npos ? ~size_t(0) : std::atoi(fam.c_str() + c2 + 1);
      FILE *f = std::fopen(path.c_str(), "rb"); if (!f) { std::perror("open"); return 2; }
      std::vector<float> row(dims); while (data.size() < cap && std::fread(row.data(), sizeof(float), dims, f) == dims) data.push_back(row); std::fclose(f);
    } else { const size_t dim = argc > 5 ? std::atoi(argv[5]) : 8; data = make_data({fam, N, dim, 1}); }
    const uint32_t D = uint32_t(data[0].size());
    RelPersistor::Context ctx; ctx.dims = D; RGraph g(D, l2, M, kDefaultEf, 7);
    for (size_t i = 0; i < data.size(); i++) if (g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) std::exit(3);
    std::mt19937 rng(99); std::normal_distribution<float> nd(0, 1);
    std::vector<std::vector<float>> qs;   // half the table's own rows, half rows nudged by a little noise (so the answer is not a trivial exact hit)
    for (size_t i : sample_rows(data.size(), 100)) qs.push_back(data[i]);
    for (size_t i : sample_rows(data.size(), 100)) { auto v = data[(i * 7 + 3) % data.size()]; for (auto &x : v) x += 0.01f * nd(rng); qs.push_back(v); }
    auto dq = [&](const std::vector<float> &q, uint64_t id) { return l2(reinterpret_cast<const char *>(q.data()), reinterpret_cast<const char *>(data[id - 1].data()), D); };
    auto search = [&](const std::vector<float> &q, size_t k, size_t ef) { auto r = g.k_nn_search(reinterpret_cast<const char *>(q.data()), k, ef, &ctx); std::vector<uint64_t> ids; for (auto &h : r.second) ids.push_back(h.id); return ids; };
    size_t unsorted = 0, dup = 0, invalid = 0, short_res = 0, prefix_bad = 0, nonmono = 0, ef_checked = 0;
    const size_t efs[] = {10, 20, 40, 80, 160, 320}; double rec[6] = {0}, rec_full = 0;
    for (auto &q : qs) {
      auto r10 = search(q, 10, 40);
      if (r10.size() < 10 && data.size() >= 10) short_res++;
      std::unordered_set<uint64_t> seen; for (size_t i = 0; i < r10.size(); i++) { if (r10[i] < 1 || r10[i] > data.size()) invalid++; if (!seen.insert(r10[i]).second) dup++; if (i && dq(q, r10[i]) < dq(q, r10[i - 1]) - 1e-9) unsorted++; }
      for (size_t k : {size_t(1), size_t(5)}) { auto rk = search(q, k, 40); if (rk.size() != std::min(k, r10.size()) || !std::equal(rk.begin(), rk.end(), r10.begin())) prefix_bad++; }
      auto r20 = search(q, 20, 40); if (r20.size() < r10.size() || !std::equal(r10.begin(), r10.end(), r20.begin())) prefix_bad++;
      std::vector<std::pair<double, uint64_t>> ex; for (size_t i = 1; i <= data.size(); i++) ex.push_back({dq(q, i), i}); std::partial_sort(ex.begin(), ex.begin() + 10, ex.end());
      const double thr = ex[9].first + 1e-9;   // tie-aware: a hit is any row no farther than the exact 10th neighbour (rows at equal distance are equally correct)
      double prev = -1; bool bad = false;
      for (int e = 0; e < 6; e++) { auto r = search(q, 10, efs[e]); size_t hit = 0; for (auto id : r) hit += dq(q, id) <= thr; const double rc = hit / 10.0; rec[e] += rc; if (rc < prev - 1e-9) bad = true; prev = rc; }
      nonmono += bad; ef_checked++;
      { auto r = search(q, 10, data.size()); size_t hit = 0; for (auto id : r) hit += dq(q, id) <= thr; rec_full += hit / 10.0; }
    }
    std::printf("%-22s N=%-5zu d=%-3u M=%-2zu | queries %zu: unsorted %zu, duplicate ids %zu, invalid ids %zu, fewer than 10 hits %zu | k-prefix violations %zu | queries whose recall DROPS when ef grows %zu |", fam.substr(0, 22).c_str(), data.size(), D, M, qs.size(), unsorted, dup, invalid, short_res, prefix_bad, nonmono);
    std::printf(" recall@10 by ef 10/20/40/80/160/320: %.3f %.3f %.3f %.3f %.3f %.3f | at ef=N: %.3f\n", rec[0] / ef_checked, rec[1] / ef_checked, rec[2] / ef_checked, rec[3] / ef_checked, rec[4] / ef_checked, rec[5] / ef_checked, rec_full / ef_checked);
  } else if (mode == "mixed") {  // mixed <family> <N> <M> <insert threads> <search threads> [reps] : searches run WHILE rows are being inserted
    const std::string fam = argc > 2 ? argv[2] : "uniform"; const size_t N = argc > 3 ? std::atoi(argv[3]) : 4000, M = argc > 4 ? std::atoi(argv[4]) : 16, TI = argc > 5 ? std::atoi(argv[5]) : 4, TS = argc > 6 ? std::atoi(argv[6]) : 4, reps = argc > 7 ? std::atoi(argv[7]) : 3;
    Data data;
    if (fam == "collinear") { for (size_t i = 1; i <= N; i++) { char b[32]; std::snprintf(b, sizeof b, "%.2f", i / 10.0); float x = std::strtof(b, nullptr); data.push_back({x, x, x, x}); } } else data = make_data({fam, N, 8, 1});
    const uint32_t D = uint32_t(data[0].size());
    std::printf("%-10s N=%zu M=%zu, %zu insert + %zu search threads, 5-NN of the row's own vector for rows whose insert already returned\\n", fam.c_str(), N, M, TI, TS);
    std::printf("%-4s | %-9s %-9s %-9s %-9s %-11s | %-22s\\n", "rep", "searches", "unsorted", "dup/inval", "too long", "own not top", "after the build: rows not findable");
    for (size_t rep = 0; rep < reps; rep++) {
      RelPersistor::Context ctx; ctx.dims = D; RGraphMt g(D, l2, M, kDefaultEf, 42);
      std::vector<std::atomic<uint8_t>> done(N + 1); for (auto &x : done) x = 0;
      std::atomic<size_t> next{0}, inserted{0}, searches{0}, unsorted{0}, bad_ids{0}, toolong{0}, notfound{0}; std::atomic<bool> stop{false};
      auto inserter = [&]() { for (;;) { const size_t lo = next.fetch_add(64); if (lo >= N) return; for (size_t i = lo; i < std::min(lo + 64, N); i++) { if (g.insert(i + 1, i + 1, reinterpret_cast<const char *>(data[i].data()), &ctx) != HNSW_SUCCESS) std::exit(3); done[i + 1] = 1; inserted++; } } };
      auto searcher = [&](size_t seed) { std::mt19937 rr(seed);
        while (!stop) { if (inserted.load() < 10) continue; size_t i = 0; bool ok = false; for (int t = 0; t < 8 && !ok; t++) { i = rr() % N; ok = done[i + 1].load() == 1; } if (!ok) continue;
          auto r = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 5, 40, &ctx); searches++;
          if (r.second.size() > 5) toolong++;
          std::unordered_set<uint64_t> seen; double last = -1;
          for (auto &h : r.second) { if (h.id < 1 || h.id > N || !seen.insert(h.id).second) { bad_ids++; continue; } const double d = l2(reinterpret_cast<const char *>(data[i].data()), reinterpret_cast<const char *>(data[h.id - 1].data()), D); if (d < last - 1e-9) unsorted++; last = std::max(last, d); }
          if (r.second.empty() || data[r.second[0].id - 1] != data[i]) notfound++; } };
      std::vector<std::thread> ti, ts; for (size_t t = 0; t < TI; t++) ti.emplace_back(inserter); for (size_t t = 0; t < TS; t++) ts.emplace_back(searcher, 1000 + rep * 17 + t);
      for (auto &t : ti) t.join();
      stop = true;
      for (auto &t : ts) t.join();
      size_t after = 0; for (size_t i = 0; i < N; i += 1) { auto r = g.k_nn_search(reinterpret_cast<const char *>(data[i].data()), 1, 40, &ctx); if (r.second.empty() || data[r.second[0].id - 1] != data[i]) after++; }
      std::printf("%-4zu | %-9zu %-9zu %-9zu %-9zu %-11zu | %zu of %zu\\n", rep + 1, searches.load(), unsorted.load(), bad_ids.load(), toolong.load(), notfound.load(), after, N); std::fflush(stdout);
    }
  } else if (mode == "search") {
    const uint32_t nseeds = argc > 2 ? std::atoi(argv[2]) : 5;
    auto list = [](const char *a, std::vector<size_t> dflt) { if (!a) return dflt; std::vector<size_t> v; for (const char *p = a; *p;) { v.push_back(std::strtoul(p, nullptr, 10)); while (*p && *p != ',') p++; if (*p == ',') p++; } return v; };
    const auto sizes = list(argc > 3 ? argv[3] : nullptr, {500, 2000}), dims = list(argc > 4 ? argv[4] : nullptr, {2, 8});
    std::printf("%-16s %-6s %-3s | dataset seeds that lose nodes / seeds tried  (generated data, NOT the ticket's numbers)\n", "family", "rows", "dim");
    for (const char *fam : {"uniform", "line", "clusters5", "clusters10", "clusters50", "dups3", "dups5", "dups20", "lattice"}) {
      for (size_t n : sizes) {
        for (size_t dim : dims) {
          size_t bad = 0, worst = 0;
          for (uint32_t s = 0; s < nseeds; s++) {
            Built b = build(Case{make_data({fam, n, dim, s})});
            bad += !b.unreachable.empty(); worst = std::max(worst, b.unreachable.size());
          }
          std::printf("%-16s %-6zu %-3zu | %zu / %u%s\n", fam, n, dim, bad, nseeds, bad ? ("   (worst case: " + std::to_string(worst) + " unreachable)").c_str() : "");
          std::fflush(stdout);
        }
      }
    }
  } else if (mode == "shrink") {
    const double budget = std::getenv("HNSW_SHRINK_SECONDS") ? std::atof(std::getenv("HNSW_SHRINK_SECONDS")) : 900.0;
    g_deadline = std::chrono::steady_clock::now() + std::chrono::milliseconds(long(budget * 1000));
    const std::string fam = argc > 2 ? argv[2] : "ticket-lattice";
    const size_t dim = argc > 3 ? std::atoi(argv[3]) : 8;
    for (size_t n : {300, 1500, 4000}) {
      for (uint32_t s = 0; s < 10; s++) {
        Case c{make_data({fam, n, dim, s})};
        std::printf("scan: %zu rows, dataset seed %u ...\n", n, s);
        if (!violates(c)) continue;
        const bool need_distinct = distinct_rows(c.data) == c.data.size();
        std::printf("(time budget %.0f s, set HNSW_SHRINK_SECONDS to change)\n", budget);
        std::printf("first failing dataset: family %s, %zu rows, dim %zu, seed %u, M=%zu  (%zu unreachable)%s\n", fam.c_str(), n, dim, s, c.M, build(c).unreachable.size(), need_distinct ? "  [all rows distinct: slippage guard on]" : "");
        c = shrink_rows(c, need_distinct);  std::printf("  rows:        -> %zu rows\n", c.data.size());
        c = shrink_m(c);                    std::printf("  M:           -> %zu\n", c.M);
        c = shrink_rows(c, need_distinct);  std::printf("  rows again:  -> %zu rows\n", c.data.size());
        c = shrink_ef(c);                   std::printf("  ef_constr.:  -> %zu\n", c.ef);
        c = shrink_dims(c, need_distinct);  std::printf("  dimensions:  -> %zu\n", c.data.empty() ? 0 : c.data[0].size());
        c = shrink_values(c, need_distinct); std::printf("  values:      rounded as far as the failure survives\n");
        std::printf("MINIMAL EXAMPLE: %zu rows, %zu dim, M=%zu, ef_construction=%zu, layer seed %u, %zu distinct vectors\n", c.data.size(), c.data.empty() ? 0 : c.data[0].size(), c.M, c.ef, c.seed, distinct_rows(c.data));
        print_data(c.data);
        explain(c);
        return 0;
      }
    }
    std::printf("no failing dataset found for family %s (dim %zu)\n", fam.c_str(), dim);
  }
  return 0;
}
