#!/bin/bash
# Copyright (c) 2026 Percona LLC
# GCC only.  Builds the REAL vector-common/vector_conversion.cc and vector_distance.cc (the latter with -ffp-contract=off, exactly as the server does, so that every SIMD tier is
# bit-identical) plus the server's String class, with ASan + UBSan and trace-pc coverage, and links the build tree's libmysys / libstrings / libmytime.
#   PS_SRC=<source tree>  PS_BLD=<build dir of that tree>     (both required)
set -e
S=${PS_SRC:?set PS_SRC to a Percona Server source tree}
BD=${PS_BLD:?set PS_BLD to a build directory of that tree (libmysys, libstrings, libmytime)}
INC="-I$S -I$S/include -I$S/sql -I$BD -I$BD/include -I$S/extra/unordered_dense/unordered_dense-4.4.0/include"
SAN="-fsanitize=address,undefined -fno-sanitize-recover=undefined"
COV="-fsanitize-coverage=trace-pc"
BASE="-std=c++20 -O1 -g -fno-omit-frame-pointer $SAN"
OUT=${OUT:-.}
g++ $BASE $COV $INC -c $S/vector-common/vector_conversion.cc -o $OUT/vc.o
g++ $BASE $COV -ffp-contract=off $INC -c $S/vector-common/vector_distance.cc -o $OUT/vd.o
[ -f $OUT/ss.o ] || g++ $BASE $INC -c $S/sql-common/sql_string.cc -o $OUT/ss.o
g++ $BASE $COV -Wall -Wno-unused-function $INC -c vector_fuzz.cpp -o $OUT/vf.o
g++ $SAN $OUT/vf.o $OUT/vc.o $OUT/vd.o $OUT/ss.o -o vector_fuzz $BD/archive_output_directory/libmysys.a $BD/archive_output_directory/libstrings.a $BD/archive_output_directory/libmytime.a -lpthread -ldl -lrt
echo "built vector_fuzz ($(vc=$S/vector-common; git -C $S log -1 --format=%h 2>/dev/null))"
