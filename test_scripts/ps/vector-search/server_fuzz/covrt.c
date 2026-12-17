// Copyright (c) 2026 Percona LLC
#define _GNU_SOURCE
/* Coverage runtime for GCC -fsanitize-coverage=trace-pc, AFL-style edge map in a shared file.
 *   FUZZ_COV_FILE=/path   the 1 MiB bitmap lives in that file (mmap MAP_SHARED); a fuzzer process maps the same file, zeroes it before an input and reads it after.
 *   not set               counts go to a private dummy map (the server behaves normally, just slower).
 * Edge key = hash(previous pc, this pc), both rebased by the main program's load bias so keys survive restarts (ASLR / PIE).
 * `prev` is thread-local (initial-exec model = a plain %fs access, libcovrt.so is loaded at startup). A single global made the server's many threads pair their edges at random and filled the whole map. */
#include <stdint.h>
#include <stdlib.h>
#include <fcntl.h>
#include <unistd.h>
#include <sys/mman.h>
#define _GNU_SOURCE
#include <link.h>
#define MAP_BITS 20
#define MAP_SIZE (1u << MAP_BITS)
static volatile uintptr_t bias;
__attribute__((no_instrument_function)) static int first_obj(struct dl_phdr_info *i, size_t sz, void *d) { (void)sz; (void)d; bias = i->dlpi_addr; return 1; }   /* first object = the main program */
static uint8_t dummy[MAP_SIZE];
static uint8_t *volatile map = dummy;
static __thread uintptr_t prev __attribute__((tls_model("initial-exec")));   /* per thread: threads must not pair their edges with each other's last pc */

__attribute__((constructor(101), no_instrument_function)) static void covrt_init(void) {
  dl_iterate_phdr(first_obj, 0);
  const char *p = getenv("FUZZ_COV_FILE");
  if (!p) return;
  int fd = open(p, O_RDWR | O_CREAT, 0600);
  if (fd < 0) return;
  if (ftruncate(fd, MAP_SIZE) != 0) { close(fd); return; }
  void *m = mmap(0, MAP_SIZE, PROT_READ | PROT_WRITE, MAP_SHARED, fd, 0);
  close(fd);
  if (m != MAP_FAILED) map = (uint8_t *)m;
}

__attribute__((no_instrument_function)) void __sanitizer_cov_trace_pc(void) {
  uintptr_t pc = ((uintptr_t)__builtin_return_address(0) - bias) >> 1;
  uintptr_t h = (pc * 0x9E3779B1u) ^ (prev * 0x85EBCA6Bu) ^ (prev >> 7);
  uint8_t *m = map;
  uint8_t *c = &m[h & (MAP_SIZE - 1)];
  if (*c != 255) (*c)++;
  prev = pc;
}
