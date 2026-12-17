#!/usr/bin/env python3
# Copyright (c) 2026 Percona LLC
"""Turn MySQL's own test suite (mysql-test/t/*.test) into seed programs for server_fuzz.py: windows of consecutive SQL statements from one test, so a CREATE and the statements that use it stay together.
Only statements that cannot damage a long-lived server are kept (no GLOBAL / PERSIST, no DROP DATABASE, users, events, files, sleeps, shutdown ...).
  mtr_seed_extract.py OUTDIR [--per-file 3] [--window 5] [--max 8000]     -> OUTDIR/w1/queue/*.prog, usable with  server_fuzz.py --seed-dir OUTDIR"""

import argparse
import collections
import glob
import os
import random
import re

ap = argparse.ArgumentParser()
ap.add_argument("out")
ap.add_argument(
    "--src", required=True, help="a Percona Server source tree's mysql-test/t directory"
)
ap.add_argument("--per-file", type=int, default=3)
ap.add_argument("--window", type=int, default=5)
ap.add_argument("--max", type=int, default=8000)
ap.add_argument("--seed", type=int, default=1)
a = ap.parse_args()
ALLOW = {
    "SELECT",
    "INSERT",
    "UPDATE",
    "DELETE",
    "REPLACE",
    "CREATE",
    "ALTER",
    "DROP",
    "WITH",
    "VALUES",
    "TABLE",
    "SET",
    "PREPARE",
    "EXECUTE",
    "DEALLOCATE",
    "CALL",
    "EXPLAIN",
    "ANALYZE",
    "OPTIMIZE",
    "CHECK",
    "TRUNCATE",
    "RENAME",
    "LOCK",
    "UNLOCK",
    "HANDLER",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "START",
    "DO",
    "REPAIR",
    "CHECKSUM",
    "SHOW",
    "DESCRIBE",
    "DESC",
    "RELEASE",
    "XA",
    "(",
}
BAD = re.compile(
    r"\b(GLOBAL|PERSIST|PERSIST_ONLY|SHUTDOWN|RESTART|KILL|FLUSH|RESET|CHANGE|INSTALL|UNINSTALL|GRANT|REVOKE|DEFINER|SLEEP|BENCHMARK|GET_LOCK|MASTER_POS_WAIT|SOURCE_POS_WAIT|WAIT_FOR|"
    r"LOAD_FILE|OUTFILE|DUMPFILE|INFILE|MASTER|REPLICA|SLAVE|BINLOG|PURGE|CLONE|BACKUP|KEYRING|AUDIT|MYSQL\.|PERFORMANCE_SCHEMA\.|SYS\.|INFORMATION_SCHEMA\.|DATABASE|SCHEMA|USER|ROLE|EVENT|TABLESPACE|"
    r"SERVER|RESOURCE|LOGFILE|INSTANCE|SOURCE|PLUGIN|COMPONENT|SECONDARY_ENGINE|NDB|FEDERATED|ARCHIVE|MEMORY|HEAP)\b|\$|\{|\}|[^\x00-\x7f]",
    re.IGNORECASE,
)
BAD_SHAPE = re.compile(
    r"(REPEAT|LPAD|RPAD|SPACE|CONCAT)\s*\([^)]*\b\d{7,}\b|\bSHOW\b(?!\s+CREATE)",
    re.IGNORECASE,
)
MT = re.compile(
    r"^(let|eval|source|connect|connection|disconnect|echo|error|exec|send|reap|sleep|if|while|end|query|replace_result|replace_column|replace_regex|sorted_result|dirty_close|real_sleep|inc|dec|expr|die|exit|perl|"
    r"disable_\w+|enable_\w+|save_master_pos|sync_with_master|vertical_results|horizontal_results|query_vertical|query_horizontal|require|remove_file|copy_file|write_file|append_file|mkdir|rmdir|cat_file|diff_files|"
    r"list_files|lowercase_result|result_format|skip|wait_for_slave_to_stop|change_user|ping|reset_connection|start_timer|end_timer|output|character_set|shutdown_server|send_eval)\b",
    re.IGNORECASE,
)


def statements(path):
    delim = ";"
    buf = []
    out = []
    for raw in open(path, errors="replace"):
        s = raw.rstrip("\n")
        t = s.strip()
        if not buf:
            if not t or t.startswith(("#", "--")) or t in ("{", "}"):
                continue
            m = re.match(r"delimiter\s+(\S+?)\s*;?\s*$", t, re.IGNORECASE)
            if m:
                delim = m.group(1)
                continue
        buf.append(s)
        j = "\n".join(buf).rstrip()
        if j.endswith(delim):
            st = j[: -len(delim)].strip()
            buf = []
            if st and not MT.match(st) and not st.startswith("}"):
                out.append(st)
        elif len(buf) > 60:
            buf = []
    return out


def ok(st):
    if len(st) > 1800 or "\n;;\n" in st or "\x01" in st or "\x03" in st:
        return False
    w = re.match(r"[A-Za-z_(]+|\(", st)
    if not w or w.group(0).upper() not in ALLOW:
        return False
    return not (BAD.search(st) or BAD_SHAPE.search(st))


rng = random.Random(a.seed)
files = sorted(glob.glob(a.src + "/*.test"))
wins = []
kinds = collections.Counter()
total = 0
for f in files:
    sts = [s for s in statements(f) if ok(s)]
    total += len(sts)
    if len(sts) < 2:
        continue
    starts = list(range(0, max(1, len(sts) - a.window + 1), a.window))
    rng.shuffle(starts)
    for st0 in starts[: a.per_file]:
        w = sts[st0 : st0 + a.window]
        wins.append((os.path.basename(f), w))
        for s in w:
            kinds[re.match(r"[A-Za-z_(]+|\(", s).group(0).upper()] += 1
rng.shuffle(wins)
wins = wins[: a.max]
qd = os.path.join(a.out, "w1", "queue")
os.makedirs(qd, exist_ok=True)
for i, (name, w) in enumerate(wins):
    open("%s/mtr%05d.prog" % (qd, i), "w").write(
        "\n;;\n".join("\x01stmt\x02" + s + "\x03" for s in w)
    )
print(
    "%d test files, %d usable statements, %d seed programs written to %s"
    % (len(files), total, len(wins), qd)
)
print(
    "statement kinds in the seeds:",
    ", ".join("%s %d" % kv for kv in kinds.most_common(14)),
)
