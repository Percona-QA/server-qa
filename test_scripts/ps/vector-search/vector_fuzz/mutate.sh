#!/bin/bash
# Copyright (c) 2026 Percona LLC
# Negative control for the fuzzer: plant one bug in a COPY of vector-common, build a mutant binary, and require the fuzzer to find it.
#   mutate.sh NAME FILE 'sed expression'  TARGET     (e.g. mutate.sh d1 vector_distance.cc 's/for (uint32_t w = W \/ 2;/for (uint32_t w = W \/ 4;/' distance)
set -e
NAME=$1; FILE=$2; EXPR=$3; TARGET=$4
S=${PS_SRC:?set PS_SRC to a Percona Server source tree}; BD=${PS_BLD:?set PS_BLD to a build directory of that tree}
M=/tmp/vf_mut/$NAME; rm -rf $M; mkdir -p $M/vector-common; cp $S/vector-common/* $M/vector-common/
cp $M/vector-common/$FILE $M/vector-common/$FILE.orig
sed -i "$EXPR" $M/vector-common/$FILE
if cmp -s $M/vector-common/$FILE $M/vector-common/$FILE.orig; then echo "MUTATION DID NOT APPLY ($NAME)"; exit 3; fi
INC="-I$M -I$S -I$S/include -I$S/sql -I$BD -I$BD/include -I$S/extra/unordered_dense/unordered_dense-4.4.0/include"
BASE="-std=c++20 -O1 -g -fno-omit-frame-pointer -fsanitize=address,undefined -fno-sanitize-recover=undefined -fsanitize-coverage=trace-pc"
case $FILE in
  vector_conversion.cc) g++ $BASE $INC -c $M/vector-common/vector_conversion.cc -o $M/vc.o; cp vd.o $M/vd.o ;;
  vector_distance.cc)   g++ $BASE -ffp-contract=off $INC -c $M/vector-common/vector_distance.cc -o $M/vd.o; cp vc.o $M/vc.o ;;
esac
g++ -fsanitize=address,undefined vf.o $M/vc.o $M/vd.o ss.o -o $M/vector_fuzz $BD/archive_output_directory/libmysys.a $BD/archive_output_directory/libstrings.a $BD/archive_output_directory/libmytime.a -lpthread -ldl -lrt
rm -rf $M/out; timeout 200 $M/vector_fuzz -T $TARGET -o $M/out -s seeds_$TARGET -n ${SECS:-90} 2>&1 | grep -E "NEW FINDING|^done" | head -3 | cut -c1-200
