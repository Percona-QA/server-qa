#!/usr/bin/env python3
# Copyright (c) 2026 Percona LLC
"""Data shape x operation grid for the HNSW vector index, at the SQL level, with the own-vector oracle in every cell.

  shapes      line, lattice, ticket (a previously reported table, RAND(n+i)), dups5, dups40, outlier, clusters, sift (real SIFT-128), minilm (real MiniLM-384)
  operations  bulk_insert, bulk_shuffled, concurrent_insert, update_same, update_far, delete_reinsert, optimize, alter_add_key, alter_drop_add,
              restart_clean, restart_kill, replica

Every cell starts from a fresh table, performs the operation, then asks for EVERY row's own vector (k = 1, FORCE INDEX): the nearest answer must be an
identical vector (a duplicate of the vector is as good as the row, so duplicate shapes are fair). Also checked: the row count. A cell prints
"misses/rows"; 0 = clean. One server per shape process (a second source + replica pair for the replica cell).

  shape_op_grid.py --shapes line,lattice --ops bulk_insert,optimize --rows 2000 --trials 1 --out DIR
Results: DIR/<shape>.jsonl (one line per cell and trial), summarised by grid_report.py."""

import argparse
import json
import os
import random
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
import pymysql
from engine_lib import PS_ORIG, Eng

POOLS = (
    os.environ.get("VECTOR_POOLS", "") + "/"
)  # directory with sift128_rand.vec / minilm384.vec (only the sift / minilm shapes)
OPS = [
    "bulk_insert",
    "bulk_shuffled",
    "concurrent_insert",
    "update_same",
    "update_far",
    "delete_reinsert",
    "optimize",
    "alter_add_key",
    "alter_drop_add",
    "restart_clean",
    "restart_kill",
    "replica",
]
SHAPES = [
    "line",
    "lattice",
    "ticket",
    "dups5",
    "dups40",
    "outlier",
    "clusters",
    "sift",
    "minilm",
]
M = 16
EF = 0  # innodb_hnsw_ef_search for the checking connection (0 = the server default)
METRIC = "euclidean"


def key_sql(m=None):
    return "VECTOR KEY vk (v) TYPE hnsw (M = %d%s)" % (
        m or M,
        ", metric = cosine" if METRIC == "cosine" else "",
    )


# ---- the shapes ------------------------------------------------------------------------------------------------------------------
def mysql_rand(seed):  # MySQL RAND(seed), first value
    mx = 0x3FFFFFFF
    s1 = ((seed * 0x10001 + 55555555) & 0xFFFFFFFF) % mx
    s2 = ((seed * 0x10000001) & 0xFFFFFFFF) % mx
    s1 = (s1 * 3 + s2) % mx
    return s1 / mx


def gen(shape, total):
    """-> (dims, list of vectors); the first N are the base rows, the rest are fresh vectors of the same kind (for updates)"""
    rng = random.Random(7)
    if shape == "line":
        base, dirn = (0.31, 0.62, 0.17, 0.83), (0.7, -0.4, 0.9, 0.2)
        return 4, [
            [round(base[j] + i * 0.0007 * dirn[j], 6) for j in range(4)]
            for i in range(total)
        ]
    if shape == "lattice":
        return 8, [
            [round((0.6180339887 * (i + j) + 0.31) % 1.0, 6) for j in range(8)]
            for i in range(total)
        ]
    if shape == "ticket":
        return 8, [
            [round(mysql_rand(i + 1 + j), 6) for j in range(8)] for i in range(total)
        ]
    if shape in ("dups5", "dups40"):
        c = int(shape[4:])
        bases = [
            [round(rng.random(), 6) for _ in range(8)] for _ in range(total // c + 1)
        ]
        vs = [list(bases[i % len(bases)]) for i in range(total)]
        rng.shuffle(vs)
        return 8, vs
    if shape == "outlier":
        base, dirn = (0.31, 0.62, 0.17, 0.83), (0.7, -0.4, 0.9, 0.2)
        return 4, [
            (
                [round(rng.uniform(-1, 1), 4) for _ in range(4)]
                if i % 50 == 25
                else [round(base[j] + i * 0.0007 * dirn[j], 6) for j in range(4)]
            )
            for i in range(total)
        ]
    if shape == "clusters":
        ctr = [[rng.random() * 4 for _ in range(8)] for _ in range(20)]
        return 8, [
            [round(ctr[i % 20][j] + rng.gauss(0, 0.15), 5) for j in range(8)]
            for i in range(total)
        ]
    if shape in ("sift", "minilm"):
        f = POOLS + ("sift128_rand.vec" if shape == "sift" else "minilm384.vec")
        rows = [json.loads(line) for line in open(f) if line.strip()]
        if len(rows) < total:
            sys.exit("pool %s has only %d rows, %d needed" % (f, len(rows), total))
        return len(rows[0]), rows[:total]
    sys.exit("unknown shape " + shape)


def far_vec(vs, rng):
    """a point well outside the data: per dimension uniform in [min - 2 range, max + 2 range]"""
    d = len(vs[0])
    out = []
    for j in range(d):
        lo, hi = min(v[j] for v in vs), max(v[j] for v in vs)
        span = (hi - lo) or 1.0
        out.append(round(rng.uniform(lo - 2 * span, hi + 2 * span), 6))
    return out


# ---- a server ----------------------------------------------------------------------------------------------------------------------
def lit(v):
    return "STRING_TO_VECTOR('[" + ",".join("%.9g" % x for x in v) + "]')"


def parse(s):
    return [float(x) for x in s.strip("[]").split(",")]


def close(a, b):
    return len(a) == len(b) and all(
        abs(x - y) <= 1e-5 * max(1.0, abs(x), abs(y)) for x, y in zip(a, b)
    )


class Srv:
    def __init__(self, dims, tag, extra=None, port=None):
        self.dims = dims
        if port is None:
            import socket

            with socket.socket() as sk:
                sk.bind(("127.0.0.1", 0))
                port = sk.getsockname()[1]
        self.port = port
        self.e = Eng("percona", build=PS_ORIG, port=str(port), dims=dims, m=M, tag=tag)
        if extra:
            self.e.extra = list(extra)
        self.e.init_start()
        self.c = None
        self.connect()

    def connect(self):
        self.c = pymysql.connect(
            unix_socket=self.e.sock,
            user="root",
            database="test",
            autocommit=True,
            connect_timeout=30,
            read_timeout=1800,
        )
        if EF:
            self.q("SET SESSION innodb_hnsw_ef_search = %d" % EF)

    def conn(self):
        return pymysql.connect(
            unix_socket=self.e.sock,
            user="root",
            database="test",
            autocommit=True,
            connect_timeout=30,
            read_timeout=1800,
        )

    def q(self, sql, c=None):
        cur = (c or self.c).cursor()
        try:
            cur.execute(sql)
            return list(cur.fetchall())
        finally:
            cur.close()

    def create(self, key=True):
        self.q("DROP TABLE IF EXISTS t")
        k = ", " + key_sql() if key else ""
        self.q(
            "CREATE TABLE t (id BIGINT UNSIGNED PRIMARY KEY, v VECTOR(%d) NOT NULL%s)"
            % (self.dims, k)
        )

    def load(self, items, c=None, batch=500):
        for i in range(0, len(items), batch):
            self.q(
                "INSERT INTO t (id, v) VALUES "
                + ",".join("(%d,%s)" % (pk, lit(v)) for pk, v in items[i : i + batch]),
                c,
            )

    def own_misses(self, model):
        """rows whose own vector is not answered by an identical vector; also the row count.
        Under the cosine metric a row in the same DIRECTION counts as found too (cosine distance <= 1e-6): near-parallel vectors are ties there."""
        miss = []
        for pk, v in model.items():
            r = self.q(
                "SELECT id, VECTOR_TO_STRING(v), DISTANCE(v, %s, '%s') FROM t FORCE INDEX (vk) ORDER BY DISTANCE(v, %s, '%s') LIMIT 1"
                % (lit(v), METRIC, lit(v), METRIC)
            )
            ok = bool(r) and (
                close(parse(r[0][1]), [float("%.9g" % x) for x in v])
                or (
                    METRIC == "cosine"
                    and r[0][2] is not None
                    and float(r[0][2]) <= 1e-6
                )
            )
            if not ok:
                miss.append(pk)
        n = self.q("SELECT COUNT(*) FROM t")[0][0]
        return miss, n

    def restart(self, kill):
        try:
            self.c.close()
        except Exception:
            pass
        if kill:
            self.e.p.kill()
            self.e.p.wait()
        else:
            self.e.stop()
        self.e.start()
        self.connect()

    def stop(self):
        try:
            self.e.stop()
        finally:
            self.e.cleanup()


def pre_check(srv, base, notes):
    """rows that already miss BEFORE the operation (the shape's own build luck): the operation is judged by what it adds to this set"""
    notes["_pre"] = set(srv.own_misses(dict(base))[0])


# ---- the operations: each returns (model of the rows that must exist, the server to check, notes) ------------------------------------
def run_op(op, srv, vs, N, rng, replica_pair):
    base = [(i + 1, vs[i]) for i in range(N)]
    model = dict(base)
    notes = {}
    if op == "bulk_insert":
        srv.create()
        srv.load(base)
    elif op == "bulk_shuffled":
        srv.create()
        items = list(base)
        rng.shuffle(items)
        srv.load(items)
    elif op == "concurrent_insert":
        srv.create()
        k = N // 5
        srv.load(base[:k])
        rest = base[k:]
        T = 4
        errs = []

        def work(j):
            try:
                c = srv.conn()
                for pk, v in rest[j::T]:
                    for attempt in range(6):
                        try:
                            srv.q(
                                "INSERT INTO t (id, v) VALUES (%d,%s)" % (pk, lit(v)), c
                            )
                            break
                        except pymysql.MySQLError as ex:
                            if ex.args[0] in (1213, 1205) and attempt < 5:
                                time.sleep(0.05)
                                continue
                            raise
                c.close()
            except Exception as ex:
                errs.append(repr(ex)[:120])

        th = [threading.Thread(target=work, args=(j,)) for j in range(T)]
        [t.start() for t in th]
        [t.join() for t in th]
        if errs:
            notes["errors"] = errs[:2]
    elif op in ("update_same", "update_far"):
        srv.create()
        srv.load(base)
        pre_check(srv, base, notes)
        if op == "update_same":
            ids = rng.sample(range(1, N + 1), N // 5)
            fresh = vs[N : N + len(ids)]
        else:
            ids = rng.sample(range(1, N + 1), max(10, N // 20))
            fresh = [far_vec(vs[:N], rng) for _ in ids]
        for pk, v in zip(ids, fresh):
            srv.q("UPDATE t SET v = %s WHERE id = %d" % (lit(v), pk))
            model[pk] = v
        notes["updated"] = len(ids)
    elif op == "delete_reinsert":
        srv.create()
        srv.load(base)
        pre_check(srv, base, notes)
        ids = rng.sample(range(1, N + 1), N // 5)
        for pk in ids:
            srv.q("DELETE FROM t WHERE id = %d" % pk)
        srv.load([(pk, vs[pk - 1]) for pk in ids])
    elif op == "optimize":
        srv.create()
        srv.load(base)
        pre_check(srv, base, notes)
        notes["optimize"] = [str(r[-1]) for r in srv.q("OPTIMIZE TABLE t")][:1]
    elif op == "alter_add_key":
        srv.create(key=False)
        srv.load(base)
        srv.q("ALTER TABLE t ADD " + key_sql())
    elif op == "alter_drop_add":
        srv.create()
        srv.load(base)
        pre_check(srv, base, notes)
        srv.q("ALTER TABLE t DROP KEY vk, ADD " + key_sql())
    elif op in ("restart_clean", "restart_kill"):
        srv.create()
        srv.load(base)
        pre_check(srv, base, notes)
        srv.restart(op == "restart_kill")
    elif op == "replica":
        src, rep = replica_pair()
        src.create()
        src.load(base)
        gtid = src.q("SELECT @@gtid_executed")[0][0].replace("\n", "")
        r = rep.q("SELECT WAIT_FOR_EXECUTED_GTID_SET('%s', 300)" % gtid)[0][0]
        if r != 0:
            raise RuntimeError("replica did not catch up (%s)" % r)
        miss_src, _n_src = src.own_misses(model)
        notes["source"] = "%d/%d" % (len(miss_src), len(model))
        return model, rep, notes
    else:
        sys.exit("unknown op " + op)
    return model, srv, notes


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--shapes", default=",".join(SHAPES))
    ap.add_argument("--ops", default=",".join(OPS))
    ap.add_argument("--rows", type=int, default=2000)
    ap.add_argument("--trials", type=int, default=1)
    ap.add_argument("--out", default=os.path.join(HERE, "results"))
    ap.add_argument("--m", type=int, default=16)
    ap.add_argument(
        "--ef",
        type=int,
        default=0,
        help="innodb_hnsw_ef_search of the checking connection (0 = server default)",
    )
    ap.add_argument("--metric", default="euclidean", choices=["euclidean", "cosine"])
    ap.add_argument(
        "--replica-workers",
        type=int,
        default=-1,
        help="replica_parallel_workers of the replica (default: the server's own default)",
    )
    a = ap.parse_args()
    global M, EF, METRIC
    M, EF, METRIC = a.m, a.ef, a.metric
    os.makedirs(a.out, exist_ok=True)
    for shape in a.shapes.split(","):
        N = a.rows
        extra = max(N // 4, 100)
        dims, vs = gen(shape, N + extra)
        dist = len({tuple(v) for v in vs[:N]})
        print(
            "== %s: %d dims, %d rows, %d distinct" % (shape, dims, N, dist), flush=True
        )
        srv = Srv(dims, "_" + shape)
        pair = {}

        def replica_pair(pair=pair, dims=dims, shape=shape):
            if not pair:
                s = Srv(
                    dims,
                    "_" + shape + "_src",
                    extra=[
                        "--server-id=1",
                        "--log-bin=binlog",
                        "--gtid-mode=ON",
                        "--enforce-gtid-consistency=ON",
                    ],
                )
                r = Srv(
                    dims,
                    "_" + shape + "_rep",
                    extra=[
                        "--server-id=2",
                        "--log-bin=binlog",
                        "--gtid-mode=ON",
                        "--enforce-gtid-consistency=ON",
                        "--skip-replica-start",
                    ]
                    + (
                        ["--replica-parallel-workers=%d" % a.replica_workers]
                        if a.replica_workers >= 0
                        else []
                    ),
                )
                s.q("CREATE USER IF NOT EXISTS 'rpl'@'%' IDENTIFIED BY 'rpl'")
                s.q("GRANT REPLICATION SLAVE ON *.* TO 'rpl'@'%'")
                r.q(
                    "CHANGE REPLICATION SOURCE TO SOURCE_HOST='127.0.0.1', SOURCE_PORT=%d, SOURCE_USER='rpl', SOURCE_PASSWORD='rpl', SOURCE_AUTO_POSITION=1, GET_SOURCE_PUBLIC_KEY=1"
                    % s.port
                )
                r.q("START REPLICA")
                pair["s"], pair["r"] = s, r
            return pair["s"], pair["r"]

        out = open(os.path.join(a.out, shape + ".jsonl"), "a")
        try:
            for op in a.ops.split(","):
                for trial in range(a.trials):
                    t0 = time.time()
                    rec = {
                        "shape": shape,
                        "op": op,
                        "trial": trial,
                        "rows": N,
                        "distinct": dist,
                        "dims": dims,
                        "m": M,
                        "ef": EF,
                        "metric": METRIC,
                    }
                    try:
                        model, target, notes = run_op(
                            op, srv, vs, N, random.Random(1000 + trial), replica_pair
                        )
                        miss, n = target.own_misses(model)
                        pre = notes.pop("_pre", None)
                        if pre is not None:
                            rec.update(
                                pre_misses=len(pre),
                                new_misses=len(set(miss) - pre),
                                healed=len(pre - set(miss)),
                            )
                        rec.update(
                            misses=len(miss),
                            checked=len(model),
                            count_ok=(n == len(model)),
                            table_rows=n,
                            miss_sample=miss[:5],
                            notes=notes,
                        )
                    except Exception as ex:
                        rec.update(error=repr(ex)[:300])
                    rec["seconds"] = round(time.time() - t0, 1)
                    out.write(json.dumps(rec) + "\n")
                    out.flush()
                    print(
                        "  %-18s trial %d: %s  (%.0fs)"
                        % (
                            op,
                            trial,
                            ("ERROR " + rec["error"])
                            if "error" in rec
                            else "%d/%d%s"
                            % (
                                rec["misses"],
                                rec["checked"],
                                ""
                                if rec["count_ok"]
                                else "  COUNT MISMATCH %d" % rec["table_rows"],
                            ),
                            rec["seconds"],
                        ),
                        flush=True,
                    )
        finally:
            srv.stop()
            for k in ("s", "r"):
                if k in pair:
                    pair[k].stop()


if __name__ == "__main__":
    main()
