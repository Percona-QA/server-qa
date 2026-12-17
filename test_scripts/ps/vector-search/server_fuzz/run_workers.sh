#!/bin/bash
# Copyright (c) 2026 Percona LLC
# run_workers.sh OUTDIR N SECONDS [extra server_fuzz.py args]   N workers, each with a private instrumented server, importing each other's queues
OUT=$1; N=$2; S=$3; shift 3
mkdir -p "$OUT"
for i in $(seq 1 "$N"); do
  nohup python3 "$(dirname "$0")/server_fuzz.py" --out "$OUT" --worker "$i" --seconds "$S" --sync-every 120 "$@" > "$OUT/w$i.log" 2>&1 &
  sleep 8
done
echo "started $N workers, $S s, out $OUT"
