#!/bin/bash
# Copyright (c) 2026 Percona LLC
# Debug + ASan + coverage-instrumented 9.7 server for SQL-layer fuzzing.  Build dir is a sibling of bld_debug (untracked, the source tree stays clean).
#   -fsanitize-coverage=trace-pc  every edge calls __sanitizer_cov_trace_pc, which libcovrt.so provides (see covrt.c); every executable is linked against it.
SRC=${PS_SRC:?set PS_SRC to a Percona Server source tree}
RT=$(cd "$(dirname "$0")" && pwd)
B=$SRC/bld_fuzz
# the coverage runtime every instrumented executable is linked against
gcc -O2 -fPIC -shared "$RT/covrt.c" -o "$RT/libcovrt.so" || exit 1
mkdir -p $B && cd $B || exit 1
cmake -G Ninja $SRC -DCMAKE_BUILD_TYPE=Debug -DWITH_DEBUG=1 -DWITH_ASAN=ON -DMYSQL_MAINTAINER_MODE=ON \
  -DCMAKE_C_FLAGS="-fsanitize-coverage=trace-pc" \
  -DCMAKE_CXX_FLAGS="-U_FORTIFY_SOURCE -Wno-error -fsanitize-coverage=trace-pc" \
  -DCMAKE_EXE_LINKER_FLAGS="-Wl,--no-as-needed $RT/libcovrt.so -Wl,-rpath,$RT" \
  -DWITH_SSL=system -DWITH_CURL=system -DWITH_SASL=system -DWITH_FIDO=bundled -DWITH_LZ4=bundled -DWITH_ZLIB=bundled -DWITH_ZSTD=bundled \
  -DWITH_MYSQL_AI=OFF -DWITH_UNIT_TESTS=OFF -DWITH_ROUTER=OFF -DWITH_NDB=OFF -DWITH_PAM=OFF -DWITH_PERCONA_TELEMETRY=OFF -DWITH_SYSTEMD=OFF \
  -DWITH_AUTHENTICATION_KERBEROS=OFF -DWITH_AUTHENTICATION_WEBAUTHN=OFF -DWITH_LTO=OFF -DWITH_PACKAGE_FLAGS=OFF > cmake_configure.log 2>&1 || { echo CONFIGURE_FAILED > BUILD_STATUS; exit 1; }
echo CONFIGURED > BUILD_STATUS
ninja -j28 > make_build.log 2>&1 && echo BUILD_OK > BUILD_STATUS || echo BUILD_FAILED > BUILD_STATUS
