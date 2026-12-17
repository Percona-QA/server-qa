#!/usr/bin/env python3
# Copyright (c) 2026 Percona LLC
"""Coverage-guided fuzzing of the SERVER's SQL layer around VECTOR columns / the HNSW index.

  server_fuzz.py --out DIR [--worker N] [--seconds S] [--build BLD]      one worker = one private server + one fuzz loop
  run_workers.sh DIR N S                                                  N workers that import each other's queues

Loop (AFL-style, SQL programs instead of byte strings):
  1. take a program from the queue (or generate a new one), apply 1-3 structural mutations (sqlgen.mutate)
  2. fresh database fz + the fixed SETUP schema, then run the program's statements one by one
  3. read the edge bitmap the instrumented server wrote (covrt.c); an input that reached an edge/bucket nobody reached before joins the queue
  4. oracles over what the program left behind (audit()): crashes and sanitizer reports, SHOW CREATE TABLE must re-run, every VECTOR value must be valid,
     CHECK TABLE, information_schema agrees with SHOW CREATE, an indexed vector must be its own nearest neighbour, dump -> restore works
Findings are written to DIR/findings/<signature>/ with the program that triggered them.

The server must be built by build_fuzz_server.sh (debug + ASan + trace-pc).  With a non-instrumented build the loop still runs, with no feedback (blind mode)."""

import argparse
import hashlib
import json
import mmap
import os
import random
import re
import shutil
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
ap = argparse.ArgumentParser()
ap.add_argument("--out", required=True)
ap.add_argument("--worker", type=int, default=0)
ap.add_argument("--seconds", type=int, default=600)
ap.add_argument(
    "--build",
    default=os.environ.get("PS_FUZZ_BUILD"),
    required="PS_FUZZ_BUILD" not in os.environ,
    help="instrumented server build dir made by build_fuzz_server.sh (or env PS_FUZZ_BUILD)",
)
ap.add_argument(
    "--client-build",
    default=os.environ.get("PS_CLIENT_BUILD"),
    required="PS_CLIENT_BUILD" not in os.environ,
    help="release build whose mysql/mysqldump run the dump -> restore oracle (or env PS_CLIENT_BUILD)",
)
ap.add_argument("--seed", type=int, default=None)
ap.add_argument("--dump-every", type=int, default=8)
ap.add_argument("--sync-every", type=int, default=90)
ap.add_argument(
    "--seed-dir",
    action="append",
    default=[],
    help="directory of an earlier run: every wN/queue/*.prog becomes a mutation seed (not executed)",
)
ap.add_argument(
    "--replay",
    help="run this program file (marked or ';;'-separated SQL) once and print what happens",
)
ap.add_argument(
    "--mc-rate",
    type=float,
    default=0.6,
    help="share of programs that use 2-3 connections and restart/kill the server",
)
ap.add_argument(
    "--known-file",
    default=os.environ.get("FUZZ_KNOWN_FILE"),
    help="suppression list of already reported findings: lines of <regex><TAB><tag> (or env FUZZ_KNOWN_FILE)",
)
ap.add_argument("--quiet", action="store_true")
ap.add_argument("--trace", action="store_true")
a = ap.parse_args()
TRACE = a.trace
os.environ["PS_BUILD"] = a.build
os.environ["ENG_INIT_EXTRA"] = "--innodb-use-native-aio=0"
OUT = os.path.abspath(a.out)
WD = "%s/w%d" % (OUT, a.worker)
os.makedirs(WD + "/queue", exist_ok=True)
os.makedirs(OUT + "/findings", exist_ok=True)
FILES = WD + "/files"
os.makedirs(FILES, exist_ok=True)


def write_load_files():
    def row(i, d, off=0.0):
        return "%d;[%s]\n" % (
            i,
            ",".join(
                "%.3f" % (((i * 7 + k * 3) % 11) / 10.0 - 0.5 + off) for k in range(d)
            ),
        )

    open(FILES + "/load0.csv", "w").write("".join(row(i, 4) for i in range(40, 52)))
    open(FILES + "/load1.csv", "w").write(
        "".join(row(i, 4) for i in range(60, 64))
        + "64;[1,2,3]\n65;[]\n66;abc\n67;[NaN,1,2,3]\n68;\n69;[1e39,0,0,0]\n"
        + "".join(row(i, 4) for i in range(70, 74))
    )
    open(FILES + "/load2.csv", "w").write(
        "".join(row(i, 8) for i in range(80, 86))
        + "".join(row(i, 4) for i in range(86, 90))
    )
    open(FILES + "/load3.csv", "w").write(
        "".join(row(i % 5 + 1, 4, 0.01 * i) for i in range(20))
        + "18446744073709551615;[1,2,3,4]\n0;[0,0,0,0]\n\n;[1,1,1,1]\n"
    )


write_load_files()
COV = WD + "/cov.map"
MAPSZ = 1 << 20
open(COV, "wb").write(bytes(MAPSZ))
os.environ["FUZZ_COV_FILE"] = COV
os.environ["ASAN_OPTIONS"] = (
    "detect_leaks=0:abort_on_error=0:halt_on_error=1:allocator_may_return_null=1:detect_stack_use_after_return=0:log_path=%s/asan:symbolize=1:handle_abort=1"
    % WD
)
import numpy as np
import pymysql
import pymysql.connections
from pymysql.converters import conversions

pymysql.connections.TEXT_TYPES.add(
    242
)  # FIELD_TYPE.VECTOR: hand the (binary) value back as bytes instead of decoding it as ascii
import shape_op_grid as G
import sqlgen

sqlgen.MC_RATE = a.mc_rate
import threading

rng = random.Random(
    a.seed if a.seed is not None else (os.getpid() * 7919 + int(time.time()))
)
LUT = np.zeros(256, dtype=np.uint8)
LUT[1:] = (
    1  # an edge is hit or not; AFL's hit-count buckets made every input look new on a server this size
)
cov_fd = os.open(COV, os.O_RDWR)
cov_mm = mmap.mmap(cov_fd, MAPSZ)
ZERO = bytes(MAPSZ)


def cov_zero():
    cov_mm[:] = ZERO


def cov_read():
    return LUT[np.frombuffer(cov_mm, dtype=np.uint8)]


SETUP = [
    "DROP DATABASE IF EXISTS fz",
    "CREATE DATABASE fz",
    "USE fz",
    "CREATE TABLE t1 (id BIGINT UNSIGNED PRIMARY KEY, v VECTOR(4) NOT NULL, w VECTOR(8) NULL, b VARBINARY(32), s VARCHAR(40), n INT, j JSON, d DOUBLE)",
    "CREATE TABLE t2 (id BIGINT UNSIGNED PRIMARY KEY, v VECTOR(4) NOT NULL, w VECTOR(8) NULL, b VARBINARY(32), s VARCHAR(40), n INT, j JSON, d DOUBLE, VECTOR KEY vk (v) TYPE hnsw (M = 8))",
    "CREATE TABLE t3 (id BIGINT UNSIGNED PRIMARY KEY, v VECTOR(4) NOT NULL, w VECTOR(8) NOT NULL, b VARBINARY(32), s VARCHAR(40), n INT, j JSON, d DOUBLE, VECTOR KEY vk (w) TYPE hnsw (M = 8, metric = cosine))",
] + [
    "INSERT INTO %s VALUES %s"
    % (
        t,
        ",".join(
            "(%d, STRING_TO_VECTOR('[%s]'), %s, %s, 'row%d', %d, '[%d]', %d.5)"
            % (
                i,
                ",".join(
                    "%.2f" % (((i * 7 + k * 3) % 11) / 10.0 - 0.5) for k in range(4)
                ),
                "STRING_TO_VECTOR('[%s]')"
                % ",".join("%.2f" % (((i * 5 + k) % 9) / 9.0) for k in range(8))
                if (i % 3 or t == "t3")
                else "NULL",
                "UNHEX('%s')" % ("00" * (i % 5 + 1)),
                i,
                i % 4,
                i,
                i,
            )
            for i in range(1, 7)
        ),
    )
    for t in ("t1", "t2", "t3")
]
SETUP += [
    "CREATE TABLE c1 LIKE t1",
    "CREATE TABLE c2 LIKE t2",
    "CREATE TABLE c3 LIKE t3",
    "CREATE TABLE c4 (id BIGINT UNSIGNED PRIMARY KEY, v VECTOR(4), w VECTOR(8), n INT)",
    "INSERT INTO c1 SELECT * FROM t1 WHERE id < 4",
    "INSERT INTO c2 SELECT * FROM t2 WHERE id < 4",
    "INSERT INTO c3 SELECT * FROM t3 WHERE id < 4",
    "INSERT INTO c4 SELECT id, v, w, n FROM t1",
    "CREATE VIEW w1 AS SELECT id, v, w, n FROM t1",
    "CREATE VIEW w2 AS SELECT id, v, n FROM t2 WHERE n > 0",
    "CREATE FUNCTION f1(a VECTOR(4)) RETURNS VECTOR(4) DETERMINISTIC RETURN a",
    "CREATE PROCEDURE p1(IN a VECTOR(4)) SELECT id FROM t1 LIMIT 1",
    "PREPARE p1 FROM 'SELECT id FROM t1 LIMIT 2'",
]
SESSION_INIT = [
    "SET SESSION lock_wait_timeout = 3",
    "SET SESSION innodb_lock_wait_timeout = 2",
    "SET SESSION cte_max_recursion_depth = 100",
    "SET SESSION max_execution_time = 15000",
]
RESET = [
    "XA END 'x1'",
    "XA ROLLBACK 'x1'",
    "ROLLBACK",
    "UNLOCK TABLES",
    "SET SESSION autocommit = 1",
    "SET SESSION sql_select_limit = DEFAULT",
    "SET SESSION sql_mode = DEFAULT",
    "SET SESSION transaction_isolation = DEFAULT",
    "SET SESSION optimizer_switch = 'default'",
    "SET SESSION innodb_hnsw_ef_search = DEFAULT",
    "SET SESSION big_tables = 0",
    "SET SESSION default_tmp_storage_engine = DEFAULT",
]


PRE_DROP = [
    (
        re.compile(
            r"^CREATE\s+(TEMPORARY\s+)?TABLE\s+(?!IF NOT EXISTS)(\w+)", re.IGNORECASE
        ),
        lambda m: "DROP %sTABLE IF EXISTS %s" % (m.group(1) or "", m.group(2)),
    ),
    (
        re.compile(r"^CREATE\s+FUNCTION\s+(\w+)", re.IGNORECASE),
        lambda m: "DROP FUNCTION IF EXISTS " + m.group(1),
    ),
    (
        re.compile(r"^CREATE\s+PROCEDURE\s+(\w+)", re.IGNORECASE),
        lambda m: "DROP PROCEDURE IF EXISTS " + m.group(1),
    ),
    (
        re.compile(r"^CREATE\s+TRIGGER\s+(\w+)", re.IGNORECASE),
        lambda m: "DROP TRIGGER IF EXISTS " + m.group(1),
    ),
    (
        re.compile(r"^CREATE\s+VIEW\s+(\w+)", re.IGNORECASE),
        lambda m: "DROP VIEW IF EXISTS " + m.group(1),
    ),
]


def pre_drop(stmt):
    for rx, mk in PRE_DROP:
        m = rx.match(stmt)
        if m:
            name = m.group(m.lastindex)
            if re.search(r"\b%s\b" % re.escape(name), stmt[m.end() :]):
                return None  # the statement reads the object it is about to replace
            return mk(m)
    return None


def load_known(path):
    """Suppression list: one entry per line, `<regular expression><TAB><tag>`; `#` starts a comment.
    A finding whose signature or detail matches an entry is filed under OUT/known/ instead of OUT/findings/."""
    known = []
    if path:
        with open(path) as fh:
            for no, line in enumerate(fh, 1):
                line = line.rstrip("\n")
                if not line.strip() or line.lstrip().startswith("#"):
                    continue
                rx, _, tag = line.partition("\t")
                if not tag:
                    sys.exit("%s:%d: expected '<regex><TAB><tag>'" % (path, no))
                known.append((re.compile(rx), tag))
    return known


KNOWN = load_known(a.known_file)
IGNORE_VIEW = (
    1317,
    1205,
    3141,
    1055,
    1210,
    3065,
    1406,
    6138,
    6137,
    6135,
    6136,
    -1,
    0,
    1356,
    1146,
    1054,
    1105,
    3,
    1064,
    3027,
    1248,
    1250,
    1349,
    1052,
    1235,
    1292,
    1690,
    1365,
    1366,
    1367,
    3003,
    3020,
    3021,
)


def known_issue(sig, detail):
    for rx, tag in KNOWN:
        if rx.search(sig) or rx.search(detail):
            return tag
    return None


def norm(m):
    m = re.sub(r"`[^`]*`", "`#`", str(m))
    m = re.sub(r"'[^']*'", "'#'", m)
    m = re.sub(r"\d+", "#", m)
    return m[:140]


def classify_error(code, msg):
    """Is an error returned by a statement itself a finding?  (Not the crash / round-trip oracles: those have their own checks.)
    Returns a short tag for a finding, or None for an ordinary user-level error.
    Internal-error codes and messages that say the SERVER, not the SQL, went wrong are the ones worth a look.
    Reviewed against 88,090 statement errors from three campaigns: it has never flagged a real server problem (the real findings came from the crash, round-trip, validity and own-vector checks);
    1286 "Unknown storage engine" was removed as a false positive, and ENGINE=ARCHIVE + PRIMARY KEY (error 1030) is excluded by the caller. Keep it narrow: a wider list only adds noise."""
    if code in (
        1030,
        1105,
        1815,
        3,
        1296,
        1297,
        5000,
    ):  # got error N from storage engine / unknown error / internal error / OS error
        return "internal_error_%d" % code
    low = str(msg).lower()
    if any(
        w in low
        for w in (
            "assert",
            "should not happen",
            "unexpected",
            "internal error",
            "corrupt",
            "not implemented",
        )
    ):
        return "suspicious_message"
    return None


class Runner:
    def __init__(self):
        self.srv = G.Srv(
            4,
            "_fz%d" % a.worker,
            extra=[
                "--innodb-buffer-pool-size=128M",
                "--innodb-redo-log-capacity=32M",
                "--performance-schema=OFF",
                "--innodb-flush-log-at-trx-commit=0",
                "--max-connections=50",
                "--innodb-use-native-aio=0",
                "--skip-networking",
                "--secure-file-priv=",
                "--innodb-hnsw-max-memory=268435456",
                "--log-error-verbosity=3",
                "--sync-binlog=0",
            ],
        )
        global RUNNER
        RUNNER = self
        self.root = self.srv.e.root
        self.sock = self.srv.e.sock
        self.seen = np.zeros(MAPSZ, dtype=np.uint8)
        self.noise = np.zeros(MAPSZ, dtype=bool)
        self.in_audit = False
        self.setup_checked = False
        self.tm = [0.0, 0.0, 0.0, 0]
        self.restarts = 0
        self.broken = 0
        self.errs = {}
        self.err_ex = {}
        self.stmts_ok = 0
        self.stmts_err = 0
        self.err_log_off = 0
        self.warm()

    # ---- connection
    def connect(self):
        conv = conversions.copy()
        conv[242] = lambda x: x  # VECTOR result columns come back as raw bytes
        c = pymysql.connect(
            unix_socket=self.sock,
            user="root",
            autocommit=True,
            connect_timeout=30,
            read_timeout=60,
            conv=conv,
        )
        return c

    def alive(self):
        return self.srv.e.p.poll() is None

    def run(self, c, sql):
        """-> ('ok', rows) | ('err', (code, msg)) | ('lost', msg)"""
        cur = c.cursor()
        if TRACE and self.in_audit:
            print("      audit> %s" % sql[:200].replace("\n", " "), flush=True)
        try:
            cur.execute(sql)
            rows = list(cur.fetchall())
            while cur.nextset():
                pass
            return ("ok", rows)
        except pymysql.err.OperationalError as ex:
            if ex.args and ex.args[0] in (2013, 2006, 2003, 2055):
                return ("lost", str(ex)[:200])
            return (
                "err",
                (ex.args[0], str(ex.args[1])[:200] if len(ex.args) > 1 else ""),
            )
        except (
            pymysql.err.InterfaceError,
            pymysql.err.InternalError,
            pymysql.err.ProgrammingError,
        ) as ex:
            if isinstance(ex, pymysql.err.InterfaceError) or "Packet sequence" in str(
                ex
            ):
                return ("broken", str(ex)[:150])
            return (
                "err",
                (
                    ex.args[0] if ex.args else 0,
                    str(ex.args[1])[:200] if len(ex.args) > 1 else str(ex)[:200],
                ),
            )
        except pymysql.err.Error as ex:
            return (
                "err",
                (
                    ex.args[0] if ex.args else 0,
                    str(ex.args[1])[:200] if len(ex.args) > 1 else str(ex)[:200],
                ),
            )
        except (ConnectionError, TimeoutError, OSError) as ex:
            return ("lost", repr(ex)[:200])
        except Exception as ex:  # client-side decode problems and the like
            return ("broken", "client: " + repr(ex)[:150])
        finally:
            try:
                cur.close()
            except Exception:
                pass

    def warm(self):
        """run a few programs so first-time initialisation edges do not look like discoveries, and learn the idle-noise edges"""
        for i in range(4):
            self.execute(
                sqlgen.new_program(random.Random(1000 + i)),
                oracles=False,
                measure=False,
            )
        union = np.zeros(MAPSZ, dtype=bool)
        for _ in range(6):
            cov_zero()
            time.sleep(0.4)
            union |= cov_read() > 0
        self.noise = union
        if not a.quiet:
            print(
                "[w%d] server up (pid %d); %d idle-noise edges ignored"
                % (a.worker, self.srv.e.p.pid, int(union.sum())),
                flush=True,
            )

    def restart(self):
        self.restarts += 1
        try:
            self.srv.e.p.kill()
            self.srv.e.p.wait()
        except Exception:
            pass
        for _ in range(3):
            try:
                self.srv.e.start()
                return
            except SystemExit:
                time.sleep(2)
        sys.exit("server will not restart")

    # ---- one program
    def execute(self, prog, oracles=True, measure=True, dump=False):
        """-> dict(cov=ndarray|None, finds=[(sig, detail)], nstmt, t)"""
        if re.search(
            r"/\*c\d\*/|^-- (BARRIER|RESTART|KILL9)", sqlgen.strip(prog), re.MULTILINE
        ):
            return self.execute_mc(prog, oracles, measure, dump)
        t0 = time.time()
        finds = []
        stmts = [s.strip() for s in sqlgen.strip(prog).split("\n;;\n") if s.strip()]
        res = {"cov": None, "finds": finds, "nstmt": len(stmts), "t": 0.0}
        T0 = time.time()
        try:
            c = self.connect()
        except Exception as ex:
            self.restart()
            res["finds"].append(("CONNECT_FAILED", repr(ex)[:200]))
            return res
        for s in SETUP + SESSION_INIT:
            r = self.run(c, s)
            if r[0] == "lost":
                self.crashed(finds, "setup: " + s[:80], prog)
                c.close()
                return res
            if r[0] == "err" and not self.setup_checked:
                sys.exit("SETUP statement failed (%s): %s" % (r[1], s[:140]))
        self.setup_checked = True
        T_setup = time.time() - T0
        for f in os.listdir(FILES):  # outfiles / dumpfiles of the previous program
            if f.startswith(("out", "dump")):
                os.unlink(FILES + "/" + f)
        cov_zero() if measure else None
        T1 = time.time()
        for s in stmts:
            if len(s) > 30000:
                continue
            s = s.replace("{FZ}", FILES)
            pd = pre_drop(s)
            if pd:
                self.run(c, pd)
            if TRACE:
                print("   >> %s" % s[:300].replace("\n", " "), flush=True)
            t1 = time.time()
            r = self.run(c, s)
            dt = time.time() - t1
            if TRACE:
                print(
                    "     -> %s (%.1fs)" % (r[0] if r[0] == "ok" else r, dt), flush=True
                )
            if r[0] == "lost":
                if dt > 40 and self.alive():
                    finds.append(("HANG", "statement ran %ds: %s" % (dt, s[:300])))
                    self.restart()
                else:
                    self.crashed(finds, s, prog)
                c.close()
                res["t"] = time.time() - t0
                return res
            if r[0] == "broken":
                self.broken += 1
                res["t"] = time.time() - t0
                try:
                    c.close()
                except Exception:
                    pass
                return res
            if r[0] == "err":
                self.stmts_err += 1
                key = (r[1][0], norm(r[1][1]))
                self.errs[key] = self.errs.get(key, 0) + 1
                self.err_ex.setdefault(key, s[:260])
                tag = (
                    None if "ARCHIVE" in s.upper() else classify_error(*r[1])
                )  # ARCHIVE + PRIMARY KEY gives 1030 on a plain INT table too (upstream quirk)
                if tag:
                    finds.append(
                        (tag + ":" + norm(r[1][1]), "%s\n-> %s" % (s[:600], r[1]))
                    )
            else:
                self.stmts_ok += 1
            if dt > 20:
                finds.append(("SLOW_STATEMENT", "%.0fs: %s" % (dt, s[:300])))
        T_prog = time.time() - T1
        T2 = time.time()
        if oracles:
            try:
                self.audit(c, finds, False)
            except Exception as ex:
                finds.append(("AUDIT_EXCEPTION", repr(ex)[:300]))
            if (
                dump and self.alive()
            ):  # the program's own session may still hold locks (XA, LOCK TABLES): dump from a fresh one
                try:
                    c.close()
                    c2 = self.connect()
                    self.dump_roundtrip(c2, finds)
                    c2.close()
                except Exception as ex:
                    finds.append(("DUMP_EXCEPTION", repr(ex)[:300]))
        self.tm[0] += T_setup
        self.tm[1] += T_prog
        self.tm[2] += time.time() - T2
        self.tm[3] += 1
        if measure:
            res["cov"] = cov_read()
        if not self.alive():
            self.crashed(finds, "(during audit)", prog)
        try:
            c.close()
        except Exception:
            pass
        res["t"] = time.time() - t0
        return res

    # ---- programs on several connections, with restart / kill steps
    def new_conn(self):
        c = self.connect()
        for q in SESSION_INIT + ["USE fz"]:
            self.run(c, q)
        return c

    def run_list(self, c, stmts, finds, st):
        """one connection's statements, run in order inside a thread. st['status'] ends as None | 'lost' | 'broken' | 'slow'"""
        for s in stmts:
            if len(s) > 30000:
                continue
            s = s.replace("{FZ}", FILES)
            pd = pre_drop(s)
            if pd:
                self.run(c, pd)
            if TRACE:
                print("   >> %s" % s[:300].replace("\n", " "), flush=True)
            t1 = time.time()
            r = self.run(c, s)
            dt = time.time() - t1
            if TRACE:
                print(
                    "     -> %s (%.1fs)" % (r[0] if r[0] == "ok" else r, dt), flush=True
                )
            if r[0] in ("lost", "broken"):
                st["status"] = r[0]
                st["stmt"] = s
                return
            if r[0] == "err":
                self.stmts_err += 1
                key = (r[1][0], norm(r[1][1]))
                self.errs[key] = self.errs.get(key, 0) + 1
                self.err_ex.setdefault(key, s[:260])
                tag = None if "ARCHIVE" in s.upper() else classify_error(*r[1])
                if tag:
                    finds.append(
                        (tag + ":" + norm(r[1][1]), "%s\n-> %s" % (s[:600], r[1]))
                    )
            else:
                self.stmts_ok += 1
            if dt > 20:
                finds.append(("SLOW_STATEMENT", "%.0fs: %s" % (dt, s[:300])))

    def restart_step(self, kill, finds, prog):
        """clean restart or kill -9 + crash recovery; a server that will not come back is itself a finding and its datadir is kept"""
        try:
            if kill:
                self.srv.e.p.kill()
                self.srv.e.p.wait()
            else:
                self.srv.e.stop()
            self.srv.e.start()
            return True
        except SystemExit:
            sig, txt = self.crash_signature()
            finds.append(
                (
                    "RESTART_FAILED:" + sig,
                    ("kill -9" if kill else "clean restart")
                    + " then the server did not start\n"
                    + txt,
                )
            )
            keep = "%s/findings/datadir_%s" % (
                OUT,
                hashlib.sha1(sig.encode()).hexdigest()[:10],
            )
            try:
                if not os.path.isdir(keep):
                    shutil.copytree(self.srv.e.data, keep)
                shutil.rmtree(self.srv.e.data)
                self.srv.e.init_start()
            except Exception as ex:
                sys.exit("cannot re-initialise after a failed restart: %r" % ex)
            return False

    def execute_mc(self, prog, oracles=True, measure=True, dump=False):
        t0 = time.time()
        finds = []
        plan = []
        for s in [x.strip() for x in sqlgen.strip(prog).split("\n;;\n") if x.strip()]:
            m = re.match(r"/\*c(\d)\*/\s*(.*)\Z", s, re.DOTALL)
            cid, body = (int(m.group(1)), m.group(2).strip()) if m else (1, s)
            if not body:
                continue
            plan.append(
                ("ctl", body[3:].strip().upper())
                if body.startswith("-- ")
                else ("sql", min(max(cid, 1), 3), body)
            )
        res = {"cov": None, "finds": finds, "nstmt": len(plan), "t": 0.0}
        T0 = time.time()
        try:
            c1 = self.connect()
        except Exception as ex:
            self.restart()
            finds.append(("CONNECT_FAILED", repr(ex)[:200]))
            return res
        for s in SETUP + SESSION_INIT:
            r = self.run(c1, s)
            if r[0] == "lost":
                self.crashed(finds, "setup: " + s[:80], prog)
                c1.close()
                return res
            if r[0] == "err" and not self.setup_checked:
                sys.exit("SETUP statement failed (%s): %s" % (r[1], s[:140]))
        self.setup_checked = True
        T_setup = time.time() - T0
        for f in os.listdir(FILES):
            if f.startswith(("out", "dump")):
                os.unlink(FILES + "/" + f)
        cov_zero() if measure else None
        T1 = time.time()
        conns = {1: c1}
        pending = {}
        state = {"abort": False}

        def flush(kill_mid=False):
            """run every connection's pending statements in parallel threads and wait for them"""
            if not pending:
                return
            ths = []
            sts = {}
            for cid, stmts in pending.items():
                if cid not in conns:
                    conns[cid] = self.new_conn()
                sts[cid] = {"status": None}
                ths.append(
                    threading.Thread(
                        target=self.run_list,
                        args=(conns[cid], stmts, finds, sts[cid]),
                        daemon=True,
                    )
                )
            pending.clear()
            for t in ths:
                t.start()
            if kill_mid:
                time.sleep(rng.uniform(0.05, 0.8))
                try:
                    self.srv.e.p.kill()
                    self.srv.e.p.wait()
                except Exception:
                    pass
            deadline = time.time() + 150
            for t in ths:
                t.join(max(0.1, deadline - time.time()))
            if any(t.is_alive() for t in ths):
                finds.append(
                    (
                        "HANG",
                        "connections still running 150 s into a phase; statements: ",
                    )
                )
                self.restart()
                conns.clear()
                state["abort"] = True
                return
            lost = [v for v in sts.values() if v["status"] == "lost"]
            broken = [v for v in sts.values() if v["status"] == "broken"]
            if lost and not kill_mid:
                if not self.alive():
                    self.crashed(finds, lost[0].get("stmt", "?"), prog)
                    conns.clear()
                    state["abort"] = True
                else:
                    self.broken += 1
            if broken:
                self.broken += 1
                state["abort"] = True

        for step in plan:
            if state["abort"]:
                break
            if step[0] == "sql":
                pending.setdefault(step[1], []).append(step[2])
                continue
            name = step[1]
            if name.startswith("KILL9 MID"):
                flush(kill_mid=True)
                for c in conns.values():
                    try:
                        c.close()
                    except Exception:
                        pass
                conns.clear()
                if not self.restart_step(True, finds, prog):
                    state["abort"] = True
                continue
            flush()
            if state["abort"]:
                break
            if name in ("RESTART", "KILL9"):
                for c in conns.values():
                    try:
                        c.close()
                    except Exception:
                        pass
                conns.clear()
                if not self.restart_step(name == "KILL9", finds, prog):
                    state["abort"] = True
        if not state["abort"]:
            flush()
        for c in list(
            conns.values()
        ):  # close every program connection first: one that still holds an open transaction, XA or LOCK TABLES would block the audit and the dump
            try:
                c.close()
            except Exception:
                pass
        conns.clear()
        T_prog = time.time() - T1
        T2 = time.time()
        if not state["abort"] and oracles and self.alive():
            try:
                ca = self.new_conn()
                self.audit(ca, finds, False)
                if dump:
                    ca.close()
                    c2 = self.connect()
                    self.dump_roundtrip(c2, finds)
                    c2.close()
                else:
                    ca.close()
            except Exception as ex:
                finds.append(("AUDIT_EXCEPTION", repr(ex)[:300]))
        self.tm[0] += T_setup
        self.tm[1] += T_prog
        self.tm[2] += time.time() - T2
        self.tm[3] += 1
        if measure:
            res["cov"] = cov_read()
        if not self.alive():
            self.crashed(finds, "(during audit)", prog)
        for c in conns.values():
            try:
                c.close()
            except Exception:
                pass
        res["t"] = time.time() - t0
        return res

    # ---- crash signature
    def crashed(self, finds, stmt, prog):
        for _ in range(40):
            if not self.alive():
                break
            time.sleep(0.5)
        sig, txt = self.crash_signature()
        finds.append((sig, "statement: %s\n%s" % (stmt[:500], txt)))
        self.restart()

    def crash_signature(self):
        txt = ""
        for f in sorted(os.listdir(WD)):
            if f.startswith("asan."):
                p = WD + "/" + f
                txt += open(p, errors="replace").read()[:9000]
                os.rename(
                    p, p + ".seen"
                )  # the ERROR line and the failing stack are at the HEAD
        try:
            e = open(self.root + "/e.err", errors="replace")
            e.seek(self.err_log_off)
            tail = e.read()
            self.err_log_off = e.tell()
        except Exception:
            tail = ""
        txt += tail[-6000:]
        m = re.search(r"ERROR: AddressSanitizer: (\S+).*", txt)
        if m:
            fr = re.findall(r"#\d+ 0x[0-9a-f]+ in (\S+)", txt)[:3]
            return "ASAN_%s:%s" % (m.group(1), "/".join(fr)), txt
        m = re.search(r"Assertion `([^']{1,160})' failed", txt) or re.search(
            r"Assertion failure.*", txt
        )
        if m:
            return "ASSERT:" + norm(m.group(1) if m.groups() else m.group(0)), txt
        m = re.search(r"mysqld got signal (\d+)", txt)
        if m:
            fr = re.findall(r"\(([A-Za-z_][\w:~]*)", txt)[:3]
            return "SIGNAL_%s:%s" % (m.group(1), "/".join(fr)), txt
        return "SERVER_DIED_NO_REPORT", txt

    # ---- oracles over the state a program left behind
    def audit(self, c, finds, dump):
        self.in_audit = True
        try:
            self._audit(c, finds, dump)
        finally:
            self.in_audit = False

    def _audit(self, c, finds, dump):
        for s in RESET:
            self.run(c, s)
        self.run(c, "USE fz")
        self.run(c, "DROP DATABASE IF EXISTS fzr")
        self.run(c, "CREATE DATABASE fzr")
        tabs = []
        for name in sqlgen.BASE + sqlgen.NEWT + ["w1", "w2"]:
            r = self.run(c, "SHOW CREATE TABLE `%s`" % name)
            if r[0] == "lost":
                return
            if r[0] == "ok" and r[1]:
                tabs.append((name, r[1][0][1] if len(r[1][0]) == 2 else None, r[1][0]))
            elif r[0] == "err" and r[1][0] not in (1146, 1356, 1064, 1137, 1205, 1317):
                finds.append(
                    (
                        "SHOW_CREATE_FAILED:%d:%s" % (r[1][0], norm(r[1][1])),
                        "%s -> %s" % (name, r[1]),
                    )
                )
        for name, ddl, row in tabs:
            if ddl is None:  # a view: it must at least be readable
                r = self.run(c, "SELECT * FROM `%s` LIMIT 1" % name)
                if r[0] == "err" and r[1][0] not in IGNORE_VIEW:
                    finds.append(
                        (
                            "VIEW_UNREADABLE:%d:%s" % (r[1][0], norm(r[1][1])),
                            "%s: %s" % (name, r[1]),
                        )
                    )
                continue
            # 1. the definition SHOW CREATE TABLE prints must run again
            ddl2 = re.sub(
                r"^CREATE (TEMPORARY )?TABLE `(\w+)`", r"CREATE \1TABLE fzr.`\2`", ddl
            )
            self.run(c, "SET SESSION foreign_key_checks = 0")
            r = self.run(c, ddl2)
            self.run(
                c, "SET SESSION foreign_key_checks = 1"
            )  # a table with a foreign key may point at a table the scratch db lacks
            if r[0] == "err":
                finds.append(
                    (
                        "ROUNDTRIP_CREATE_FAILED:%d:%s" % (r[1][0], norm(r[1][1])),
                        "%s\n%s\n-> %s" % (name, ddl, r[1]),
                    )
                )
            # 2. column definitions and the values in them
            for col, dims, rest in re.findall(r"`(\w+)` vector\((\d+)\)([^,\n]*)", ddl):
                dims = int(dims)
                if dims < 1 or dims > 16383:
                    finds.append(
                        (
                            "VECTOR_DIMS_OUT_OF_RANGE",
                            "%s.%s is vector(%d)\n%s" % (name, col, dims, ddl),
                        )
                    )
                    continue
                r = self.run(
                    c,
                    "SELECT COUNT(*), MIN(LENGTH(`%s`)), MAX(LENGTH(`%s`)) FROM `%s` WHERE `%s` IS NOT NULL AND (LENGTH(`%s`) = 0 OR LENGTH(`%s`) MOD 4 <> 0 OR LENGTH(`%s`) > %d)"
                    % ((col,) * 2 + (name,) + (col,) * 4 + (dims * 4,)),
                )
                if r[0] == "ok" and r[1] and r[1][0][0]:
                    finds.append(
                        (
                            "INVALID_VECTOR_VALUE",
                            "%s.%s vector(%d): %s rows invalid (%s..%s bytes)\n%s"
                            % (
                                name,
                                col,
                                dims,
                                r[1][0][0],
                                r[1][0][1],
                                r[1][0][2],
                                ddl,
                            ),
                        )
                    )
                if "NOT NULL" in rest:
                    r = self.run(
                        c, "SELECT COUNT(*) FROM `%s` WHERE `%s` IS NULL" % (name, col)
                    )
                    if r[0] == "ok" and r[1] and r[1][0][0]:
                        finds.append(
                            (
                                "NOT_NULL_COLUMN_HOLDS_NULL",
                                "%s.%s\n%s" % (name, col, ddl),
                            )
                        )
            # 3. CHECK TABLE
            r = self.run(c, "CHECK TABLE `%s`" % name)
            if r[0] == "ok" and r[1]:
                last = r[1][-1]
                if str(last[2]).lower() in ("error", "corrupt") or (
                    str(last[2]).lower() == "status" and str(last[3]) != "OK"
                ):
                    finds.append(
                        (
                            "CHECK_TABLE_NOT_OK:%s" % norm(last[3]),
                            "%s\n%s" % (name, r[1]),
                        )
                    )
            # 4. information_schema vs SHOW CREATE
            r = (
                self.run(
                    c,
                    "SELECT column_name, column_type FROM information_schema.columns WHERE table_schema = 'fz' AND table_name = '%s'"
                    % name,
                )
                if not ddl.startswith("CREATE TEMPORARY")
                else ("skip", [])
            )
            if r[0] == "ok" and r[1]:
                isc = {str(x[0]): str(x[1]).lower() for x in r[1]}
                for col, dims in re.findall(r"`(\w+)` vector\((\d+)\)", ddl):
                    if isc.get(col) not in (None, "vector(%s)" % dims):
                        finds.append(
                            (
                                "INFORMATION_SCHEMA_DISAGREES",
                                "%s.%s: I_S says %s, SHOW CREATE says vector(%s)"
                                % (name, col, isc.get(col), dims),
                            )
                        )
            # 5. an indexed vector is its own nearest neighbour
            for idx, col, tail in re.findall(
                r"VECTOR KEY `(\w+)` \(`(\w+)`\)([^\n]*)", ddl
            ):
                metric = (
                    "cosine"
                    if "cosine" in tail
                    else "dot"
                    if "dot" in tail
                    else "euclidean"
                )
                if metric == "dot":
                    continue
                r = self.run(
                    c,
                    "SELECT VECTOR_TO_STRING(`%s`) FROM `%s` WHERE `%s` IS NOT NULL LIMIT 8"
                    % (col, name, col),
                )
                if r[0] != "ok":
                    continue
                for (txt,) in r[1]:
                    txt = txt.decode() if isinstance(txt, bytes) else txt
                    if not txt or all(
                        float(x or 0) == 0 for x in txt.strip("[]").split(",")
                    ):
                        continue
                    q = "STRING_TO_VECTOR('%s')" % txt
                    r2 = self.run(
                        c,
                        "SELECT DISTANCE(`%s`, %s, '%s') FROM `%s` FORCE INDEX (`%s`) ORDER BY DISTANCE(`%s`, %s, '%s') LIMIT 1"
                        % (col, q, metric, name, idx, col, q, metric),
                    )
                    if r2[0] == "lost":
                        return
                    if r2[0] == "err":
                        finds.append(
                            (
                                "ANN_OWN_VECTOR_ERROR:%d:%s"
                                % (r2[1][0], norm(r2[1][1])),
                                "%s.%s %s -> %s" % (name, idx, txt, r2[1]),
                            )
                        )
                        break
                    vals = [abs(float(x)) for x in txt.strip("[]").split(",") if x]
                    tol = (
                        1e-4 * max(1.0, max(vals)) if metric == "euclidean" else 1e-4
                    )  # VECTOR_TO_STRING prints ~6 digits: a huge component rounds by a relative 1e-6
                    if not r2[1] or r2[1][0][0] is None or float(r2[1][0][0]) > tol:
                        finds.append(
                            (
                                "ANN_MISSES_OWN_VECTOR",
                                "%s key %s on %s: own vector %s not found (%s)\n%s"
                                % (name, idx, col, txt, r2[1], ddl),
                            )
                        )
                        break

    def dump_roundtrip(self, c, finds):
        self.run(
            c, "USE fz"
        )  # a fresh connection has no default database: without this the views were never dropped
        for v in ("w1", "w2"):
            self.run(c, "DROP VIEW IF EXISTS %s" % v)
        self.run(c, "DROP DATABASE IF EXISTS fzd")
        self.run(c, "CREATE DATABASE fzd")
        bin_ = a.client_build + "/runtime_output_directory"
        try:
            d = subprocess.run(
                [
                    bin_ + "/mysqldump",
                    "-uroot",
                    "-S",
                    self.sock,
                    "--no-tablespaces",
                    "--set-gtid-purged=OFF",
                    "--routines",
                    "--triggers",
                    "fz",
                ],
                check=False,
                capture_output=True,
                timeout=90,
            )
        except subprocess.TimeoutExpired:
            finds.append(
                (
                    "MYSQLDUMP_TIMEOUT",
                    "mysqldump of database fz did not finish in 90 s with no other session holding locks",
                )
            )
            return
        if d.returncode != 0:
            err = d.stderr.decode(errors="replace").strip()[:1500]
            if "Unknown database" not in err:
                finds.append(("MYSQLDUMP_FAILED:" + norm(err), err))
            return
        try:
            r = subprocess.run(
                [bin_ + "/mysql", "-uroot", "-S", self.sock, "fzd"],
                input=d.stdout,
                check=False,
                capture_output=True,
                timeout=120,
            )
        except subprocess.TimeoutExpired:
            finds.append(
                ("RESTORE_TIMEOUT", "restoring the dump of fz did not finish in 120 s")
            )
            return
        if r.returncode != 0:
            err = r.stderr.decode(errors="replace").strip()[:400]
            open(WD + "/last_failed_dump.sql", "wb").write(d.stdout)
            m = re.search(r"at line (\d+)", err)
            ctx = ""
            if m:  # the dump lines around the one the restore choked on
                lines = d.stdout.decode(errors="replace").split("\n")
                ln = int(m.group(1))
                ctx = "\n".join(lines[max(ln - 6, 0) : ln + 1])
            finds.append(
                (
                    "DUMP_RESTORE_FAILED:" + norm(err),
                    err + "\n" + ctx + "\n" + d.stdout.decode(errors="replace")[:1500],
                )
            )


def save_finding(sig, detail, prog, worker, counts):
    kn = known_issue(sig, detail)
    h = hashlib.sha1(sig.encode()).hexdigest()[:10]
    d = "%s/%s/%s" % (OUT, "known" if kn else "findings", h)
    if kn:
        sig = "[known: %s] %s" % (kn, sig)
        os.makedirs(OUT + "/known", exist_ok=True)
    counts[sig] = counts.get(sig, 0) + 1
    if os.path.isdir(d):
        n = int(open(d + "/count").read() or 0) + 1
        open(d + "/count", "w").write(str(n))
        return False
    os.makedirs(d)
    open(d + "/count", "w").write("1")
    open(d + "/signature", "w").write(sig + "\n")
    open(d + "/detail.txt", "w").write(detail[:20000] + "\n")
    open(d + "/prog.marked", "w").write(prog)
    open(d + "/prog.sql", "w").write(
        "DELIMITER ;;\n"
        + "".join(s + ";;\n" for s in sqlgen.strip(prog).split("\n;;\n"))
        + "DELIMITER ;\n"
    )
    open(d + "/found_by", "w").write(
        "worker %d at %s\n" % (worker, time.strftime("%F %T"))
    )
    return True


def main():
    R = Runner()
    if a.replay:
        prog = open(a.replay).read()
        if "\n;;\n" not in prog and ";;" in prog:
            prog = (
                prog.replace("DELIMITER ;;\n", "")
                .replace("DELIMITER ;\n", "")
                .replace(";;\n", "\n;;\n")
            )
        r = R.execute(prog, dump=True)
        print("statements: %d  ok %d  err %d" % (r["nstmt"], R.stmts_ok, R.stmts_err))
        for sig, det in r["finds"]:
            print("FINDING", sig, "\n   ", det[:600].replace("\n", "\n    "))
        c = R.connect()
        R.run(c, "USE fz")
        for name in sqlgen.BASE + sqlgen.NEWT:
            r = R.run(c, "SHOW CREATE TABLE `%s`" % name)
            if r[0] == "ok" and r[1]:
                print("--- %s\n%s" % (name, r[1][0][1]))
        print(
            "coverage edges:",
            int((r["cov"] > 0).sum()) if r["cov"] is not None else "n/a",
        )
        R.srv.e.stop()
        return
    queue = []  # marked programs
    qfiles = set()
    counts = {}
    for sd in a.seed_dir:
        for w in sorted(os.listdir(sd)):
            qd = "%s/%s/queue" % (sd, w)
            if w.startswith("w") and os.path.isdir(qd):
                for f in sorted(os.listdir(qd)):
                    p = open(qd + "/" + f).read()
                    if re.search(
                        r"ENGINE\s*=\s*MEMORY|default_tmp_storage_engine\s*=\s*MEMORY",
                        p,
                        re.IGNORECASE,
                    ):
                        continue  # confirmed server bug: copying VECTOR into MEMORY
                    if p not in queue:
                        queue.append(p)
    if queue and not a.quiet:
        print("[w%d] %d seed programs preloaded" % (a.worker, len(queue)), flush=True)
    t_end = time.time() + a.seconds
    t_stat = time.time()
    t_sync = time.time()
    execs = 0
    qid = 0
    novel = 0

    def consider(prog, res, from_peer=False):
        nonlocal novel, qid
        cov = res["cov"]
        if cov is None:
            return False
        cov = np.where(R.noise, 0, cov).astype(np.uint8)
        new = (cov & ~R.seen) != 0
        if new.any():
            R.seen |= cov
            qid += 1
            queue.append(prog)
            novel += 1
            if not from_peer:
                open("%s/queue/id%06d.prog" % (WD, qid), "w").write(prog)
            return True
        return False

    while time.time() < t_end:
        if not queue or rng.random() < (0.5 if len(queue) < 5 else 0.04):
            prog = sqlgen.new_program(rng)
        else:
            base = rng.choice(queue[-30:]) if rng.random() < 0.6 else rng.choice(queue)
            if "/*c" not in base and rng.random() < a.mc_rate:
                base = sqlgen.to_mc(
                    rng, base
                )  # old single-connection seeds join the multi-connection mix
            prog = base
            for _ in range(rng.choice([1, 1, 2, 3])):
                prog = sqlgen.mutate(rng, prog, rng.sample(queue, min(3, len(queue))))
        res = R.execute(prog, dump=(execs % a.dump_every == 0))
        execs += 1
        for sig, det in res["finds"]:
            if save_finding(sig, det, prog, a.worker, counts) and not known_issue(
                sig, det
            ):
                print("[w%d] NEW FINDING %s" % (a.worker, sig[:150]), flush=True)
        consider(prog, res)
        if time.time() - t_sync > a.sync_every:  # import other workers' queues
            t_sync = time.time()
            for w in os.listdir(OUT):
                if (
                    not w.startswith("w")
                    or w == "w%d" % a.worker
                    or not os.path.isdir("%s/%s/queue" % (OUT, w))
                ):
                    continue
                for f in sorted(os.listdir("%s/%s/queue" % (OUT, w))):
                    key = w + "/" + f
                    if key in qfiles:
                        continue
                    qfiles.add(key)
                    queue.append(open("%s/%s/queue/%s" % (OUT, w, f)).read())
        if time.time() - t_stat > 30:
            t_stat = time.time()
            edges = int((R.seen > 0).sum())
            tm = R.tm
            n = max(tm[3], 1)
            print(
                "      per exec: setup %.2fs program %.2fs audit %.2fs"
                % (tm[0] / n, tm[1] / n, tm[2] / n),
                flush=True,
            )
            print(
                "[w%d] %5ds execs %d (%.1f/s) queue %d edges %d stmts ok/err %d/%d restarts %d broken %d findings %d (%d sigs)"
                % (
                    a.worker,
                    int(time.time() - (t_end - a.seconds)),
                    execs,
                    execs / max(1, time.time() - (t_end - a.seconds)),
                    len(queue),
                    edges,
                    R.stmts_ok,
                    R.stmts_err,
                    R.restarts,
                    R.broken,
                    sum(counts.values()),
                    len(counts),
                ),
                flush=True,
            )
    json.dump(
        {
            "execs": execs,
            "queue": len(queue),
            "edges": int((R.seen > 0).sum()),
            "ok": R.stmts_ok,
            "err": R.stmts_err,
            "restarts": R.restarts,
            "findings": counts,
            "errors": sorted(
                [[k[0], k[1], v, R.err_ex.get(k, "")] for k, v in R.errs.items()],
                key=lambda x: -x[2],
            )[:300],
        },
        open(WD + "/summary.json", "w"),
        indent=1,
    )
    print(
        "[w%d] done: %d execs, queue %d, %d finding signatures"
        % (a.worker, execs, len(queue), len(counts))
    )
    R.srv.e.stop()


if __name__ == "__main__":
    try:
        main()
    finally:
        r = globals().get("RUNNER")
        if r is not None and r.alive():
            r.srv.e.stop()  # never leave a private server behind
