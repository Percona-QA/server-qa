# Copyright (c) 2026 Percona LLC
"""Tiny shared harness: start a private Percona (vector-mvp build) or MariaDB 11.8.5 server, run SQL, stop it.
Only the Popen handle this process created is ever signalled."""

import os
import shutil
import subprocess
import sys
import tempfile
import time

# Locations come from environment variables; nothing is assumed about the machine.
MARIA = os.environ.get(
    "MARIADB_DIR", ""
)  # MariaDB install dir, only for the MariaDB comparisons
PS_ORIG = os.environ.get(
    "PS_BUILD", ""
)  # Percona Server build dir (contains runtime_output_directory/mysqld)
PS_DEBUG = os.environ.get(
    "PS_DEBUG_BUILD", ""
)  # debug build, only for the debug-fault scripts
SCRATCH = (
    os.environ.get("SCRATCH") or tempfile.gettempdir()
)  # where private servers keep their datadirs


class Eng:
    def __init__(self, kind, build=None, port="28990", dims=16, m=8, tag=""):
        self.m = m
        self.prefix = []
        self.extra = []
        self.init_extra = os.environ.get("ENG_INIT_EXTRA", "").split()
        self.redo = "64M"
        self.bp = "1G"
        self.cap = 4294967296
        self.dims = dims
        self.kind = kind
        self.build = build or PS_ORIG
        self.port = port
        self.root = SCRATCH + "/en%d%s" % (os.getpid(), tag)
        self.data = self.root + "/data"
        self.sock = (
            (os.environ["ENG_SOCK_DIR"] + "/en%d%s.sock" % (os.getpid(), tag))
            if os.environ.get("ENG_SOCK_DIR")
            else self.root + "/s.sock"
        )
        self.p = None  # a unix socket cannot live on a FUSE mount
        os.makedirs(self.root)
        self.ps = kind == "percona"
        self.bin = (
            (self.build + "/runtime_output_directory") if self.ps else (MARIA + "/bin")
        )
        self.cli = self.bin + ("/mysql" if self.ps else "/mariadb")
        self.adm = self.bin + ("/mysqladmin" if self.ps else "/mariadb-admin")

    # dialect
    def vec(self, floats):
        s = "[" + ",".join("%.3f" % f for f in floats) + "]"
        return ("STRING_TO_VECTOR('%s')" if self.ps else "VEC_FromText('%s')") % s

    def rand_vec_sql(self):
        return (
            "STRING_TO_VECTOR(CONCAT('[', CONCAT_WS(',', %s), ']'))"
            if self.ps
            else "VEC_FromText(CONCAT('[', CONCAT_WS(',', %s), ']'))"
        ) % ",".join("ROUND(RAND()*2-1,3)" for _ in range(self.dims))

    def dist(self, q):
        return (
            ("DISTANCE(v, %s, 'euclidean')" % q)
            if self.ps
            else ("VEC_DISTANCE_EUCLIDEAN(v, %s)" % q)
        )

    @property
    def ef_var(self):
        return "innodb_hnsw_ef_search" if self.ps else "mhnsw_ef_search"

    @property
    def create_sql(self):
        idx = (
            "VECTOR KEY vk (v) TYPE hnsw (M = %d)"
            if self.ps
            else "VECTOR INDEX vk (v) M=%d DISTANCE=euclidean"
        ) % self.m
        return (
            "CREATE TABLE v (pkey BIGINT UNSIGNED PRIMARY KEY AUTO_INCREMENT, v VECTOR(%d) NOT NULL, %s)"
            % (self.dims, idx)
        )

    def fill(self, n):
        cte = "cte_max_recursion_depth" if self.ps else "max_recursive_iterations"
        return (
            "SET SESSION %s=10000000; INSERT INTO v (v) SELECT %s FROM (WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM s WHERE n<%d) SELECT n FROM s) q"
            % (cte, self.rand_vec_sql(), n)
        )

    @property
    def ctl_create_sql(self):
        return (
            "CREATE TABLE v (pkey BIGINT UNSIGNED PRIMARY KEY AUTO_INCREMENT, v VARBINARY(%d) NOT NULL)"
            % (self.dims * 4)
        )

    def ctl_fill(self, n):
        cte = "cte_max_recursion_depth" if self.ps else "max_recursive_iterations"
        return (
            "SET SESSION %s=10000000; INSERT INTO v (v) SELECT REPEAT(UNHEX(SHA2(RAND(),256)), %d) FROM (WITH RECURSIVE s(n) AS (SELECT 1 UNION ALL SELECT n+1 FROM s WHERE n<%d) SELECT n FROM s) q"
            % (cte, self.dims * 4 // 32, n)
        )

    def rss_mb(self):
        for line in open("/proc/%d/status" % self.p.pid):
            if line.startswith("VmRSS:"):
                return int(line.split()[1]) / 1024.0

    def restart(self):
        self.stop()
        self.start()

    def rebuild_sqls(self):  # whatever actually reclaims dead nodes on this product
        if self.ps:
            return ["OPTIMIZE TABLE v"]
        return [
            "ALTER TABLE v DROP INDEX vk",
            "ALTER TABLE v ADD VECTOR INDEX vk (v) M=8 DISTANCE=euclidean",
        ]

    def aux_mb(self):
        import glob

        pat = "/test/percona_vec_hnsw_*.ibd" if self.ps else "/test/v#i#*.ibd"
        return sum(os.path.getsize(f) for f in glob.glob(self.data + pat)) / 2**20

    # process
    def init_start(self):
        exe = self.bin + ("/mysqld" if self.ps else "/mariadbd")
        if not os.path.exists(exe):
            sys.exit(
                "no server binary at %s: set PS_BUILD (Percona Server build directory) "
                "or MARIADB_DIR (MariaDB install directory)" % exe
            )
        if self.ps:
            subprocess.run(
                [
                    self.bin + "/mysqld",
                    "--no-defaults",
                    "--initialize-insecure",
                    "--basedir=" + self.build,
                    "--datadir=" + self.data,
                    "--innodb-redo-log-capacity=64M",
                ]
                + self.init_extra,
                check=False,
                capture_output=True,
            )
        else:
            subprocess.run(
                [
                    MARIA + "/scripts/mariadb-install-db",
                    "--no-defaults",
                    "--basedir=" + MARIA,
                    "--datadir=" + self.data,
                    "--auth-root-authentication-method=normal",
                ],
                check=False,
                capture_output=True,
            )
        self.start()
        self.sql("CREATE DATABASE IF NOT EXISTS test", db="mysql")

    def start(self):
        if self.ps:
            cmd = [
                self.bin + "/mysqld",
                "--no-defaults",
                "--basedir=" + self.build,
                "--datadir=" + self.data,
                "--port=" + self.port,
                "--socket=" + self.sock,
                "--mysqlx=OFF",
                "--skip-log-bin",
                "--innodb-buffer-pool-size=" + self.bp,
                "--innodb-redo-log-capacity=" + self.redo,
                "--innodb-hnsw-max-memory=%d" % self.cap,
                "--log-error=" + self.root + "/e.err",
                "--pid-file=" + self.root + "/p.pid",
            ] + self.extra
        else:
            cmd = [
                self.bin + "/mariadbd",
                "--no-defaults",
                "--basedir=" + MARIA,
                "--datadir=" + self.data,
                "--socket=" + self.sock,
                "--skip-networking",
                "--innodb-buffer-pool-size=1G",
                "--mhnsw-max-cache-size=2G",
                "--log-error=" + self.root + "/e.err",
                "--pid-file=" + self.root + "/p.pid",
            ] + self.extra
        self.p = subprocess.Popen(
            self.prefix + cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
        )
        for _ in range(720):
            if self.p.poll() is not None:
                sys.exit("server did not start")
            if (
                subprocess.run(
                    [self.adm, "--no-defaults", "-uroot", "-S" + self.sock, "ping"],
                    check=False,
                    capture_output=True,
                ).returncode
                == 0
            ):
                return
            time.sleep(0.5)

    def stop(self):
        if self.p is None:
            return
        subprocess.run(
            [self.adm, "--no-defaults", "-uroot", "-S" + self.sock, "shutdown"],
            check=False,
            capture_output=True,
        )
        try:
            self.p.wait(timeout=600)
        except Exception:
            self.p.kill()
            self.p.wait()

    def sql(self, q, db="test", t=6000):
        if len(q) > 60000:  # too long for argv: feed through stdin
            r = subprocess.run(
                [
                    self.cli,
                    "--no-defaults",
                    "-uroot",
                    "-S" + self.sock,
                    "-N",
                    "-B",
                    "--force",
                    db,
                ],
                input=q,
                check=False,
                capture_output=True,
                text=True,
                timeout=t,
            )
        else:
            r = subprocess.run(
                [
                    self.cli,
                    "--no-defaults",
                    "-uroot",
                    "-S" + self.sock,
                    "-N",
                    "-B",
                    "--force",
                    db,
                    "-e",
                    q,
                ],
                check=False,
                capture_output=True,
                text=True,
                timeout=t,
            )
        return (r.stdout + r.stderr).strip()

    def cleanup(self):
        shutil.rmtree(self.root, ignore_errors=True)
