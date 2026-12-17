// Copyright (c) 2026 Percona LLC
// Coverage-guided fuzzer for the server's vector string conversion and distance functions (vector-common/vector_conversion.cc, vector_distance.cc).
// GCC only (no AFL++ / libFuzzer): the engine is the one from ../hnsw_fuzz/hnsw_fuzz.cpp (trace-pc edge bitmap, one fork per input, minimising).
//
// Targets (-T):
//   parse     from_string_to_vector(): the bytes are a string handed to the REAL parser in an exact-size heap buffer that ends with a NUL (that is what the server
//             effectively provides; an unterminated buffer would report bugs the server cannot reach).  Oracles: no crash / UB / sanitizer report; on success dims <= cap
//             and every value finite; DIFFERENTIAL against an independent strict tokenizer (grammar: ws '[' ws num (ws ',' ws num)* ws ']' ws, decimal numbers only):
//             accepts what the grammar does not (hex floats, ...), rejects what it accepts (denormals: KNOWN, reported only with -k), different values.
//   format    from_vector_to_string(): random float bit patterns (NaN, Inf, denormals), tiny / odd output sizes (the "..." truncation path), unaligned input,
//             optional in-place output.  Oracles: no overrun (exact-size heap buffer), length <= size, a closing ']' unless truncated, parse(format(x)) succeeds
//             with values within 1e-5 relative (finite, normal values only).
//   distance  euclidean_squared / cosine / dot / manhattan on every available SIMD tier with odd dimensions, unaligned pointers and extreme values.  Oracles from the
//             header's own contract: all tiers BIT-IDENTICAL; finite inputs give finite euclid/manhattan/dot, euclid and manhattan >= 0; cosine is +Inf for a zero
//             vector, NaN for non-finite elements, else in [0, 2]; symmetric (bitwise); euclid/manhattan within dims*2^-22 relative of a long double reference.
//
// Build: see build.sh   Run: ./vector_fuzz -T parse|format|distance -o OUT -s SEEDDIR -n SECONDS [-k] [-t TIMEOUT_S] [-S RNGSEED] [-R FILE]
#include <algorithm>
#include <cfloat>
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
#include <string>
#include <sys/mman.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <unistd.h>
#include <vector>
#include <dirent.h>
#include <chrono>

#include "mysql/strings/m_ctype.h"
#include "vector-common/vector_conversion.h"
#include "vector-common/vector_distance.h"

// ------------------------------------------------------------------------------------------------------------------------------
// coverage hook (same as hnsw_fuzz)
// ------------------------------------------------------------------------------------------------------------------------------
static constexpr size_t MAP_SIZE = 1 << 16;
static uint8_t *g_map = nullptr;
extern "C" __attribute__((no_sanitize_coverage)) void __sanitizer_cov_trace_pc(void) {
  static thread_local uintptr_t prev = 0;
  if (!g_map) return;
  const uintptr_t cur = reinterpret_cast<uintptr_t>(__builtin_return_address(0));
  const uint32_t h = uint32_t((cur >> 2) ^ (cur >> 14) * 0x9E3779B1u);
  uint8_t &c = g_map[(h ^ prev) & (MAP_SIZE - 1)];
  if (c != 255) c++;
  prev = h >> 1;
}

namespace {
bool g_trace = false;
bool g_known = false;        // -k: also treat the KNOWN deviations as findings
std::string g_target = "parse";
std::map<std::string, size_t> g_known_seen;     // known deviations met (parse), counted, not findings

[[noreturn]] void fuzz_fail(const char *fmt, ...) __attribute__((format(printf, 1, 2)));
void fuzz_fail(const char *fmt, ...) {
  va_list ap; va_start(ap, fmt);
  std::fputs("FUZZ_FAIL: ", stderr);
  std::vfprintf(stderr, fmt, ap);
  std::fputc('\n', stderr);
  va_end(ap);
  std::abort();
}
#define TRACE(...) do { if (g_trace) { std::fprintf(stderr, __VA_ARGS__); std::fputc('\n', stderr); } } while (0)

struct Reader {            // consumes the fuzz input; past the end it returns zeros
  const uint8_t *d; size_t n, i = 0;
  Reader(const uint8_t *data, size_t size) : d(data), n(size) {}
  uint8_t u8() { return i < n ? d[i++] : (i++, 0); }
  uint32_t u32() { uint32_t v = 0; for (int k = 0; k < 4; k++) v |= uint32_t(u8()) << (8 * k); return v; }
  size_t left() const { return i < n ? n - i : 0; }
};

const CHARSET_INFO *charset_of(uint8_t b) {
  switch (b % 5) {
    case 0: return &my_charset_latin1;
    case 1: return &my_charset_utf8mb4_0900_ai_ci;
    case 2: return &my_charset_utf8mb4_bin;
    case 3: return &my_charset_utf8mb3_bin;
    default: return &my_charset_bin;
  }
}
std::string show(const std::string &s, size_t max = 60) {
  std::string o;
  for (size_t i = 0; i < s.size() && o.size() < max; i++) { unsigned char c = s[i]; if (c >= 32 && c < 127) o += char(c); else { char b[8]; std::snprintf(b, sizeof b, "\\x%02x", c); o += b; } }
  if (s.size() > 0 && o.size() >= max) o += "...";
  return o;
}
float f_from_bits(uint32_t b) { float f; std::memcpy(&f, &b, 4); return f; }
uint32_t bits_of(float f) { uint32_t b; std::memcpy(&b, &f, 4); return b; }
bool is_denormal(float f) { return std::fpclassify(f) == FP_SUBNORMAL; }

// ----------------------------------------------------------------------------------------------------------------------------
// target 1: parse
// ----------------------------------------------------------------------------------------------------------------------------
bool is_ws(char c) { return c == ' ' || c == '\t' || c == '\n' || c == '\v' || c == '\f' || c == '\r'; }

// Independent strict tokenizer.  Returns true = the grammar accepts.  'tokens' = the number tokens.
bool ref_accepts(const std::string &s, size_t max_dims, std::vector<std::string> *tokens, std::string *why) {
  size_t p = 0, n = s.size();
  auto skip = [&] { while (p < n && is_ws(s[p])) p++; };
  skip();
  if (p >= n || s[p] != '[') { *why = "no '['"; return false; }
  p++;
  for (;;) {
    skip();
    size_t st = p;
    if (p < n && (s[p] == '+' || s[p] == '-')) p++;
    size_t digits = 0, frac = 0;
    while (p < n && std::isdigit((unsigned char)s[p])) { p++; digits++; }
    if (p < n && s[p] == '.') { p++; while (p < n && std::isdigit((unsigned char)s[p])) { p++; frac++; } }
    if (digits + frac == 0) { *why = "no number"; return false; }
    if (p < n && (s[p] == 'e' || s[p] == 'E')) {
      size_t q = p + 1; if (q < n && (s[q] == '+' || s[q] == '-')) q++;
      size_t ed = 0; while (q < n && std::isdigit((unsigned char)s[q])) { q++; ed++; }
      if (ed == 0) { *why = "bad exponent"; return false; }
      p = q;
    }
    tokens->push_back(s.substr(st, p - st));
    if (tokens->size() > max_dims) { *why = "too many dims"; return false; }
    skip();
    if (p < n && s[p] == ',') { p++; continue; }
    if (p < n && s[p] == ']') { p++; break; }
    *why = "expected , or ]"; return false;
  }
  skip();
  if (p != n) { *why = "trailing characters"; return false; }
  return true;
}

void run_parse(const uint8_t *data, size_t size) {
  Reader r(data, size);
  const uint8_t b0 = r.u8(), b1 = r.u8();
  const CHARSET_INFO *cs = charset_of(b0);
  const bool overlap = b0 & 0x80;
  const uint32_t cap = (b1 >= 240) ? 16383 : 1 + b1 % 20;
  std::string s; while (r.left()) s += char(r.u8());
  const size_t out_bytes = size_t(cap) * 4;
  // exact-size heap buffers; the string is NUL terminated (the server's practical contract)
  const size_t shift = overlap ? size_t((b1 >> 6) & 3) * 4 : 0;       // the output may start inside the input (a multiple of 4 keeps the floats aligned)
  const size_t buf_len = overlap ? std::max(s.size() + 1, out_bytes + shift) : s.size() + 1;
  char *in = static_cast<char *>(std::malloc(buf_len)); std::memcpy(in, s.data(), s.size()); in[s.size()] = 0;
  char *out = overlap ? in + shift : static_cast<char *>(std::malloc(out_bytes ? out_bytes : 1));
  uint32_t dims = cap;
  // reference for the overlapping call: the same input parsed with separate buffers
  std::string rin = s + std::string(1, '\0'); std::vector<char> rout(out_bytes ? out_bytes : 1); uint32_t rdims = cap; bool rerr = true;
  if (overlap) rerr = from_string_to_vector(cs, &rin[0], uint32_t(s.size()), rout.data(), &rdims);
  TRACE("parse cs=%u cap=%u overlap=%d input='%s'", unsigned(b0 % 5), cap, int(overlap), show(s).c_str());
  const bool err = from_string_to_vector(cs, in, uint32_t(s.size()), out, &dims);
  if (!err && dims > cap) fuzz_fail("parse accepted %u dims, the cap was %u", dims, cap);
  if (overlap) {      // an output that overlaps the input must give exactly what separate buffers give
    if (err != rerr) fuzz_fail("overlapping output (shift %zu): error %d, with separate buffers %d, input '%s'", shift, int(err), int(rerr), show(s).c_str());
    if (!err && (dims != rdims || std::memcmp(out, rout.data(), size_t(dims) * 4) != 0)) fuzz_fail("overlapping output (shift %zu) differs from the separate-buffer result, %u dims, input '%s'", shift, dims, show(s).c_str());
  }
  std::vector<float> got;
  if (!err) {
    for (uint32_t i = 0; i < dims; i++) { float f; std::memcpy(&f, out + i * 4, 4); got.push_back(f); if (!std::isfinite(f)) fuzz_fail("parse accepted a non-finite value (element %u)", i); }
  }
  // the differential applies to the ascii-based charsets and to the original string (with overlap the input is overwritten by the output)
  const bool ascii = cs != &my_charset_bin ? true : true;
  bool all_ascii = true; for (unsigned char ch : s) if (ch >= 0x80) all_ascii = false;
  if (!overlap && ascii && cs != &my_charset_bin && all_ascii) {
    std::vector<std::string> tokens; std::string why;
    const bool ref_ok = ref_accepts(s, cap, &tokens, &why);
    if (!err && !ref_ok) {
      std::string cat = "accepts input outside the grammar";
      if (s.find("0x") != std::string::npos || s.find("0X") != std::string::npos) cat = "accepts a hexadecimal float";
      else if (why == "no number") cat = "accepts input with a missing number";
      else if (why == "trailing characters") cat = "accepts trailing characters";
      else if (why == "expected , or ]") cat = "accepts a malformed separator";
      if (cat == "accepts a hexadecimal float") {      // KNOWN quirk (strtof): STRING_TO_VECTOR('[0x10]') is [16] in SQL
        if (g_known) fuzz_fail("KNOWN %s: '%s'", cat.c_str(), show(s).c_str());
      } else fuzz_fail("%s: '%s' (grammar says: %s)", cat.c_str(), show(s).c_str(), why.c_str());
    }
    if (err && ref_ok) {
      bool known = false, overflow = false;
      for (const auto &t : tokens) { errno = 0; float f = std::strtof(t.c_str(), nullptr); if (std::isinf(f)) overflow = true; else if (errno == ERANGE) known = true; }
      if (overflow) { std::free(in); if (!overlap) std::free(out); return; }       // a value beyond float range is correctly rejected
      if (known) { g_known_seen["rejects a value that underflows float32 / is denormal (known class)"]++; if (g_known) fuzz_fail("KNOWN rejects an underflowing / denormal value: '%s'", show(s).c_str()); }
      else fuzz_fail("rejects a valid vector: '%s' (cap %u)", show(s).c_str(), cap);
    }
    if (!err && ref_ok) {
      if (tokens.size() != got.size()) fuzz_fail("parsed %zu dims, the grammar has %zu", got.size(), tokens.size());
      for (size_t i = 0; i < got.size(); i++) {
        const float want = std::strtof(tokens[i].c_str(), nullptr);
        if (bits_of(want) != bits_of(got[i])) fuzz_fail("element %zu is %a, strtof of '%s' is %a", i, double(got[i]), tokens[i].c_str(), double(want));
      }
    }
  }
  std::free(in); if (!overlap) std::free(out);
}

// ----------------------------------------------------------------------------------------------------------------------------
// target 2: format (+ round trip through the parser)
// ----------------------------------------------------------------------------------------------------------------------------
void run_format(const uint8_t *data, size_t size) {
  Reader r(data, size);
  const uint32_t dims = r.u8() % 40;
  uint32_t osz = (uint32_t(r.u8()) | (uint32_t(r.u8()) << 8)) % 400;
  const uint8_t flags = r.u8();
  const bool contract = (flags & 8) && dims >= 1;          // the server's own sizing: 16 bytes per value (Item_func_from_vector::per_value_chars), no truncation possible
  if (contract) osz = dims * 16;
  const bool overlap = flags & 4; const uint32_t off = flags & 3;
  const bool inside = overlap && (flags & 16) && dims >= 2;          // the output starts INSIDE the input (a shift that is a multiple of 4), not at its start
  const size_t ishift = inside ? size_t(4) * (1 + (flags >> 5) % (dims - 1)) : 0;
  std::vector<float> vals(dims);
  for (uint32_t i = 0; i < dims; i++) vals[i] = f_from_bits(r.u32());
  const size_t in_bytes = size_t(dims) * 4;
  const size_t buf_len = overlap ? std::max<size_t>(std::max<size_t>(in_bytes + off, osz), ishift + osz) + 1 : osz + 1;
  char *inbuf = static_cast<char *>(std::malloc(in_bytes + off + 1));
  for (uint32_t i = 0; i < dims; i++) std::memcpy(inbuf + off + i * 4, &vals[i], 4);
  char *out = overlap ? static_cast<char *>(std::malloc(buf_len)) : static_cast<char *>(std::malloc(osz ? osz : 1));
  if (overlap) { std::memcpy(out + (inside ? 0 : off), inbuf + off, in_bytes); }          // output buffer == input buffer
  const char *input = overlap ? out + (inside ? 0 : off) : inbuf + off;
  char *ostart = inside ? out + ishift : out;
  if (overlap && !contract && !g_known && osz < dims * 16) { std::free(inbuf); std::free(out); return; }       // KNOWN latent: the unclamped length makes the final memcpy overrun in this unreachable configuration
  uint32_t len = osz;
  TRACE("format dims=%u size=%u overlap=%d off=%u", dims, osz, int(overlap), off);
  const bool err = from_vector_to_string(input, dims, ostart, &len);
  if (!err && overlap && (contract || osz >= dims * 16) && len <= osz) {          // no truncation possible: the overlapping call must give exactly the separate-buffer result
    std::vector<char> rin(in_bytes + 1), rout(osz ? osz : 1); for (uint32_t i = 0; i < dims; i++) std::memcpy(rin.data() + i * 4, &vals[i], 4);
    uint32_t rlen = osz; const bool rerr = from_vector_to_string(rin.data(), dims, rout.data(), &rlen);
    if (rerr || rlen != len || std::memcmp(ostart, rout.data(), len) != 0) fuzz_fail("overlapping format (shift %zu, dims %u) differs from the separate-buffer result: len %u vs %u, error %d", ishift, dims, len, rlen, int(rerr));
  }
  if (err) { if (contract) fuzz_fail("format failed although the buffer has 16 bytes per value (dims %u)", dims); std::free(inbuf); std::free(out); return; }
  if (len > osz) {
    if (contract) fuzz_fail("format reported length %u for a buffer of %u with the server's 16 bytes per value (dims %u)", len, osz, dims);
    // KNOWN latent flaw: in the "..." truncation branch snprintf returns the would-be length (3) even when 1-2 bytes were left, and the code adds it unclamped.
    // The server sizes the buffer at 16 bytes per value (a value needs at most 13), so that branch cannot be reached through SQL.
    if (!g_known) { std::free(inbuf); std::free(out); return; }
  }
  if (len > osz) fuzz_fail("format reported length %u for a buffer of %u (dims %u); the last bytes written are '%s'", len, osz, dims, show(std::string(ostart + (osz > 24 ? osz - 24 : 0), std::min<uint32_t>(osz, 24)), 60).c_str());
  if (dims >= 1 && len >= 1) {
    const char *o = ostart;
    if (o[0] != '[') fuzz_fail("format output does not start with '['");
    const bool truncated = len >= 3 && std::memcmp(o + len - 3, "...", 3) == 0;
    size_t eff = len; while (eff > 0 && o[eff - 1] == '\0') eff--;           // the length may include the terminating NUL the clipped "..." leaves behind
    const bool clipped = !truncated && eff >= 1 && o[eff - 1] == '.' && len + 1 >= osz;      // the same latent flaw: "..." cut to ".." or "." by a full buffer
    if (clipped && !contract && !g_known) { std::free(inbuf); std::free(out); return; }
    if (contract && (truncated || clipped)) fuzz_fail("format truncated its output although the buffer has 16 bytes per value (dims %u)", dims);
    if (!truncated && o[len - 1] != ']') fuzz_fail("format output of %u dims (buffer %u, length %u) is not closed and not marked truncated; it ends with '%s'", dims, osz, len, show(std::string(o + (len > 20 ? len - 20 : 0), std::min<uint32_t>(len, 20))).c_str());
    for (uint32_t i = 0; i < len; i++) { const char c = o[i]; if (!(std::isdigit((unsigned char)c) || std::strchr("[],.+-enaif", c))) fuzz_fail("format wrote an unexpected character 0x%02x", (unsigned char)c); }
    // round trip: finite normal values only, and not truncated
    bool clean = !truncated;
    for (float f : vals) if (!std::isfinite(f) || is_denormal(f) || (f != 0 && std::fabs(f) < 1.18e-38f)) clean = false;      // near FLT_MIN '%.5e' rounds DOWN into the subnormal range, which the parser refuses (known class)
    if (clean) {
      std::string text(o, len); char *tin = static_cast<char *>(std::malloc(len + 1)); std::memcpy(tin, text.data(), len); tin[len] = 0;
      std::vector<float> back(dims);
      uint32_t bd = dims;
      const bool perr = from_string_to_vector(&my_charset_latin1, tin, len, reinterpret_cast<char *>(back.data()), &bd);
      if (perr || bd != dims) fuzz_fail("the parser rejects the formatter's own output ('%s', %u dims): err=%d dims=%u", show(text).c_str(), dims, int(perr), bd);
      for (uint32_t i = 0; i < dims; i++) {
        const double a = vals[i], b = back[i];
        if (std::fabs(a - b) > 1e-5 * std::fabs(a) + 1e-37) fuzz_fail("round trip changed element %u: %a -> %a", i, a, b);
      }
      std::free(tin);
    }
  }
  std::free(inbuf); std::free(out);
}

// ----------------------------------------------------------------------------------------------------------------------------
// target 3: distance on every SIMD tier
// ----------------------------------------------------------------------------------------------------------------------------
const uint32_t kDims[] = {1, 2, 3, 4, 5, 7, 8, 9, 15, 16, 17, 31, 32, 33, 63, 64, 65, 100, 127, 128, 129, 255, 256, 257, 383, 384, 385, 768, 1000, 1536, 2500};
const float kPalette[] = {0.0f, -0.0f, 1.0f, -1.0f, 0.5f, 2.0f, 1e-45f, -1e-45f, 1e-38f, 1e-30f, -1e-30f, 1e30f, -1e30f, 1e19f, 1e20f, 1e-19f, 1e-20f, 3e38f, FLT_MAX, -FLT_MAX,
                          FLT_MIN, 123.456f, -7.25f, 1e10f};
const float kNonFinite[] = {NAN, INFINITY, -INFINITY};
struct Out { double e, c, d, m; };
double dbits_eq(double a, double b) { return std::memcmp(&a, &b, 8) == 0; }
bool same_or_both_nan(double a, double b) { return (std::isnan(a) && std::isnan(b)) || dbits_eq(a, b); }      // NaN sign / payload follow the operand order: any NaN is NaN

void run_distance(const uint8_t *data, size_t size) {
  Reader r(data, size);
  const uint32_t dims = kDims[r.u8() % (sizeof kDims / sizeof kDims[0])];
  const uint32_t offa = r.u8() & 3, offb = r.u8() & 3;
  const uint8_t mode = r.u8() % 4;
  std::vector<float> A(dims), B(dims);
  for (int pass = 0; pass < 2; pass++) {
    std::vector<float> &V = pass ? B : A;
    for (uint32_t i = 0; i < dims; i++) {
      const uint32_t raw = r.u32();
      switch (mode) {
        case 0: V[i] = f_from_bits(raw); break;                                                     // any bit pattern
        case 1: V[i] = kPalette[raw % (sizeof kPalette / sizeof kPalette[0])]; break;                // edge values
        case 2: V[i] = float(int32_t(raw) % 2000 - 1000) / 8.0f; break;                             // moderate
        default: V[i] = (raw % 29 == 0) ? kNonFinite[raw % 3] : kPalette[(raw >> 8) % (sizeof kPalette / sizeof kPalette[0])]; break;   // edge values + some NaN/Inf
      }
    }
  }
  char *pa = static_cast<char *>(std::malloc(dims * 4 + offa)), *pb = static_cast<char *>(std::malloc(dims * 4 + offb));   // exact size, deliberately unaligned
  std::memcpy(pa + offa, A.data(), dims * 4); std::memcpy(pb + offb, B.data(), dims * 4);
  const char *a = pa + offa, *b = pb + offb;
  bool finite = true, a_zero = true, b_zero = true, nonfinite = false;
  for (uint32_t i = 0; i < dims; i++) { if (!std::isfinite(A[i]) || !std::isfinite(B[i])) { finite = false; nonfinite = true; } if (A[i] != 0.0f) a_zero = false; if (B[i] != 0.0f) b_zero = false; }
  TRACE("distance dims=%u mode=%u offa=%u offb=%u finite=%d", dims, unsigned(mode), offa, offb, int(finite));
  const VectorDistanceTier tiers[] = {VectorDistanceTier::Scalar, VectorDistanceTier::Sse42, VectorDistanceTier::Avx2, VectorDistanceTier::Avx512f};
  Out first{}, firstr{}; bool have = false; const char *first_label = "";
  for (VectorDistanceTier t : tiers) {
    if (!vector_distance_tier_available(t)) continue;
    init_vector_distance_functions_tier(t);
    const Out o{vector_distance_euclidean_squared(a, b, dims), vector_distance_cosine(a, b, dims), vector_distance_dot(a, b, dims), vector_distance_manhattan(a, b, dims)};
    const Out rv{vector_distance_euclidean_squared(b, a, dims), vector_distance_cosine(b, a, dims), vector_distance_dot(b, a, dims), vector_distance_manhattan(b, a, dims)};
    const char *label = vector_distance_tier_label(t);
    if (!have) { first = o; firstr = rv; have = true; first_label = label; }
    else {
      if (!dbits_eq(o.e, first.e)) fuzz_fail("euclidean_squared differs between tiers %s and %s (%.17g vs %.17g), dims %u", first_label, label, first.e, o.e, dims);
      if (!dbits_eq(o.c, first.c)) fuzz_fail("cosine differs between tiers %s and %s (%.17g vs %.17g), dims %u", first_label, label, first.c, o.c, dims);
      if (!dbits_eq(o.d, first.d)) fuzz_fail("dot differs between tiers %s and %s (%.17g vs %.17g), dims %u", first_label, label, first.d, o.d, dims);
      if (!dbits_eq(o.m, first.m)) fuzz_fail("manhattan differs between tiers %s and %s (%.17g vs %.17g), dims %u", first_label, label, first.m, o.m, dims);
    }
    // contract checks on this tier
    if (finite) {
      if (!std::isfinite(o.e) || o.e < 0) fuzz_fail("%s euclidean_squared of finite inputs is %.17g, dims %u", label, o.e, dims);
      if (!std::isfinite(o.m) || o.m < 0) fuzz_fail("%s manhattan of finite inputs is %.17g, dims %u", label, o.m, dims);
      if (!std::isfinite(o.d)) fuzz_fail("%s dot of finite inputs is %.17g (documented: always finite), dims %u", label, o.d, dims);
      if (a_zero || b_zero) { if (!(std::isinf(o.c) && o.c > 0)) fuzz_fail("%s cosine with a zero vector is %.17g, expected +Inf, dims %u", label, o.c, dims); }
      else if (!(o.c >= 0.0 && o.c <= 2.0)) fuzz_fail("%s cosine of finite non-zero vectors is %.17g, expected [0,2], dims %u", label, o.c, dims);
    } else if (nonfinite && !a_zero && !b_zero) {
      if (!std::isnan(o.c)) fuzz_fail("%s cosine with non-finite elements is %.17g, documented NaN, dims %u", label, o.c, dims);
    }
    // symmetry (bitwise)
    if (!same_or_both_nan(o.e, rv.e)) fuzz_fail("%s euclidean_squared is not symmetric (%.17g vs %.17g), dims %u", label, o.e, rv.e, dims);
    if (!same_or_both_nan(o.m, rv.m)) fuzz_fail("%s manhattan is not symmetric (%.17g vs %.17g), dims %u", label, o.m, rv.m, dims);
    if (!same_or_both_nan(o.d, rv.d)) fuzz_fail("%s dot is not symmetric (%.17g vs %.17g), dims %u", label, o.d, rv.d, dims);
    if (!same_or_both_nan(o.c, rv.c)) fuzz_fail("%s cosine is not symmetric (%.17g vs %.17g), dims %u", label, o.c, rv.c, dims);
    // long double reference for the non-cancelling sums
    if (finite) {
      long double re = 0, rm = 0; double scale = 1;
      for (uint32_t i = 0; i < dims; i++) { const long double d = (long double)A[i] - (long double)B[i]; re += d * d; rm += d < 0 ? -d : d; }
      (void)scale;
      const double tol = (dims + 8) * 1.2e-7 * 2;
      if (std::isfinite((double)re) && std::fabs(o.e - (double)re) > tol * (double)re + 1e-300) fuzz_fail("%s euclidean_squared %.17g is far from the long double reference %.17g, dims %u", label, o.e, (double)re, dims);
      if (std::isfinite((double)rm) && std::fabs(o.m - (double)rm) > tol * (double)rm + 1e-300) fuzz_fail("%s manhattan %.17g is far from the long double reference %.17g, dims %u", label, o.m, (double)rm, dims);
      // dot and cosine: the sum can cancel, so the bound is relative to sum |a_i b_i| (and for cosine to that over the norms)
      long double rd = 0, sab = 0, na = 0, nb = 0;
      for (uint32_t i = 0; i < dims; i++) { const long double x = A[i], y = B[i]; rd += x * y; sab += (x * y < 0 ? -(x * y) : x * y); na += x * x; nb += y * y; }
      if (std::isfinite((double)rd) && std::isfinite((double)sab) && std::fabs(o.d - (double)rd) > tol * (double)sab + 1e-300) fuzz_fail("%s dot %.17g is far from the long double reference %.17g, dims %u", label, o.d, (double)rd, dims);
      if (!a_zero && !b_zero && na > 0 && nb > 0) {
        const long double den = sqrtl(na * nb); long double rc = 1.0L - rd / den; if (rc < 0) rc = 0; if (rc > 2) rc = 2;
        const double tolc = tol * (1.0 + (double)(sab / den));
        if (std::isfinite((double)rc) && std::isfinite(o.c) && std::fabs(o.c - (double)rc) > tolc) fuzz_fail("%s cosine %.17g is far from the long double reference %.17g, dims %u", label, o.c, (double)rc, dims);
      }
    }
  }
  if (vector_is_zero(a, dims) != a_zero) fuzz_fail("vector_is_zero disagrees with a scan, dims %u", dims);
  std::free(pa); std::free(pb);
}

void run_target(const uint8_t *data, size_t size) {
  if (g_target == "parse") run_parse(data, size);
  else if (g_target == "format") run_format(data, size);
  else run_distance(data, size);
}
}  // namespace

// ------------------------------------------------------------------------------------------------------------------------------
// the engine (from hnsw_fuzz; the failure signature looks for frames in the vector sources)
// ------------------------------------------------------------------------------------------------------------------------------
using Bytes = std::vector<uint8_t>;
namespace {
std::mt19937_64 rng;
uint8_t virgin[MAP_SIZE];
int g_timeout = 10;
std::string g_live;

uint8_t bucket(uint8_t c) {
  if (c <= 3) return uint8_t(1u << (c - 1));
  if (c <= 7) return 8;
  if (c <= 15) return 16;
  if (c <= 31) return 32;
  if (c <= 127) return 64;
  return 128;
}

struct RunResult { int status = 0; bool crashed = false; bool new_cov = false; size_t edges = 0; };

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
      if (!(virgin[i] & b)) continue;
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

std::string describe(const std::string &log, int status) {
  std::string sig;
  size_t p;
  if ((p = log.find("FUZZ_FAIL: ")) != std::string::npos) {
    sig = log.substr(p + 11, log.find('\n', p) - p - 11);
    std::string norm;      // numbers and quoted text make equal bugs look different
    bool inq = false;
    for (char c : sig) {
      if (c == '\'') { inq = !inq; if (norm.empty() || norm.back() != '\'') norm += '\''; continue; }
      if (inq) continue;
      if (std::isdigit((unsigned char)c)) { if (norm.empty() || norm.back() != '#') norm += '#'; } else norm += c;
    }
    return "FUZZ_FAIL: " + norm;
  }
  if ((p = log.find("Assertion `")) != std::string::npos) return "assert: " + log.substr(p, log.find('\n', p) - p);
  auto frame = [&](size_t from) {
    for (const char *key : {"vector_conversion.cc:", "vector_distance.cc:", "vector_fuzz.cpp:"}) {
      size_t q = log.find(key, from);
      if (q == std::string::npos) continue;
      size_t s0 = log.rfind(" in ", q);
      return " @" + log.substr(s0 == std::string::npos ? q : s0, log.find('\n', q) - (s0 == std::string::npos ? q : s0));
    }
    return std::string();
  };
  if ((p = log.find("ERROR: AddressSanitizer: ")) != std::string::npos) return (log.substr(p, log.find('\n', p) - p) + frame(p)).substr(0, 220);
  if ((p = log.find("runtime error: ")) != std::string::npos) return "ubsan: " + log.substr(p, log.find('\n', p) - p).substr(0, 200) + frame(p);
  if (WIFSIGNALED(status) && WTERMSIG(status) == SIGALRM) return "HANG: no result within " + std::to_string(g_timeout) + " s";
  if (WIFSIGNALED(status)) return "killed by signal " + std::to_string(WTERMSIG(status)) + " without a message";
  return "exit status " + std::to_string(WEXITSTATUS(status)) + " without a message";
}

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
      case 3: { const uint8_t iv[] = {0, 1, 2, 16, 127, 128, 240, 255, '[', ']', ',', '.', 'e', '-', '+', ' ', 'x', '0'}; b[pos] = iv[rng() % sizeof iv]; break; }
      case 4: if (b.size() < 4096) { const size_t n = 1 + rng() % 8; for (size_t i = 0; i < n; i++) b.insert(b.begin() + pos, uint8_t(rng())); } break;
      case 5: if (b.size() > 4) { const size_t n = std::min<size_t>(1 + rng() % 16, b.size() - pos); b.erase(b.begin() + pos, b.begin() + pos + n); } break;
      case 6: if (b.size() < 4000) { const size_t n = std::min<size_t>(1 + rng() % 32, b.size() - pos); Bytes chunk(b.begin() + pos, b.begin() + pos + n); b.insert(b.begin() + pos, chunk.begin(), chunk.end()); } break;
      case 7: if (corpus.size() > 1) { const Bytes &o = corpus[rng() % corpus.size()]; if (!o.empty()) { const size_t from = rng() % o.size(), n = std::min<size_t>(1 + rng() % 24, o.size() - from); b.resize(std::max(b.size(), pos)); b.insert(b.begin() + std::min(pos, b.size()), o.begin() + from, o.begin() + from + n); } } break;
      case 8: if (b.size() < 4090) { const char *tok[] = {"[", "]", ",", "0x", "e5", "e-50", "inf", "nan", "1e-45", ".5", "-", "+", " ", "\t"}; const char *t = tok[rng() % 14]; for (const char *c = t; *c; c++) b.insert(b.begin() + std::min(pos, b.size()), uint8_t(*c)); } break;
    }
  }
  if (b.size() > 4096) b.resize(4096);
  return b;
}

Bytes minimise(Bytes in, const std::string &sig, const std::string &tmp, double budget_s) {
  const auto t0 = std::chrono::steady_clock::now();
  auto over = [&] { return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count() > budget_s; };
  auto still = [&](const Bytes &c) { return signature(c, tmp, nullptr, 1) == sig; };
  for (size_t chunk = in.size() / 2; chunk >= 1 && !over(); chunk /= 2) {
    for (size_t pos = 0; pos + chunk <= in.size() && !over();) {
      Bytes c(in.begin(), in.begin() + pos); c.insert(c.end(), in.begin() + pos + chunk, in.end());
      if (!c.empty() && still(c)) in = c; else pos += chunk;
    }
    if (chunk == 1) break;
  }
  for (size_t i = 0; i < in.size() && !over(); i++) { if (in[i] == 0) continue; Bytes c = in; c[i] = 0; if (still(c)) in = c; }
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
  int seconds = 60; uint64_t rseed = 1; bool replay = false; std::string replay_file;
  for (int i = 1; i < argc; i++) {
    const std::string a = argv[i];
    if (a == "-T" && i + 1 < argc) g_target = argv[++i];
    else if (a == "-o" && i + 1 < argc) out = argv[++i];
    else if (a == "-s" && i + 1 < argc) seeds = argv[++i];
    else if (a == "-n" && i + 1 < argc) seconds = std::atoi(argv[++i]);
    else if (a == "-t" && i + 1 < argc) g_timeout = std::atoi(argv[++i]);
    else if (a == "-S" && i + 1 < argc) rseed = std::strtoull(argv[++i], nullptr, 10);
    else if (a == "-k") g_known = true;
    else if (a == "-R" && i + 1 < argc) { replay = true; replay_file = argv[++i]; }
    else { std::fprintf(stderr, "usage: %s -T parse|format|distance [-o OUT] [-s SEEDDIR] [-n SECONDS] [-t TIMEOUT] [-S RNGSEED] [-k (known deviations are findings)] [-R FILE (replay with trace)]\n", argv[0]); return 2; }
  }
  if (g_target != "parse" && g_target != "format" && g_target != "distance") { std::fprintf(stderr, "unknown target %s\n", g_target.c_str()); return 2; }
  g_map = static_cast<uint8_t *>(mmap(nullptr, MAP_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED | MAP_ANONYMOUS, -1, 0));
  rng.seed(rseed);
  if (replay) {
    g_trace = true;
    const Bytes in = read_file(replay_file);
    std::fprintf(stderr, "replaying %zu bytes (target %s)\n", in.size(), g_target.c_str());
    run_target(in.data(), in.size());
    std::fprintf(stderr, "no finding\n");
    return 0;
  }
  mkdir(out.c_str(), 0755); mkdir((out + "/corpus").c_str(), 0755); mkdir((out + "/findings").c_str(), 0755);
  std::memset(virgin, 0xFF, sizeof virgin);
  const std::string tmp = out + "/.stderr";
  g_live = out + "/.live";
  std::vector<Bytes> corpus;
  std::map<std::string, int> found;
  size_t execs = 0, crashes = 0;
  auto t0 = std::chrono::steady_clock::now();
  auto elapsed = [&] { return std::chrono::duration<double>(std::chrono::steady_clock::now() - t0).count(); };
  auto handle = [&](const Bytes &in, const RunResult &r) {
    if (!r.crashed) { if (r.new_cov) { corpus.push_back(in); write_file(out + "/corpus/id" + std::to_string(corpus.size()) + ".bin", in); } return; }
    crashes++;
    const std::string first_log = slurp(g_live.c_str());
    const std::string first_sig = describe(first_log, r.status);
    std::string full;
    const std::string again = signature(in, tmp, &full, 3);
    const std::string sig = again.empty() ? "FLAKY (did not repeat) " + first_sig : first_sig;
    if (found[sig]++) return;
    std::printf("[%6.0fs] NEW FINDING: %s  (%zu bytes) - minimising\n", elapsed(), sig.c_str(), in.size()); std::fflush(stdout);
    const Bytes small = again.empty() ? in : minimise(in, first_sig, tmp, 60);
    std::string log = first_log; if (!again.empty()) signature(small, tmp, &log, 1);
    const std::string base = out + "/findings/f" + std::to_string(found.size());
    write_file(base + ".bin", small);
    FILE *f = std::fopen((base + ".txt").c_str(), "w");
    if (f) { std::fprintf(f, "%s\ntarget %s, input: %zu bytes (from %zu)\n\n%s\n", sig.c_str(), g_target.c_str(), small.size(), in.size(), log.substr(0, 6000).c_str()); std::fclose(f); }
    std::printf("           minimised to %zu bytes: %s.bin / .txt\n", small.size(), base.c_str()); std::fflush(stdout);
  };
  std::vector<std::string> files = list_dir(out + "/corpus");
  if (!seeds.empty()) for (const auto &f : list_dir(seeds)) files.push_back(f);
  for (const auto &f : files) { const Bytes b = read_file(f); if (b.empty()) continue; execs++; handle(b, run_one(b, nullptr)); }
  if (corpus.empty()) corpus.push_back(Bytes{0, 5, '[', '1', ',', '2', ']'});
  std::printf("target %s: start with %zu corpus inputs from %zu files\n", g_target.c_str(), corpus.size(), files.size());
  size_t last_report = 0;
  while (elapsed() < seconds) {
    const size_t pick = (rng() % 3 == 0) ? rng() % corpus.size() : corpus.size() - 1 - rng() % std::min<size_t>(corpus.size(), 16);
    const Bytes in = mutate(corpus[pick], corpus);
    execs++;
    handle(in, run_one(in, nullptr));
    if (execs - last_report >= 5000) {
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
