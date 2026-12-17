#!/usr/bin/env python3
"""
Shared helper for PXB incremental backup load tests.
BackupTestHelper can be imported and used from inc_backup_load_tests.py and other scripts.
"""

from __future__ import annotations

import glob
import os
import re
import shutil
import signal
import stat
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from datetime import datetime

import psutil
import pytest

# Print test progress as it happens. When stdout is not a terminal (piped to
# tee, redirected to a file, or run from Jenkins) Python buffers it in blocks,
# and with -s the output then only appears when pytest prints the test result.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(line_buffering=True)
    except (AttributeError, ValueError):
        pass

# Line printed before and after each test, so its output is easy to find
# (the bash scripts printed the same 83-character line between tests).
TEST_SEPARATOR = "#" * 83


@contextmanager
def banner_for_test(test_name: str | None):
    """Print a ``# Test: <name>`` header now and ``# End of test: <name>`` when the block ends.

    Used around each suite's ``test_helper`` fixture body (setup, the test
    itself and cleanup). The footer is printed even when the test fails.
    Not named ``test_*`` so pytest does not collect it from suites that
    import it.
    """
    print(f"\n{TEST_SEPARATOR}")
    print(f"# Test: {test_name}")
    print(TEST_SEPARATOR)
    try:
        yield
    finally:
        print(f"\n# End of test: {test_name}")
        print(TEST_SEPARATOR)

# Import KMIP helper
try:
    from kmip_helper import KMIPHelper
except ImportError:
    KMIPHelper = None

# Set script variables
HOME = os.path.expanduser("~")
# Override via MYSQL_START_TIMEOUT env var; default raised to 180 to absorb the
# ~60s Fortanix KMIP cold-start that the keyring component pays on a brand-new app.
MYSQL_START_TIMEOUT = int(os.environ.get("MYSQL_START_TIMEOUT", "180"))
# Graceful shutdown wait for mysqladmin shutdown (seconds); default 5 minutes.
MYSQL_SHUTDOWN_TIMEOUT = int(os.environ.get("MYSQL_SHUTDOWN_TIMEOUT", "300"))
# TCP port of the primary server; override via MYSQL_PORT to run suites side by side.
MYSQL_PORT = int(os.environ.get("MYSQL_PORT", "21000"))
# Max seconds take_backup() waits for the background load and DDL threads to
# finish before recording the pre-restore baseline.
WRITERS_QUIESCE_TIMEOUT = int(os.environ.get("WRITERS_QUIESCE_TIMEOUT", "600"))
# Each xtrabackup invocation opens its own KMIP/TLS session and pays a fresh
# Fortanix cold-start; occasional invocations exceed xtrabackup's internal ~60s
# tolerance and fail with MY-013714 + 'Encryption can't find master key'.
# run_command() retries those (and only those) failures automatically.
XTRABACKUP_KEYRING_RETRY = int(os.environ.get("XTRABACKUP_KEYRING_RETRY", "2"))
XTRABACKUP_KEYRING_RETRY_DELAY = int(os.environ.get("XTRABACKUP_KEYRING_RETRY_DELAY", "5"))
# Max seconds one xtrabackup run started by run_command() with a log file
# (prepare, copy-back, normal backups) may take. When it is reached the test
# saves gdb stack traces of xtrabackup next to its log, kills it and fails, so
# a hang cannot block a run for hours. 0 disables the timeout (also off with USE_RR).
XTRABACKUP_TIMEOUT = int(os.environ.get("XTRABACKUP_TIMEOUT", "3600"))
# Seconds between the two stack traces taken of a hung xtrabackup: identical
# stacks mean a real hang rather than slow progress.
HANG_STACK_INTERVAL = 30
# Started through this launcher, xtrabackup allows any process of the same
# user to ptrace it (prctl PR_SET_PTRACER_ANY) before it execs. With Yama
# ptrace_scope=1 (Ubuntu/Debian default) gdb can then attach to it without
# sudo; otherwise only its parent could. The setting survives exec.
_PTRACE_ANY_LAUNCHER = (
    "import ctypes, os, sys\n"
    "try:\n"
    "    ctypes.CDLL(None, use_errno=True).prctl(0x59616D61, ctypes.c_ulong(-1), 0, 0, 0)\n"
    "except Exception:\n"
    "    pass\n"
    "os.execvp(sys.argv[1], sys.argv[1:])\n"
)
TEST_BASE_DIR = os.environ.get("TEST_BASE_DIR", os.path.join(HOME, "inc_backup_load_tests"))
XTRABACKUP_DIR = os.environ.get("XTRABACKUP_DIR", os.path.join(HOME, "pxb-9.1/bld_9.1/install/bin"))
MYSQLDIR = os.environ.get("MYSQLDIR", os.path.join(HOME, "mysql-9.1/bld_9.1/install"))
QASCRIPTS = os.environ.get("QASCRIPTS", os.path.join(HOME, "server-qa"))
# DATADIR, BACKUP_DIR, and LOGDIR are now created per-test with test name included
# Optional: run xtrabackup under rr (record and replay). Set USE_RR=1 to enable.
USE_RR = os.environ.get("USE_RR", "0") == "1"

# Optional: enable core dumps for mysqld/xtrabackup. Set ENABLE_CORE_DUMP=1 to enable.
# When disabled, the --core-file flag is omitted from all mysqld and xtrabackup commands.
ENABLE_CORE_DUMP = os.environ.get("ENABLE_CORE_DUMP", "0") == "1"
CORE_FILE_OPT = "--core-file" if ENABLE_CORE_DUMP else ""
# KEEP_BACKUPS: keep each test's backup directory (backups + moved-aside
# original datadir) after the test for debugging; by default cleanup()
# removes it to save disk.
#   1           keep it as it is at the end of the test (backups prepared)
#   unprepared  also copy the full and incremental backups to
#               <backup_dir>/unprepared before --prepare changes them, so a
#               failing prepare can be repeated (e.g. for a bug report)
KEEP_BACKUPS_MODE = os.environ.get("KEEP_BACKUPS", "0").strip().lower()
KEEP_BACKUPS = KEEP_BACKUPS_MODE in ("1", "unprepared")
KEEP_UNPREPARED_BACKUP = KEEP_BACKUPS_MODE == "unprepared"
# XTRABACKUP_PREPARE_OPEN_FILES=N: add --innodb-open-files=N to every
# xtrabackup --prepare (_prepare_args_for_pxb_version). Unset: xtrabackup's
# default (300). A suite can also set BackupTestHelper.prepare_open_files.
XTRABACKUP_PREPARE_OPEN_FILES = os.environ.get("XTRABACKUP_PREPARE_OPEN_FILES", "").strip()

# KMIP Configurations
KMIP_CONFIGS = {
    "pykmip": "addr=127.0.0.1,image=satyapercona/kmip:latest,port=5696,name=kmip_pykmip",
    "fortanix": "addr=216.180.120.88,port=5696,name=kmip_fortanix,setup_script=fortanix_kmip_setup.py",
    # "hashicorp": "addr=127.0.0.1,port=5696,name=kmip_hashicorp,setup_script=hashicorp_kmip_setup.py",
    # "ciphertrust": "addr=127.0.0.1,port=5696,name=kmip_ciphertrust,setup_script=setup_kmip_api.py",
}

# Set tool variables
LOAD_TOOL = os.environ.get("LOAD_TOOL", "pstress")  # Set value as pstress/sysbench
LOAD_TOOL_DIR = os.environ.get("LOAD_TOOL_DIR", os.path.join(HOME, "pstress_9.1/src"))  # pstress dir
NUM_TABLES = 25  # This will make 50 tables on the database tt_1, tt_1_p, .. tt_25, tt_25_p
TABLE_SIZE = 100
# Table count and rows per table for the suites that load sysbench sbtest
# tables (innodb_myrocks, replication, upgrade), as in their bash scripts.
# NUM_TABLES/TABLE_SIZE above are the inc_backup_load (pstress) values.
SYSBENCH_NUM_TABLES = 10
SYSBENCH_TABLE_SIZE = 1000
SECONDS = 60
THREADS = 5

# PXB Lock option
LOCK_DDL = "on"  # lock_ddl accepted values (on, reduced)

# Additional configuration from environment
# S3/xbcloud configuration (used by cloud backup tests).
# Unset variables default to "" so tests can skip cleanly with a clear message
# instead of failing with an obscure xbcloud error.
S3_BUCKET = os.environ.get("S3_BUCKET", "")
S3_ACCESS_KEY = os.environ.get("S3_ACCESS_KEY", "")
S3_SECRET_KEY = os.environ.get("S3_SECRET_KEY", "")
S3_REGION = os.environ.get("S3_REGION", "")
S3_ENDPOINT = os.environ.get("S3_ENDPOINT", "")
# Optional restricted S3 user for test_cloud_backup_md5_delete_prefix_scope:
# may list the bucket and write/delete only under "<S3_SCOPED_PREFIX>/".
S3_SCOPED_ACCESS_KEY = os.environ.get("S3_SCOPED_ACCESS_KEY", "")
S3_SCOPED_SECRET_KEY = os.environ.get("S3_SCOPED_SECRET_KEY", "")
S3_SCOPED_PREFIX = os.environ.get("S3_SCOPED_PREFIX", "")
# SHA-256 of an empty string -- the fixed x-amz-content-sha256 value for a
# request with no body. curl's --aws-sigv4 computes and sends this header
# itself on some versions but not others (observed missing entirely against
# real AWS S3 with the curl build on the CI host, even though it works
# against MinIO either way); passing it explicitly makes the signed request
# independent of that curl-version behavior.
S3_EMPTY_PAYLOAD_SHA256 = "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855"
# xbstream FIFO data sink (PXB >= 8.0.33-28), used by take_backup(backup_type="fifo").
# FIFO_STREAMS named pipes carry the stream between xtrabackup, xbcloud and
# xbstream; the value must be the same on both sides of each pipe.
FIFO_STREAMS = int(os.environ.get("FIFO_STREAMS", "30"))
# --parallel for "xbstream -x" when it extracts a FIFO download.
FIFO_PARALLEL = int(os.environ.get("FIFO_PARALLEL", "64"))
# Seconds to wait for the second process of a FIFO pair (xtrabackup after
# xbcloud put, xbstream after xbcloud get) once the first has exited.
FIFO_WAIT_TIMEOUT = int(os.environ.get("FIFO_WAIT_TIMEOUT", "600"))
# Max seconds for one whole FIFO transfer (xtrabackup + xbcloud put, or
# xbcloud get + xbstream -x), so a process that stalls with the pipes open
# cannot block the suite. When reached, the test saves stack traces of the
# processes still running next to their logs, kills both and fails.
# Default: XTRABACKUP_TIMEOUT; 0 disables it (also off with USE_RR).
FIFO_TRANSFER_TIMEOUT = int(os.environ.get("FIFO_TRANSFER_TIMEOUT", str(XTRABACKUP_TIMEOUT)))
INSTALL_TYPE = os.environ.get("INSTALL_TYPE", "tarball")  # tarball or package
ROCKSDB = os.environ.get("ROCKSDB", "enabled")  # enabled or disabled
BACKUP_USER = os.environ.get("BACKUP_USER", "root")
ENCRYPT_KEY = os.environ.get("ENCRYPT_KEY", "mHU3Zs5sRcSB7zBAJP1BInPP5lgShKly")
RANDOM_TYPE = os.environ.get("RANDOM_TYPE", "uniform")

# xtrabackup options renamed in PXB 8.4.0-8 and 9.7.2-2 (PXB-3758, PXB-3840).
# The old names still work but print a deprecation warning and will be
# removed in a future release. Passing old and new name together is an error.
PXB_RENAMED_OPTIONS = {
    "apply-log-only": "apply-redo-only",
    "incremental-basedir": "backup-incremental-base",
    "incremental-dir": "prepare-incremental-from-dir",
}

class MySQLServer:
    """A single mysqld instance (primary or replica).

    Owns per-instance state (datadir, socket_path, port, server_id, mysqld_options,
    pid, ...) and the per-instance lifecycle (initialize_datadir, start, stop,
    destroy, mysql, check_tables).  BackupTestHelper holds one primary and a list
    of replicas as instances of this class.
    """

    def __init__(
        self,
        name: str,
        datadir: str,
        socket_path: str,
        port: int,
        basedir: str,
        error_log: str,
        logdir: str,
        server_id: int | None = None,
        mysqld_options: str = "",
        use_rr: bool = False,
        start_timeout: int = MYSQL_START_TIMEOUT,
        report_host: str | None = None,
        tmpdir: str | None = None,
        extra_start_args: list[str] | None = None,
    ):
        self.name = name
        self.datadir = datadir
        self.socket_path = socket_path
        self.port = port
        self.basedir = basedir
        self.mysqldir = basedir  # Alias used when composing bin/mysql paths
        self.error_log = error_log
        self.logdir = logdir
        self.server_id = server_id
        self.mysqld_options = mysqld_options
        self.use_rr = use_rr
        self.start_timeout = start_timeout
        self.report_host = report_host
        self.tmpdir = tmpdir
        self.extra_start_args: list[str] = list(extra_start_args or [])
        self.pid: int | None = None

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def initialize_datadir(self) -> None:
        """Wipe and (re)create ``datadir`` via ``mysqld --initialize-insecure``."""
        if os.path.exists(self.datadir):
            shutil.rmtree(self.datadir)

        os.makedirs(self.logdir, exist_ok=True)
        print(f"=>Creating data directory for '{self.name}'")
        log_file = os.path.join(self.logdir, f"{self.name}_install.log")
        # Bootstrap with the same mysqld_options the server will start with, so
        # options that must be set at initialization time (e.g.
        # --innodb_sys_tablespace_encrypt, keyring early-plugin-load) are honored.
        # Mirrors the bash `./all_no_cl "${MYSQLD_OPTIONS}"` behavior.
        bootstrap_cmd = [
            os.path.join(self.basedir, "bin/mysqld"),
            "--no-defaults",
            f"--datadir={self.datadir}",
            "--initialize-insecure",
        ]
        if self.mysqld_options:
            bootstrap_cmd += self.mysqld_options.split()
        with open(log_file, "w") as f:
            subprocess.run(
                bootstrap_cmd,
                stdout=f,
                stderr=subprocess.STDOUT,
                check=True,
            )
        print(f"..Data directory '{self.datadir}' created")

    def start(self, extra_args: list[str] | None = None) -> None:
        """Launch this mysqld instance and wait until it answers ``mysqladmin ping``."""
        print(f"=>Starting MySQL server '{self.name}' on port {self.port}")
        mysqld_path = os.path.join(self.basedir, "bin/mysqld")
        cmd: list[str] = ["rr", mysqld_path] if self.use_rr else [mysqld_path]
        cmd += ["--no-defaults"]
        if ENABLE_CORE_DUMP:
            cmd.append("--core-file")
        cmd += [
            f"--basedir={self.basedir}",
            f"--datadir={self.datadir}",
        ]
        if self.tmpdir:
            cmd.append(f"--tmpdir={self.tmpdir}")
        cmd += self.mysqld_options.split()
        cmd += [
            f"--port={self.port}",
            f"--socket={self.socket_path}",
            f"--plugin-dir={self.basedir}/lib/plugin",
            f"--log-error={self.error_log}",
            # No test uses X Protocol; its default 33060 port and
            # /tmp/mysqlx.sock would collide with any other mysqld on the
            # host. "loose-" keeps 5.7 (no mysqlx plugin) starting.
            "--loose-mysqlx=OFF",
        ]
        if self.server_id is not None:
            cmd.append(f"--server-id={self.server_id}")
        if self.report_host is not None:
            cmd.append(f"--report-host={self.report_host}")
            cmd.append(f"--report-port={self.port}")
        cmd += list(self.extra_start_args)
        if extra_args:
            cmd += list(extra_args)

        process = subprocess.Popen(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.pid = process.pid

        mysqladmin_path = os.path.join(self.basedir, "bin/mysqladmin")
        for x in range(self.start_timeout + 1):
            time.sleep(1)
            try:
                result = subprocess.run(
                    [mysqladmin_path, "-uroot", f"-S{self.socket_path}", "ping"],
                    capture_output=True,
                    check=False,
                )
                if result.returncode == 0:
                    print(f"..Server '{self.name}' started successfully")
                    return
            except Exception:  # noqa: BLE001
                pass

            if x == self.start_timeout:
                pytest.fail(
                    f"ERR: Server '{self.name}' could not be started. "
                    f"Please check error log: {self.error_log}"
                )

    def stop(self, timeout: int = MYSQL_SHUTDOWN_TIMEOUT) -> None:
        """Gracefully shut down this instance, falling back to SIGTERM/SIGKILL."""
        if self.is_alive():
            result = subprocess.run(
                [
                    os.path.join(self.basedir, "bin/mysqladmin"),
                    "-uroot",
                    f"-S{self.socket_path}",
                    f"--shutdown-timeout={timeout}",
                    "shutdown",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode == 0:
                print(f"..Server '{self.name}' shut down cleanly")
                self.pid = None
                return
            stderr_msg = (result.stderr or "").strip()
            print(f"Warning: mysqladmin shutdown on '{self.name}' returned exit code {result.returncode}")
            if stderr_msg:
                print(f"  stderr: {stderr_msg[:200]}")

        if self.pid:
            try:
                os.kill(self.pid, 0)
                print(f"  Server '{self.name}' pid={self.pid} still running, sending SIGTERM")
                os.kill(self.pid, signal.SIGTERM)
                for _ in range(30):
                    time.sleep(1)
                    try:
                        os.kill(self.pid, 0)
                    except OSError:
                        print(f"  Server '{self.name}' terminated after SIGTERM")
                        break
                else:
                    print(f"  Server '{self.name}' still running after SIGTERM, sending SIGKILL")
                    os.kill(self.pid, signal.SIGKILL)
                    time.sleep(2)
            except (ProcessLookupError, OSError):
                pass
            self.pid = None

    def destroy(self) -> None:
        """Stop the server and remove its data directory (used by cleanup)."""
        self.stop()
        if os.path.exists(self.datadir):
            print(f"=>Removing datadir for '{self.name}': {self.datadir}")
            shutil.rmtree(self.datadir, ignore_errors=True)

    def is_alive(self) -> bool:
        """Return True iff ``mysqladmin ping`` succeeds against this instance."""
        result = subprocess.run(
            [
                os.path.join(self.basedir, "bin/mysqladmin"),
                "-uroot",
                f"-S{self.socket_path}",
                "ping",
            ],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0

    # ------------------------------------------------------------------
    # SQL / utility helpers
    # ------------------------------------------------------------------

    def mysql(
        self,
        query: str,
        database: str = "",
        capture: bool = False,
        check: bool = True,
        user: str = "root",
        vertical: bool = False,
    ) -> str | None:
        """Run a single query via the ``mysql`` CLI client.

        ``vertical`` prints one ``column: value`` line per column (``mysql -E``).
        Use it instead of ending the query with ``\\G``: since MySQL 9.4 the
        client rejects ``\\G`` in ``-e`` ("Unknown command '\\G'") unless
        ``--commands`` is given, while ``-E`` works on every version.
        """
        cmd = [os.path.join(self.basedir, "bin/mysql"), f"-u{user}", f"-S{self.socket_path}"]
        if vertical:
            cmd.append("-E")
        if database:
            cmd.append(database)
        cmd.extend(["-e", query])
        if capture:
            result = subprocess.run(cmd, capture_output=True, text=True, check=check)
            return result.stdout.strip() if result.returncode == 0 else None
        subprocess.run(cmd, capture_output=True, check=check)
        return None

    def check_tables(self, database: str = "test") -> None:
        """Run ``CHECK TABLE`` on every table in ``database``; ``pytest.fail`` on corruption."""
        print(f"Check the table status on '{self.name}' (db={database})")
        check_err = 0

        result = subprocess.run(
            [
                os.path.join(self.basedir, "bin/mysql"),
                "-uroot",
                f"-S{self.socket_path}",
                "-Bse",
                f"SHOW TABLES FROM {database};",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        tables = result.stdout.strip().split("\n")

        for table in tables:
            if not table:
                continue
            print(f"Checking table {table} ...")
            result = subprocess.run(
                [
                    os.path.join(self.basedir, "bin/mysql"),
                    "-uroot",
                    f"-S{self.socket_path}",
                    "-Bse",
                    f"CHECK TABLE {database}.{table}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )

            if result.returncode != 0:
                print(f"ERR: CHECK TABLE {database}.{table} query failed")
                if not self.is_alive():
                    pytest.fail(
                        f"ERR: Server '{self.name}' went down due to corruption in table {database}.{table}"
                    )

            table_status = result.stdout.strip()
            if "OK" not in table_status:
                print(f"ERR: CHECK TABLE {database}.{table} returned status '{table_status}'")
                check_err = 1

        if not self.is_alive():
            pytest.fail(
                f"ERR: Server '{self.name}' went down due to corruption, the restore was unsuccessful"
            )

        if check_err == 0:
            print("All innodb tables status: OK")
        else:
            print("After restore, some tables may be corrupt, check table status is not OK")

    def rewrite_option(self, pattern: str, replacement: str) -> None:
        """Regex-replace a substring in :attr:`mysqld_options` (e.g. for per-replica keyring paths)."""
        self.mysqld_options = re.sub(pattern, replacement, self.mysqld_options)


class BackupTestHelper:
    """Helper class for backup tests."""

    def __init__(
        self,
        xtrabackup_dir: str = XTRABACKUP_DIR,
        mysqldir: str = MYSQLDIR,
        datadir: str | None = None,
        backup_dir: str | None = None,
        logdir: str | None = None,
        load_tool: str = LOAD_TOOL,
        load_tool_dir: str = LOAD_TOOL_DIR,
        num_tables: int = NUM_TABLES,
        table_size: int = TABLE_SIZE,
        seconds: int = SECONDS,
        threads: int = THREADS,
        lock_ddl: str = LOCK_DDL,
        test_name: str | None = None,
    ):
        """Initialize test helper with configuration."""
        self.xtrabackup_dir = xtrabackup_dir
        self.mysqldir = mysqldir
        self.load_tool = load_tool
        self.load_tool_dir = load_tool_dir
        self.num_tables = num_tables
        self.table_size = table_size
        self.seconds = seconds
        self.threads = threads
        self.lock_ddl = lock_ddl
        self.mysql_start_timeout = MYSQL_START_TIMEOUT

        self.s3_bucket = S3_BUCKET
        self.s3_access_key = S3_ACCESS_KEY
        self.s3_secret_key = S3_SECRET_KEY
        self.s3_region = S3_REGION
        self.s3_endpoint = S3_ENDPOINT
        self.install_type = INSTALL_TYPE
        self.rocksdb = ROCKSDB
        self.backup_user = BACKUP_USER
        self.encrypt_key = ENCRYPT_KEY
        self.random_type = RANDOM_TYPE
        self.qascripts = QASCRIPTS

        # Create test-specific directories with test name
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        if test_name:
            # Use test name in directory names; sanitize for paths (e.g. parametrized: test_foo[bar] -> foo-bar)
            test_suffix = (
                test_name.replace("test_", "")
                .replace("_", "-")
                .replace("[", "-")
                .replace("]", "")
            )
            primary_datadir = datadir or os.path.join(TEST_BASE_DIR, f"data_{test_suffix}_{timestamp}")
            self.backup_dir = backup_dir or os.path.join(TEST_BASE_DIR, f"dbbackup_{test_suffix}_{timestamp}")
            self.logdir = logdir or os.path.join(TEST_BASE_DIR, f"backuplogs_{test_suffix}_{timestamp}")
            primary_socket = os.path.join(TEST_BASE_DIR, f"socket_{test_suffix}.sock")
        else:
            # Fallback to timestamp-only if no test name provided
            primary_datadir = datadir or os.path.join(TEST_BASE_DIR, f"data_{timestamp}")
            self.backup_dir = backup_dir or os.path.join(TEST_BASE_DIR, f"dbbackup_{timestamp}")
            self.logdir = logdir or os.path.join(TEST_BASE_DIR, f"backuplogs_{timestamp}")
            primary_socket = os.path.join(TEST_BASE_DIR, "socket.sock")

        # Primary MySQL server (shares basedir with MYSQLDIR).
        # Flags below preserve the exact command line produced by the previous
        # ``start_server`` implementation (max-connections, general-log,
        # log-error-verbosity) so existing tests behave identically.
        self.primary = MySQLServer(
            name="primary",
            datadir=primary_datadir,
            socket_path=primary_socket,
            port=MYSQL_PORT,
            basedir=self.mysqldir,
            error_log=os.path.join(self.logdir, "error.log"),
            logdir=self.logdir,
            server_id=None,
            mysqld_options="",
            use_rr=USE_RR,
            start_timeout=MYSQL_START_TIMEOUT,
            report_host=None,
            tmpdir=None,
            extra_start_args=[
                "--max-connections=1024",
                "--general-log",
                "--log-error-verbosity=3",
            ],
        )
        self.replicas: list[MySQLServer] = []

        # Runtime variables
        self.server_type: str | None = None
        self.server_version: str | None = None
        self.server_version_normalized: int | None = None
        self.xtrabackup_version: str | None = None
        self.xtrabackup_version_normalized: int | None = None
        # Always verify restores with per-table COUNT(*)/CHECKSUM TABLE
        # (verify_data_integrity) instead of pt-table-checksum.
        self.detailed_verify: bool = False
        # Set by _wait_for_writers() to make the ddl_* loops stop at their
        # next iteration once the backups no longer need them.
        self._ddl_stop = threading.Event()
        # xtrabackup_dir -> whether that binary has the PXB-3758/PXB-3840 option names
        self._xb_renamed_options_cache: dict[str, bool] = {}
        self.pstress_binary: str | None = None
        self.backup_params: str = ""
        self.prepare_params: str = ""
        self.restore_params: str = ""
        # take_backup() replays the binlog written after the backup onto the
        # restored server and compares every table with the source. Set False
        # for loads whose binlog does not replay reliably (pstress creates
        # tables without a primary key at random; their row events can fail
        # with ERROR 1032): the restore is then checked with CHECK TABLE only.
        self.replay_binlog: bool = True
        # Number of named pipes for backup_type="fifo" (see FIFO_STREAMS).
        self.fifo_streams: int = FIFO_STREAMS
        # --innodb-open-files for --prepare (see XTRABACKUP_PREPARE_OPEN_FILES); None = default.
        self.prepare_open_files: int | None = (
            int(XTRABACKUP_PREPARE_OPEN_FILES) if XTRABACKUP_PREPARE_OPEN_FILES else None
        )
        self.kmip_helper: KMIPHelper | None = None

        # KMS configuration
        self.kms_region = os.environ.get("KMS_REGION", "us-east-1")
        self.kms_id = os.environ.get("KMS_KEYID", "")
        self.kms_auth_key = os.environ.get("KMS_AUTH_KEY", "")
        self.kms_secret_key = os.environ.get("KMS_SECRET_KEY", "")

        # Initialize paths
        os.environ["PATH"] = f"{os.environ.get('PATH', '')}:{self.xtrabackup_dir}"

    # ------------------------------------------------------------------
    # Back-compat shims proxying to ``self.primary``
    # ------------------------------------------------------------------

    @property
    def socket_path(self) -> str:
        return self.primary.socket_path

    @property
    def datadir(self) -> str:
        return self.primary.datadir

    @property
    def mysql_pid(self) -> int | None:
        return self.primary.pid

    @mysql_pid.setter
    def mysql_pid(self, value: int | None) -> None:
        self.primary.pid = value

    @property
    def mysqld_options(self) -> str:
        return self.primary.mysqld_options

    @mysqld_options.setter
    def mysqld_options(self, value: str) -> None:
        self.primary.mysqld_options = value

    @property
    def fifo_dir(self) -> str:
        """Directory for the named pipes of backup_type="fifo" (inside ``backup_dir``)."""
        return os.path.join(self.backup_dir, "fifo")

    def _xtrabackup_cmd_prefix(self) -> list[str]:
        """Return command prefix for xtrabackup; prepend 'rr' when USE_RR=1."""
        xtrabackup_path = os.path.join(self.xtrabackup_dir, "xtrabackup")
        if USE_RR:
            return ["rr", xtrabackup_path]
        return [xtrabackup_path]

    @staticmethod
    def normalize_version(version_str: str) -> int:
        """Normalize version string to integer for comparison.
        
        Returns version as integer using zero-padded format:
        - 8.4.6 -> 80406
        - 8.0.0 -> 80000
        - 10.0.0 -> 100000
        - 10.5.3 -> 100503
        
        This matches the bash script's normalize_version function which uses
        printf %02d%02d%02d format. The format supports versions up to 99.99.99.
        """
        major = 0
        minor = 0
        patch = 0

        match = re.match(r"^(\d+)\.(\d+)\.?(\d*)([\.0-9])*$", version_str)
        if match:
            major = int(match.group(1))
            minor = int(match.group(2))
            patch = int(match.group(3)) if match.group(3) else 0

        # Return as integer: 8.4.6 -> 80406, 10.0.0 -> 100000
        # Format: %02d%02d%02d means 2 digits each, so max is 99.99.99
        return int(f"{major:02d}{minor:02d}{patch:02d}")

    @staticmethod
    def normalize_xtrabackup_version(version_str: str) -> int:
        """Normalize PXB version for comparison (e.g. ``8.4.0-6`` -> ``8040006``).

        Separate from ``normalize_version`` even though both PS (e.g. ``8.4.10-10``)
        and PXB (e.g. ``8.4.0-6``) use a suffix after ``-``: for PS we compare
        server semver only, while for PXB some fixes are gated on the release
        number after the dash, so it must be included in the normalized value.
        """
        match = re.match(r"^(\d+)\.(\d+)\.(\d+)(?:-(\d+))?$", version_str)
        if not match:
            return 0
        major = int(match.group(1))
        minor = int(match.group(2))
        patch = int(match.group(3))
        release = int(match.group(4)) if match.group(4) else 0
        return major * 1_000_000 + minor * 10_000 + patch * 100 + release

    def require_pxb_fix(self, ticket: str, fixed_in: dict[str, str]) -> None:
        """Skip the calling test unless this xtrabackup build ships ``ticket``'s fix.

        ``fixed_in`` maps each release line that got the fix to its first fixed
        version, e.g. ``{"8.4": "8.4.0-8", "9.7": "9.7.2-2"}``. A build on a
        listed line must be at least that version; a build on a line newer
        than every listed one is assumed to carry the fix; any other line
        (older, or an innovation release in between) is skipped.
        """
        if self.xtrabackup_version_normalized is None:
            self.xtrabackup_version, self.xtrabackup_version_normalized = self.get_xtrabackup_version()
        line = tuple(int(p) for p in self.xtrabackup_version.split(".")[:2])
        lines = {tuple(int(p) for p in k.split(".")): v for k, v in fixed_in.items()}
        if line in lines:
            if self.xtrabackup_version_normalized >= self.normalize_xtrabackup_version(lines[line]):
                return
        elif line > max(lines):
            return
        fixed = ", ".join(f">= {v}" for v in fixed_in.values())
        pytest.skip(f"{ticket} requires PXB {fixed} (found {self.xtrabackup_version})")

    def get_mysql_version(self) -> tuple[str, int]:
        """Get MySQL version and normalized version. Also sets server_type from version output."""
        try:
            result = subprocess.run(
                [os.path.join(self.mysqldir, "bin/mysqld"), "--version"],
                capture_output=True,
                text=True,
                check=True,
            )
            if self.server_type is None:
                self.server_type = "MS" if "MySQL Community Server" in result.stdout else "PS"
            # Keep the Percona release suffix (e.g. 9.7.4-4) in the returned
            # string; normalize_version still uses the base semver only.
            version_match = re.search(
                r"Ver\s+(\d+\.\d+\.\d+(?:-\d+)?)", result.stdout
            )
            if version_match:
                ver = version_match.group(1)
                normalized = self.normalize_version(ver.split("-", 1)[0])
                return ver, normalized
        except Exception as e:
            print(f"Error getting MySQL version: {e}")
        return "0.0.0", 0

    def get_xtrabackup_version(self) -> tuple[str, int]:
        """Get xtrabackup version and normalized version.

        Parses ``xtrabackup --version`` output, e.g.
        ``xtrabackup version 8.4.0-6 based on MySQL server 8.4.0 ...`` ->
        ``('8.4.0-6', 8040006)``.
        """
        try:
            result = subprocess.run(
                [os.path.join(self.xtrabackup_dir, "xtrabackup"), "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
            out = (result.stdout or "") + (result.stderr or "")
            m = re.search(
                r"xtrabackup\s+version\s+(\d+)\.(\d+)\.(\d+)(?:-(\d+))?",
                out,
                re.IGNORECASE,
            )
            if m:
                major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
                release = int(m.group(4)) if m.group(4) else 0
                ver = (
                    f"{major}.{minor}.{patch}"
                    if release == 0
                    else f"{major}.{minor}.{patch}-{release}"
                )
                return ver, self.normalize_xtrabackup_version(ver)
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"Error getting xtrabackup version: {exc}")
        return "0.0.0", 0

    def _prepare_args_for_pxb_version(self, prepare_params: str) -> list[str]:
        """Split ``prepare_params`` and append the prepare flags every prepare gets.

        ``--check-tables`` on PXB >= 8.4.0-6, and ``--innodb-open-files`` when
        ``prepare_open_files`` is set (XTRABACKUP_PREPARE_OPEN_FILES).
        """
        args = prepare_params.split() if prepare_params else []
        if self.xtrabackup_version_normalized is None:
            self.xtrabackup_version, self.xtrabackup_version_normalized = (
                self.get_xtrabackup_version()
            )
        if (
            self.xtrabackup_version_normalized
            >= self.normalize_xtrabackup_version("8.4.0-6")
            and "--check-tables" not in args
        ):
            args.append("--check-tables")
        if self.prepare_open_files and not any(
            a.startswith(("--innodb-open-files", "--innodb_open_files")) for a in args
        ):
            args.append(f"--innodb-open-files={self.prepare_open_files}")
        return args

    def redo_size_opt(self, size) -> str:
        """XtraBackup option that declares the redo log size for prepare/backup.

        ``--innodb-log-file-size`` was removed in PXB 9.x (unknown variable);
        9.x only accepts ``--innodb-redo-log-capacity``. Gated on the
        xtrabackup binary, not the server, so mixed PS/PXB lines stay correct.
        """
        if self.xtrabackup_version_normalized is None:
            self.xtrabackup_version, self.xtrabackup_version_normalized = (
                self.get_xtrabackup_version()
            )
        name = (
            "--innodb-redo-log-capacity"
            if self.xtrabackup_version_normalized >= 9000000
            else "--innodb-log-file-size"
        )
        return f"{name}={size}"

    def backup_cmd_args(self, target_dir: str) -> list[str]:
        """Common argv for ``xtrabackup --backup`` into ``target_dir`` (no ``--no-defaults``)."""
        # xtrabackup creates the target directory itself, but not its parents.
        parent = os.path.dirname(target_dir)
        if parent:
            os.makedirs(parent, exist_ok=True)
        return [
            f"--user={self.backup_user}",
            "--password=",
            "--backup",
            f"--target-dir={target_dir}",
            f"-S{self.socket_path}",
            f"--datadir={self.datadir}",
            *CORE_FILE_OPT.split(),
        ]

    def run_xtrabackup(
        self,
        args: list[str],
        log_name: str,
        *,
        check: bool = False,
        label: str | None = None,
    ) -> tuple[int, str, str]:
        """Run xtrabackup with ``args``; return ``(returncode, combined output, log_file)``.

        ``log_name`` is a short stem written under ``self.logdir`` as
        ``{log_name}_log``. When ``check=True``, fail the test on non-zero exit.
        ``label`` is an optional progress string (e.g. ``Taking compressed full
        backup``); when omitted, ``log_name`` is used.
        """
        action = label or log_name
        print(f"=>Running xtrabackup: {action}")
        log_file = os.path.join(self.logdir, f"{log_name}_log")
        cmd = self._xtrabackup_cmd_prefix() + ["--no-defaults", *args]
        result = self.run_command(cmd, check=False, log_file=log_file)
        out = (result.stdout or "") + (result.stderr or "")
        if result.returncode == 0:
            print(f"..xtrabackup '{action}' was successful.\n  Logs available at: {log_file}")
        else:
            print(
                f"..xtrabackup '{action}' exited {result.returncode}.\n"
                f"  Logs available at: {log_file}"
            )
        if check and result.returncode != 0:
            pytest.fail(f"ERR: xtrabackup '{action}' failed. Log: {log_file}")
        return result.returncode, out, log_file
    def _xb_has_renamed_options(self) -> bool:
        """Whether the xtrabackup in ``xtrabackup_dir`` has the PXB-3758/PXB-3840 option names.

        The names exist from PXB 8.4.0-8 (8.4 series) and PXB 9.7.2-2. The
        result is cached per ``xtrabackup_dir``, because the upgrade tests
        temporarily switch ``xtrabackup_dir`` to an older PXB binary.
        """
        xb_dir = self.xtrabackup_dir
        if xb_dir not in self._xb_renamed_options_cache:
            _, version = self.get_xtrabackup_version()
            self._xb_renamed_options_cache[xb_dir] = (
                version >= self.normalize_xtrabackup_version("9.7.2-2")
                or self.normalize_xtrabackup_version("8.4.0-8")
                <= version
                < self.normalize_xtrabackup_version("8.5.0")
            )
        return self._xb_renamed_options_cache[xb_dir]

    def xb_opt(self, name: str) -> str:
        """Return ``--<name>`` for the xtrabackup in ``xtrabackup_dir``.

        ``name`` is the old option name (a key of ``PXB_RENAMED_OPTIONS``,
        e.g. ``"apply-log-only"``). Returns the new name on PXB versions that
        have it, so the tests don't use deprecated options, and the old name
        on older PXB versions, which don't know the new one.
        """
        if self._xb_has_renamed_options():
            return f"--{PXB_RENAMED_OPTIONS[name]}"
        return f"--{name}"

    def get_mysql_type(self) -> str:
        """Get server type (PS or MS). Uses version output; does not require server to be running."""
        if self.server_type is None:
            self.get_mysql_version()
        return self.server_type or "PS"

    def check_pt_checksum(self):
        """Check PT Checksum tools compatibility."""
        if not shutil.which("pt-table-checksum"):
            pytest.fail("ERROR: pt-table-checksum is not installed")

        try:
            result = subprocess.run(
                ["pt-table-checksum", "--version"],
                capture_output=True,
                text=True,
                check=False,
            )
            pt_ver_match = re.search(r"(\d+\.\d+\.\d+)", result.stdout)
            if pt_ver_match:
                pt_ver = pt_ver_match.group(1)
                pt_ver_norm = self.normalize_version(pt_ver)

                if (
                    self.server_version_normalized >= 80000
                    and self.server_version_normalized < 80400
                    and pt_ver_norm < self.normalize_version("3.0.9")
                ):
                    pytest.fail(
                        f"ERROR: MySQL 8.0 requires pt-table-checksum 3.0.9 or later (but found {pt_ver})"
                    )
                elif (
                    self.server_version_normalized >= 80400
                    and pt_ver_norm < self.normalize_version("3.7.0")
                ):
                    pytest.fail(
                        f"ERROR: MySQL 8.4 and higher versions requires pt-table-checksum 3.7.0 or later (but found {pt_ver})"
                    )
        except Exception as e:
            print(f"Warning: Could not check pt-table-checksum version: {e}")

    def check_dependencies(self):
        """Verify sysbench + pt-table-checksum are installed and pt version is compatible."""
        if not shutil.which("sysbench"):
            pytest.fail("Missing required dependency: sysbench")
        self.check_pt_checksum()

    def run_command(
        self,
        cmd: list[str],
        check: bool = True,
        capture_output: bool = True,
        log_file: str | None = None,
        background: bool = False,
    ) -> subprocess.Popen:
        """Run a shell command.

        For xtrabackup invocations, retries automatically on the Fortanix KMIP
        cold-start failure signature (MY-013714 + 'Encryption can't find master
        key' in the captured output). Each xtrabackup process opens its own
        KMIP/TLS session and pays a per-process cold-start; ~1 in N invocations
        exceed xtrabackup's internal ~60s tolerance and fail. Tunable via:
          - XTRABACKUP_KEYRING_RETRY        (default 2 - up to 3 attempts total)
          - XTRABACKUP_KEYRING_RETRY_DELAY  (default 5 - seconds between attempts)
        Retries only fire when the exact pair of substrings is present, so
        genuine xtrabackup failures fall through unchanged.
        """
        if log_file:
            os.makedirs(os.path.dirname(log_file), exist_ok=True)
            with open(log_file, "a") as f:
                f.write(f"Command: {' '.join(cmd)}\n")
                f.write(f"Time: {datetime.now()}\n")

        if background:
            process = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL if not log_file else open(log_file, "a"),
                stderr=subprocess.STDOUT,
            )
            return process

        is_xtrabackup = any(
            os.path.basename(str(part)) == "xtrabackup" for part in cmd[:2]
        )
        max_retries = (
            XTRABACKUP_KEYRING_RETRY if is_xtrabackup and capture_output else 0
        )

        # xtrabackup with a log file: its output goes to the log while it runs
        # (tail -f shows a slow or stuck prepare), with XTRABACKUP_TIMEOUT.
        live_log = bool(is_xtrabackup and log_file and capture_output)

        attempt = 0
        while True:
            # Run with check=False internally so we can decide on retry;
            # the user's `check` is honored once the loop terminates.
            if live_log:
                result = self._run_xtrabackup_live(cmd, log_file)
            else:
                result = subprocess.run(
                    cmd,
                    capture_output=capture_output,
                    text=True,
                    check=False,
                )
            if log_file and capture_output and not live_log:
                with open(log_file, "a", encoding="utf-8") as f:
                    if result.stdout:
                        f.write(result.stdout)
                    if result.stderr:
                        if result.stdout:
                            f.write("\n--- stderr ---\n")
                        f.write(result.stderr)

            if result.returncode == 0 or attempt >= max_retries:
                break

            combined = (result.stdout or "") + "\n" + (result.stderr or "")
            if not self._is_keyring_cold_start(combined):
                break

            attempt += 1
            notice = (
                f"=== xtrabackup retry {attempt}/{max_retries} "
                f"(Fortanix KMIP cold-start detected; sleeping "
                f"{XTRABACKUP_KEYRING_RETRY_DELAY}s before retry) ==="
            )
            print(notice)
            if log_file:
                with open(log_file, "a", encoding="utf-8") as f:
                    f.write(f"\n{notice}\n")
                    f.write(f"Command: {' '.join(cmd)}\n")
                    f.write(f"Time: {datetime.now()}\n")
            time.sleep(XTRABACKUP_KEYRING_RETRY_DELAY)

        if check and result.returncode != 0:
            raise subprocess.CalledProcessError(
                result.returncode, cmd, output=result.stdout, stderr=result.stderr
            )
        return result

    @staticmethod
    def _is_keyring_cold_start(output: str) -> bool:
        """Whether xtrabackup output shows the transient Fortanix KMIP cold-start failure.

        Only this exact pair of messages is retried (XTRABACKUP_KEYRING_RETRY),
        so genuine xtrabackup failures are not hidden.
        """
        return "MY-013714" in output and "Encryption can't find master key" in output

    @staticmethod
    def _ptrace_launch(cmd: list[str]) -> list[str]:
        """``cmd`` started through _PTRACE_ANY_LAUNCHER on Linux, so gdb can attach without sudo."""
        if sys.platform.startswith("linux"):
            return [sys.executable, "-c", _PTRACE_ANY_LAUNCHER, *cmd]
        return cmd

    def _run_xtrabackup_live(self, cmd: list[str], log_file: str) -> subprocess.CompletedProcess:
        """Run xtrabackup with its output appended to ``log_file`` as it is written.

        Returns a CompletedProcess whose ``stdout`` is what this run wrote to
        the log (``stderr`` is merged into it), like the captured output of
        the non-live path. After XTRABACKUP_TIMEOUT seconds, saves stack
        traces (:meth:`_dump_hang_stacks`), kills xtrabackup and fails the test.
        """
        start = os.path.getsize(log_file) if os.path.exists(log_file) else 0
        launch = self._ptrace_launch(cmd)
        timeout = None if (USE_RR or XTRABACKUP_TIMEOUT <= 0) else XTRABACKUP_TIMEOUT
        with open(log_file, "a", encoding="utf-8") as f:
            proc = subprocess.Popen(launch, stdout=f, stderr=subprocess.STDOUT)
            try:
                proc.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                print(f"ERR: xtrabackup (pid {proc.pid}) still running after {timeout}s, taking stack traces")
                stack_file = self._dump_hang_stacks(proc.pid, log_file)
                proc.kill()
                proc.wait()
                f.write(f"\n=== Killed by the test: still running after {timeout}s "
                        f"(XTRABACKUP_TIMEOUT). Stack traces: {stack_file} ===\n")
                f.flush()
                pytest.fail(
                    f"ERR: xtrabackup did not finish within {timeout}s (XTRABACKUP_TIMEOUT) and was killed.\n"
                    f"  Stack traces: {stack_file}\n  Log: {log_file}"
                )
        with open(log_file, "rb") as f:
            f.seek(start)
            out = f.read().decode("utf-8", errors="replace")
        return subprocess.CompletedProcess(cmd, proc.returncode, out, "")

    def _dump_hang_stacks(self, pid: int, log_file: str) -> str:
        """Write two gdb stack traces of ``pid``, HANG_STACK_INTERVAL seconds apart, to ``<log_file>_stacks.txt``."""
        stack_file = f"{log_file}_stacks.txt"
        gdb = shutil.which("gdb")
        with open(stack_file, "w", encoding="utf-8") as out:
            if not gdb:
                out.write("gdb is not installed: no stack traces\n")
                return stack_file
            for n in (1, 2):
                text, how = self._gdb_backtrace(gdb, pid)
                out.write(f"=== Stack trace {n} of pid {pid} at {datetime.now()} ({how}) ===\n{text}\n")
                out.flush()
                if how == "failed":
                    break
                if n == 1:
                    time.sleep(HANG_STACK_INTERVAL)
        print(f"..Stack traces saved: {stack_file}")
        return stack_file

    @staticmethod
    def _gdb_backtrace(gdb: str, pid: int) -> tuple[str, str]:
        """``thread apply all bt`` of ``pid``: plain gdb first, then ``sudo -n gdb``.

        ``sudo -n`` never prompts: it works where passwordless sudo exists
        and fails at once elsewhere. Returns (output, how); how is "failed"
        with the reasons as output if no attempt produced a stack.
        """
        base = [gdb, "-p", str(pid), "-batch", "-ex", "thread apply all bt"]
        attempts = [([], "gdb")]
        if shutil.which("sudo"):
            attempts.append((["sudo", "-n"], "sudo -n gdb"))
        reasons = []
        for prefix, how in attempts:
            try:
                r = subprocess.run(prefix + base, capture_output=True, text=True, timeout=180, check=False)
            except subprocess.TimeoutExpired:
                reasons.append(f"{how}: timed out after 180s")
                continue
            text = (r.stdout or "") + (r.stderr or "")
            # gdb exits 0 even when it cannot attach ("ptrace: Operation not permitted").
            if re.search(r"^Thread \d+ ", text, re.MULTILINE):
                return text, how
            reasons.append(f"{how}: exit code {r.returncode}: {text.strip()[-500:]}")
        return "\n".join(reasons), "failed"

    def start_server(self):
        """Start MySQL primary server (thin delegator to ``self.primary.start``)."""
        self.primary.start()

    def stop_server(self, timeout: int = MYSQL_SHUTDOWN_TIMEOUT):
        """Stop MySQL primary server (thin delegator to ``self.primary.stop``)."""
        self.primary.stop(timeout=timeout)

    def run_mysql_query(
        self,
        query: str,
        database: str = "",
        check: bool = True,
        capture: bool = False,
    ) -> str | None:
        """Run a MySQL query on the primary via the ``mysql`` CLI client."""
        return self.primary.mysql(
            query,
            database=database,
            capture=capture,
            check=check,
            user=self.backup_user,
        )

    # ------------------------------------------------------------------
    # Replica factory + replication primitives
    # ------------------------------------------------------------------

    def _replica_paths(self, name: str) -> tuple[str, str, str]:
        """Return (datadir, socket_path, error_log) for a replica named ``name``.

        The replica's paths are derived from the primary's ``datadir`` /
        ``socket_path`` by appending ``_<name>`` / ``_<name>.sock`` so multiple
        replicas can coexist with the primary inside :data:`TEST_BASE_DIR`.
        """
        primary_datadir = self.primary.datadir
        primary_socket = self.primary.socket_path
        datadir = f"{primary_datadir}_{name}"
        socket_base, socket_ext = os.path.splitext(primary_socket)
        if not socket_ext:
            socket_ext = ".sock"
        socket_path = f"{socket_base}_{name}{socket_ext}"
        error_log = os.path.join(self.logdir, f"{name}.err")
        return datadir, socket_path, error_log

    def create_replica(
        self,
        name: str,
        server_id: int,
        port: int,
        mysqld_options: str = "",
        keyring_src: str | None = None,
        tmpdir: str | None = None,
    ) -> MySQLServer:
        """Create and register a new :class:`MySQLServer` replica.

        The replica shares the primary's ``basedir`` (``MYSQLDIR``) and only
        owns a distinct ``datadir`` / ``socket`` / ``port`` / ``server_id``.

        When ``keyring_src`` is provided and exists, the keyring file is copied
        into the replica's ``datadir`` and ``--keyring_file_data=`` in
        ``mysqld_options`` is rewritten to point at the per-replica copy.
        """
        datadir, socket_path, error_log = self._replica_paths(name)
        replica = MySQLServer(
            name=name,
            datadir=datadir,
            socket_path=socket_path,
            port=port,
            basedir=self.mysqldir,
            error_log=error_log,
            logdir=self.logdir,
            server_id=server_id,
            mysqld_options=mysqld_options,
            use_rr=USE_RR,
            start_timeout=MYSQL_START_TIMEOUT,
            report_host="127.0.0.1",
            tmpdir=tmpdir,
        )
        if keyring_src and os.path.exists(keyring_src):
            os.makedirs(datadir, exist_ok=True)
            dst = os.path.join(datadir, os.path.basename(keyring_src))
            shutil.copy(keyring_src, dst)
            replica.rewrite_option(r"--keyring_file_data=\S+", f"--keyring_file_data={dst}")
        self.replicas.append(replica)
        return replica

    def prepare_full_backup(self, prepare_params: str, log_date: str) -> None:
        """Run ``xtrabackup --prepare`` on ``<backup_dir>/full``."""
        print("=>Preparing full backup")
        target = os.path.join(self.backup_dir, "full")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--prepare",
            f"--target-dir={target}",
        ] + self._prepare_args_for_pxb_version(prepare_params)
        log_file = os.path.join(self.logdir, f"prepare_full_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: xtrabackup --prepare failed. Please check the log at: {log_file}")
        print(f"..Prepared full backup at: {target}")

    def restore_backup_to(
        self,
        target_datadir: str,
        restore_params: str,
        log_date: str,
    ) -> None:
        """Run ``xtrabackup --copy-back`` from ``<backup_dir>/full`` into ``target_datadir``."""
        print(f"=>Restoring full backup to {target_datadir}")
        if os.path.exists(target_datadir):
            shutil.rmtree(target_datadir)
        os.makedirs(target_datadir, exist_ok=True)
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--copy-back",
            f"--target-dir={os.path.join(self.backup_dir, 'full')}",
            f"--datadir={target_datadir}",
        ] + restore_params.split()
        log_file = os.path.join(self.logdir, f"restore_backup_{os.path.basename(target_datadir)}_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: xtrabackup --copy-back failed. Please check the log at: {log_file}")
        print(f"..Restored datadir at: {target_datadir}")

    def take_backup_from(
        self,
        source: MySQLServer,
        extra_args: list[str] | None = None,
        log_date: str | None = None,
    ) -> None:
        """Take a full backup from ``source`` (any :class:`MySQLServer`) into ``<backup_dir>/full``.

        This is the multi-server counterpart of :meth:`take_full_backup`, used
        for replica chaining (backup from replica1 → restore into replica2).
        """
        if log_date is None:
            log_date = datetime.now().strftime("%Y%m%d_%H%M%S")
        full_target = os.path.join(self.backup_dir, "full")
        if os.path.exists(full_target):
            shutil.rmtree(full_target)
        os.makedirs(self.backup_dir, exist_ok=True)

        print(f"=>Taking full backup from '{source.name}'")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--user=root",
            "--password=",
            "--backup",
            f"--target-dir={full_target}",
            f"-S{source.socket_path}",
            f"--datadir={source.datadir}",
        ] + self.backup_params.split() + ["--register-redo-log-consumer"]
        if extra_args:
            cmd += list(extra_args)
        log_file = os.path.join(self.logdir, f"full_backup_from_{source.name}_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(
                f"ERR: Full backup from '{source.name}' failed. "
                f"Please check the log at: {log_file}"
            )
        print(f"..Full backup from '{source.name}' successfully created at: {full_target}")

    def configure_replication(
        self,
        replica: MySQLServer,
        master: MySQLServer,
        slave_info: bool = False,
    ) -> None:
        """Wire up ``replica`` to replicate from ``master`` using backup metadata.

        When ``slave_info`` is False, the restored backup's
        ``xtrabackup_binlog_info`` (master bin-log coordinates) is used.  When
        True, ``xtrabackup_slave_info`` (a prebuilt ``CHANGE MASTER TO`` or
        ``CHANGE REPLICATION SOURCE TO`` statement) is used, as produced by
        ``xtrabackup --slave-info``.

        The function dispatches ``RESET MASTER|BINARY LOGS AND GTIDS`` and
        ``RESET REPLICA|SLAVE`` as appropriate for the current server major
        version so it works on 5.7 as well as 8.0 / 8.4+.
        """
        version_normalized = self.server_version_normalized or 0
        use_replica_keyword = version_normalized >= 80400
        use_slave_keyword = version_normalized < 80400

        # RESET MASTER / BINARY LOGS AND GTIDS on the replica.
        if version_normalized >= 80400:
            replica.mysql("RESET BINARY LOGS AND GTIDS;")
        else:
            replica.mysql("RESET MASTER;")

        # RESET REPLICA / RESET SLAVE on the replica.
        if use_replica_keyword:
            replica.mysql("RESET REPLICA ALL;")
        else:
            replica.mysql("RESET SLAVE ALL;")

        # Detect GTID mode from master's mysqld_options (set by the test).
        master_options = getattr(master, "mysqld_options", "") or ""
        gtid_enabled = "gtid-mode=ON" in master_options or "gtid_mode=ON" in master_options

        # xtrabackup_binlog_info is always present and is the authoritative
        # source for the GTID set captured at backup time (field 3).
        binlog_info_file = os.path.join(self.backup_dir, "full", "xtrabackup_binlog_info")
        binlog_parts: list = []
        if os.path.exists(binlog_info_file):
            with open(binlog_info_file, "r") as f:
                binlog_parts = f.read().split()

        if gtid_enabled:
            # GTID-based replication: use AUTO_POSITION=1 + restored gtid_purged
            # so already-applied transactions are skipped automatically.
            if len(binlog_parts) < 3:
                pytest.fail(
                    f"ERR: xtrabackup_binlog_info missing GTID set (expected 3 fields, "
                    f"got {len(binlog_parts)}): {binlog_parts!r}"
                )
            gtid_executed_at_backup = binlog_parts[2]
            replica.mysql(f"SET GLOBAL gtid_purged='{gtid_executed_at_backup}';")
            if use_replica_keyword:
                stmt = (
                    f"CHANGE REPLICATION SOURCE TO SOURCE_HOST='127.0.0.1', "
                    f"SOURCE_PORT={master.port}, SOURCE_USER='root', "
                    f"SOURCE_PASSWORD='', SOURCE_AUTO_POSITION=1;"
                )
            else:
                stmt = (
                    f"CHANGE MASTER TO MASTER_HOST='127.0.0.1', "
                    f"MASTER_PORT={master.port}, MASTER_USER='root', "
                    f"MASTER_PASSWORD='', MASTER_AUTO_POSITION=1;"
                )
            replica.mysql(stmt)
        elif slave_info:
            # Non-GTID + slave_info=True: parse xtrabackup_slave_info, which
            # contains a CHANGE MASTER TO / CHANGE REPLICATION SOURCE TO
            # statement with binlog file/pos.
            slave_info_file = os.path.join(self.backup_dir, "full", "xtrabackup_slave_info")
            if not os.path.exists(slave_info_file):
                pytest.fail(
                    f"ERR: xtrabackup_slave_info not found in backup dir: {slave_info_file}"
                )
            with open(slave_info_file, "r") as f:
                change_master_stmt = f.read().strip().rstrip(";")
            change_master_stmt = change_master_stmt.replace(
                "CHANGE MASTER TO",
                "CHANGE MASTER TO MASTER_HOST='127.0.0.1', "
                f"MASTER_PORT={master.port}, MASTER_USER='root', "
                "MASTER_PASSWORD='',",
                1,
            )
            change_master_stmt = change_master_stmt.replace(
                "CHANGE REPLICATION SOURCE TO",
                "CHANGE REPLICATION SOURCE TO SOURCE_HOST='127.0.0.1', "
                f"SOURCE_PORT={master.port}, SOURCE_USER='root', "
                "SOURCE_PASSWORD='',",
                1,
            )
            replica.mysql(change_master_stmt + ";")
        else:
            # Non-GTID + slave_info=False: use xtrabackup_binlog_info file/pos.
            if len(binlog_parts) < 2:
                pytest.fail(
                    f"ERR: Unexpected xtrabackup_binlog_info contents: {binlog_parts!r}"
                )
            binlog_file, binlog_pos = binlog_parts[0], binlog_parts[1]
            if use_replica_keyword:
                stmt = (
                    f"CHANGE REPLICATION SOURCE TO SOURCE_HOST='127.0.0.1', "
                    f"SOURCE_PORT={master.port}, SOURCE_USER='root', "
                    f"SOURCE_PASSWORD='', SOURCE_LOG_FILE='{binlog_file}', "
                    f"SOURCE_LOG_POS={binlog_pos};"
                )
            else:
                stmt = (
                    f"CHANGE MASTER TO MASTER_HOST='127.0.0.1', "
                    f"MASTER_PORT={master.port}, MASTER_USER='root', "
                    f"MASTER_PASSWORD='', MASTER_LOG_FILE='{binlog_file}', "
                    f"MASTER_LOG_POS={binlog_pos};"
                )
            replica.mysql(stmt)

        # START REPLICA / START SLAVE
        if use_replica_keyword:
            replica.mysql("START REPLICA;")
        else:
            replica.mysql("START SLAVE;")

        # Give the IO/SQL threads a moment to come up, then verify.
        time.sleep(2)

        if use_slave_keyword:
            status_query = "SHOW SLAVE STATUS"
            io_key = "Slave_IO_Running"
            sql_key = "Slave_SQL_Running"
        else:
            status_query = "SHOW REPLICA STATUS"
            io_key = "Replica_IO_Running"
            sql_key = "Replica_SQL_Running"

        status_output = replica.mysql(status_query, capture=True, vertical=True) or ""
        io_ok = any(
            line.strip().startswith(f"{io_key}:") and line.strip().endswith("Yes")
            for line in status_output.splitlines()
        )
        sql_ok = any(
            line.strip().startswith(f"{sql_key}:") and line.strip().endswith("Yes")
            for line in status_output.splitlines()
        )
        if not (io_ok and sql_ok):
            pytest.fail(
                f"ERR: Replication IO/SQL threads not running on '{replica.name}'.\n"
                f"{status_output}"
            )
        print(f"..Replication started on '{replica.name}' from '{master.name}'")

    def initialize_db(self, rocksdb: bool = False):
        """Initialize and start MySQL database. When rocksdb=True, also set up RocksDB engine and test_rocksdb database."""
        os.makedirs(self.logdir, exist_ok=True)
        self.primary.stop()
        self.primary.initialize_datadir()
        self.primary.start()

        # Load MyRocks SQL only when RocksDB is needed; loading it unconditionally
        # installs ha_rocksdb.so which causes xtrabackup to attempt RocksDB
        # checkpoint creation even when no RocksDB data exists.
        myrocks_sql = os.path.join(self.qascripts, "MyRocks.sql")
        if rocksdb and os.path.isfile(myrocks_sql):
            subprocess.run(
                [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}"],
                stdin=open(myrocks_sql),
                capture_output=True,
                check=False,
            )

        # Drop and create test database
        subprocess.run(
            [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}", "-e", "CREATE DATABASE IF NOT EXISTS test"],
            check=True,
        )

        self.server_version, self.server_version_normalized = self.get_mysql_version()
        server_type = self.get_mysql_type()
        if server_type == "PS":
            print(f"Test is running against: {self.server_type}-{self.server_version}")
            if self.load_tool == "pstress":
                self.pstress_binary = "pstress-ps"
                if not os.path.exists(os.path.join(self.load_tool_dir, "pstress-ps")):
                    pytest.fail("pstress-ps not found. Please compile pstress with Percona Server!")
        elif server_type == "MS":
            print(f"Test is running against: {self.server_type}-{self.server_version}")
            if self.load_tool == "pstress":
                self.pstress_binary = "pstress-ms"
                if not os.path.exists(os.path.join(self.load_tool_dir, "pstress-ms")):
                    pytest.fail("pstress-ms not found. Please compile pstress with Percona Server!")

        # Create data using sysbench
        if self.load_tool == "sysbench" or rocksdb:
            if "keyring" not in self.mysqld_options:
                subprocess.run(
                    [
                        "sysbench", "/usr/share/sysbench/oltp_insert.lua",
                        f"--tables={self.num_tables}", f"--table-size={self.table_size}",
                        "--mysql-db=test", "--mysql-user=root", "--threads=100",
                        "--db-driver=mysql", f"--mysql-socket={self.socket_path}",
                        f"--rand-type={self.random_type}", "prepare",
                    ],
                    stdout=open(os.path.join(self.logdir, "sysbench_prepare.log"), "w"),
                    stderr=subprocess.STDOUT,
                    check=True,
                )

                if rocksdb:
                    print("Installing rocksdb storage engine")
                    subprocess.run(
                        [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}"],
                        stdin=open(myrocks_sql) if os.path.isfile(myrocks_sql) else subprocess.DEVNULL,
                        capture_output=True, check=False,
                    )
                    print("Creating rocksdb data in database")
                    subprocess.run(
                        [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}", "-e",
                         "CREATE DATABASE IF NOT EXISTS test_rocksdb;"],
                        check=False,
                    )
                    subprocess.run(
                        [
                            "sysbench", "/usr/share/sysbench/oltp_insert.lua",
                            f"--tables={self.num_tables}", f"--table-size={self.table_size}",
                            "--mysql-db=test_rocksdb", "--mysql-user=root", "--threads=100",
                            "--db-driver=mysql", "--mysql-storage-engine=ROCKSDB",
                            f"--mysql-socket={self.socket_path}", f"--rand-type={self.random_type}", "prepare",
                        ],
                        stdout=open(os.path.join(self.logdir, "sysbench_rocksdb_prepare.log"), "w"),
                        stderr=subprocess.STDOUT,
                        check=True,
                    )
            else:
                # Encryption enabled - create encrypted tables
                print("Creating encrypted tables in innodb")
                result = subprocess.run(
                    [
                        "sysbench", "/usr/share/sysbench/oltp_insert.lua",
                        f"--tables={self.num_tables}", f"--table-size={self.table_size}",
                        "--mysql-db=test", "--mysql-user=root", "--threads=100",
                        "--db-driver=mysql", f"--mysql-socket={self.socket_path}",
                        '--mysql-table-options=Encryption=\'Y\'',
                        f"--rand-type={self.random_type}", "prepare",
                    ],
                    capture_output=True, check=False,
                )
                if result.returncode != 0:
                    for i in range(1, self.num_tables + 1):
                        print(f"Creating the table sbtest{i}...")
                        subprocess.run(
                            [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}", "-e",
                             f"CREATE TABLE test.sbtest{i} (id int(11) NOT NULL AUTO_INCREMENT, k int(11) NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k)) ENGINE=InnoDB DEFAULT CHARSET=latin1 ENCRYPTION='Y';"],
                            check=True,
                        )
                    print("Adding data in tables...")
                    subprocess.run(
                        [
                            "sysbench", "/usr/share/sysbench/oltp_insert.lua",
                            f"--tables={self.num_tables}", "--mysql-db=test", "--mysql-user=root",
                            "--threads=50", "--db-driver=mysql", f"--mysql-socket={self.socket_path}",
                            "--time=30", f"--rand-type={self.random_type}", "run",
                        ],
                        capture_output=True, check=False,
                    )

    def run_load(self, tool_options: str, database: str = "test", engine: str | None = None, time_sec: int | None = None):
        """Run a load using pstress/sysbench.

        Args:
            tool_options: pstress command-line options (ignored for sysbench).
            database: database name for sysbench (default "test").
            engine: if set, passes --mysql-storage-engine to sysbench (e.g. "ROCKSDB").
            time_sec: sysbench --time value; defaults to self.seconds.
        """
        if self.load_tool == "pstress":
            print(f"Run pstress with options: {tool_options}")
            cmd = [os.path.join(self.load_tool_dir, self.pstress_binary)] + tool_options.split()
            if self.lock_ddl == "reduced":
                cmd.extend(["--rotate-master-key", "0"])
            cmd.extend(
                [
                    f"--logdir={self.logdir}/pstress",
                    "--no-temp-tables",
                    f"--socket={self.socket_path}",
                ]
            )
            log_file = os.path.join(self.logdir, "pstress/pstress.log")
            self.run_command(cmd, check=False, background=True, log_file=log_file)
            time.sleep(2)
        else:
            run_time = time_sec if time_sec is not None else self.seconds
            print(f"Run sysbench on database={database} time={run_time}")
            cmd = [
                "sysbench", "/usr/share/sysbench/oltp_insert.lua",
                f"--tables={self.num_tables}",
                f"--mysql-db={database}",
                "--mysql-user=root",
                "--threads=50",
                "--db-driver=mysql",
                f"--mysql-socket={self.socket_path}",
                f"--time={run_time}",
                f"--rand-type={self.random_type}",
                "run",
            ]
            if engine:
                cmd.insert(-1, f"--mysql-storage-engine={engine}")
            log_file = os.path.join(self.logdir, f"sysbench_{database}.log")
            self.run_command(cmd, check=False, background=True, log_file=log_file)

    def is_load_running(self) -> bool:
        """Check if load tool is running (ignoring zombie/defunct entries).

        Background loads launched via run_command(background=True) are not
        waited on, so when they self-terminate they linger as zombies under
        the pytest parent. psutil still reports their preserved /proc/<pid>/comm
        name, which would make a naive name-only check spin forever.
        """
        for proc in psutil.process_iter(["pid", "name", "status"]):
            try:
                if (proc.info["status"] != psutil.STATUS_ZOMBIE
                        and self.load_tool in proc.info["name"].lower()):
                    return True
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass
        return False

    @staticmethod
    def _cloud_log(step: str, backup_log: str) -> str:
        """Log path for one cloud step of the backup logged in ``backup_log``.

        Prefixes the step to the backup log's file name, which gives the bash
        script's names: ``full_backup_<ts>_log`` -> ``upload_full_backup_<ts>_log``,
        ``download_full_backup_<ts>_log``, ``download_stream_...``, ``delete_...``.
        """
        return os.path.join(os.path.dirname(backup_log), f"{step}_{os.path.basename(backup_log)}")

    def _cloud_upload(
        self, xb_cmd: list[str], cloud_params: str, name: str, label: str, backup_log: str, upload_log: str
    ) -> None:
        """Stream an xtrabackup backup into ``xbcloud put`` as ``name``.

        xtrabackup writes to ``backup_log`` and ``xbcloud put`` to
        ``upload_log``. Both exit codes are checked: in a pipe, a failed
        xtrabackup can otherwise hide behind a successful ``xbcloud put``.
        """
        xbcloud = os.path.join(self.xtrabackup_dir, "xbcloud")
        with open(backup_log, "w") as blog, open(upload_log, "w") as ulog:
            xb = subprocess.Popen(xb_cmd, stdout=subprocess.PIPE, stderr=blog)
            put = subprocess.Popen([xbcloud, "put"] + cloud_params.split() + [name],
                                   stdin=xb.stdout, stdout=ulog, stderr=ulog)
            xb.stdout.close()
            put.wait()
            xb.wait()
        # Report both sides: when xbcloud put fails first, xtrabackup then
        # fails on the closed pipe, and its log alone would hide the cause.
        failed = []
        if xb.returncode != 0:
            failed.append(f"xtrabackup exit code {xb.returncode}, log: {backup_log}")
        if put.returncode != 0:
            failed.append(f"xbcloud put exit code {put.returncode}, log: {upload_log}")
        if failed:
            pytest.fail(f"ERR: Backup and upload of {label} failed:\n  " + "\n  ".join(failed))
        print(f"..{label[:1].upper() + label[1:]} was successfully created and uploaded to the cloud as {name}.\n"
              f"  Logs available at: {backup_log} and {upload_log}")

    def _cloud_download(
        self, cloud_params: str, name: str, target_dir: str, label: str, download_log: str, stream_log: str
    ) -> None:
        """Download ``name`` with ``xbcloud get`` and extract it into ``target_dir`` with ``xbstream -x``."""
        print(f"=>Downloading {label}")
        xbcloud = os.path.join(self.xtrabackup_dir, "xbcloud")
        xbstream = os.path.join(self.xtrabackup_dir, "xbstream")
        with open(download_log, "w") as dlog, open(stream_log, "w") as slog:
            get = subprocess.Popen([xbcloud, "get"] + cloud_params.split() + [name],
                                   stdout=subprocess.PIPE, stderr=dlog)
            xbs = subprocess.Popen([xbstream, "-xv", "-C", target_dir], stdin=get.stdout, stdout=slog, stderr=slog)
            get.stdout.close()
            xbs.wait()
            get.wait()
        failed = []
        if get.returncode != 0:
            failed.append(f"xbcloud get exit code {get.returncode}, log: {download_log}")
        if xbs.returncode != 0:
            failed.append(f"xbstream exit code {xbs.returncode}, log: {stream_log}")
        if failed:
            pytest.fail(f"ERR: Download of {label} failed:\n  " + "\n  ".join(failed))
        print(f"..{label[:1].upper() + label[1:]} was successfully downloaded at: {target_dir}\n"
              f"  Logs available at: {download_log} and {stream_log}")

    def _cloud_delete(
        self, cloud_params: str, name: str, label: str, delete_log: str, fail_on_error: bool = False
    ) -> None:
        """Delete ``name`` from the cloud.

        Like the bash script, a failure is reported as ERR only, unless
        ``fail_on_error`` (for tests where the delete is what is tested).
        """
        print(f"=>Deleting {label}")
        xbcloud = os.path.join(self.xtrabackup_dir, "xbcloud")
        with open(delete_log, "w") as log:
            result = subprocess.run([xbcloud, "delete"] + cloud_params.split() + [name],
                                    stdout=log, stderr=log, check=False)
        if result.returncode != 0:
            msg = f"ERR: Delete of {label} failed. Please check the log at: {delete_log}"
            if fail_on_error:
                pytest.fail(msg)
            print(msg)
        else:
            print(f"..{label[:1].upper() + label[1:]} was successfully deleted from the cloud.\n  Logs available at: {delete_log}")

    @staticmethod
    def _fifo_backup_args(backup_type: str) -> list[str]:
        """Extra xtrabackup --backup options for backup_type="fifo".

        ``--register-redo-log-consumer`` (as the normal backups use): the server
        then does not reuse a redo log file before xtrabackup has copied it.
        Without it, a slow stream (e.g. ``--compress=zstd --compress-zstd-level=19``
        under load) loses the race: "Unable to open './#innodb_redo/#ib_redoN'",
        "read_logfile() failed". FIFO needs PXB >= 8.0.33, which has the option.
        """
        return ["--register-redo-log-consumer"] if backup_type == "fifo" else []

    def _keep_unprepared_backup(self, total_inc: int) -> None:
        """Copy full and inc1..total_inc to <backup_dir>/unprepared (KEEP_BACKUPS=unprepared)."""
        keep_dir = os.path.join(self.backup_dir, "unprepared")
        print(f"=>Keeping a copy of the backups before prepare (KEEP_BACKUPS=unprepared): {keep_dir}")
        if os.path.exists(keep_dir):
            shutil.rmtree(keep_dir)
        for name in ["full"] + [f"inc{i}" for i in range(1, total_inc + 1)]:
            shutil.copytree(os.path.join(self.backup_dir, name), os.path.join(keep_dir, name), symlinks=True)
        print(f"..Copied {1 + total_inc} backup(s) to {keep_dir}")

    def _fifo_params(self) -> list[str]:
        """``--fifo-streams``/``--fifo-dir`` options, the same for xtrabackup, xbcloud and xbstream."""
        return [f"--fifo-streams={self.fifo_streams}", f"--fifo-dir={self.fifo_dir}"]

    def _reset_fifo_dir(self) -> None:
        """Empty ``fifo_dir`` so named pipes left by an earlier (failed) step are not reused."""
        if os.path.exists(self.fifo_dir):
            shutil.rmtree(self.fifo_dir)
        os.makedirs(self.fifo_dir)

    def _fifo_transfer_wait(
        self, label: str, first: tuple[str, subprocess.Popen, str], peer: tuple[str, subprocess.Popen, str]
    ) -> int | None:
        """Wait for a FIFO transfer: ``first`` (xbcloud) to exit, then its ``peer``.

        ``first`` and ``peer`` are ``(name, process, log_file)``. The whole
        transfer must end within FIFO_TRANSFER_TIMEOUT: if either process
        stalls with the pipes open (and the other then blocks on them), the
        test takes stack traces of the processes still running, kills and
        reaps both, and fails (:meth:`_abort_fifo_transfer`). After ``first``
        has exited, ``peer`` gets at most FIFO_WAIT_TIMEOUT more seconds;
        returns its exit code, or None if it was still running then (it is
        killed).
        """
        timeout = None if (USE_RR or FIFO_TRANSFER_TIMEOUT <= 0) else FIFO_TRANSFER_TIMEOUT
        deadline = None if timeout is None else time.monotonic() + timeout

        def remaining() -> float | None:
            return None if deadline is None else max(0.0, deadline - time.monotonic())

        try:
            first[1].wait(timeout=remaining())
        except subprocess.TimeoutExpired:
            self._abort_fifo_transfer(label, timeout, [first, peer])
        peer_wait = FIFO_WAIT_TIMEOUT if deadline is None else min(FIFO_WAIT_TIMEOUT, remaining())
        try:
            return peer[1].wait(timeout=peer_wait)
        except subprocess.TimeoutExpired:
            if deadline is not None and remaining() <= 0:
                self._abort_fifo_transfer(label, timeout, [first, peer])
            peer[1].kill()
            peer[1].wait()
            return None

    def _abort_fifo_transfer(self, label: str, timeout: int, procs: list[tuple[str, subprocess.Popen, str]]) -> None:
        """Stack traces of the processes still running, kill and reap all of ``procs``, fail the test."""
        running = [(name, proc, log) for name, proc, log in procs if proc.poll() is None]
        print(f"ERR: FIFO transfer of {label} still running after {timeout}s (FIFO_TRANSFER_TIMEOUT): "
              f"{', '.join(name for name, _, _ in running)}; taking stack traces")
        stacks = [self._dump_hang_stacks(proc.pid, log) for _, proc, log in running]
        for _, proc, _ in running:
            proc.kill()
        for name, proc, log in procs:
            proc.wait()
            if (name, proc, log) in running:
                with open(log, "a", encoding="utf-8") as f:
                    f.write(f"\n=== Killed by the test: FIFO transfer still running after {timeout}s "
                            f"(FIFO_TRANSFER_TIMEOUT) ===\n")
        pytest.fail(
            f"ERR: FIFO transfer of {label} did not finish within {timeout}s (FIFO_TRANSFER_TIMEOUT); "
            f"killed {', '.join(name for name, _, _ in running)}.\n  Stack traces: "
            + ", ".join(stacks) + "\n  Logs: " + ", ".join(log for _, _, log in procs)
        )

    def _wait_for_fifos(self, proc: subprocess.Popen) -> bool | None:
        """Wait until ``proc`` (xtrabackup --backup) has created its named pipes in ``fifo_dir``.

        xtrabackup creates the pipes only after it has connected to the server
        and initialized the keyring, which can take minutes with a remote KMIP
        server (Fortanix). ``xbcloud put`` waits only ``--fifo-timeout`` (60 s
        by default) for the pipes, so it is started once the first pipe
        exists; it then waits for the others itself. Returns False if
        ``proc`` exited first, and None if it created no pipe within
        FIFO_WAIT_TIMEOUT (then ``proc`` is killed), so a crash is not
        reported as a timeout.
        """
        deadline = time.monotonic() + FIFO_WAIT_TIMEOUT
        while time.monotonic() < deadline:
            try:
                if any(stat.S_ISFIFO(entry.stat().st_mode) for entry in os.scandir(self.fifo_dir)):
                    return True
            except OSError:
                pass
            if proc.poll() is not None:
                return False
            time.sleep(0.2)
        proc.kill()
        proc.wait()
        return None

    @staticmethod
    def _log_contains(log_file: str, text: str, start: int = 0) -> bool:
        """Whether ``text`` is in ``log_file`` from byte offset ``start`` on (e.g. only the last attempt)."""
        try:
            with open(log_file, "rb") as f:
                f.seek(start)
                return text in f.read().decode("utf-8", errors="replace")
        except OSError:
            return False

    def _fifo_upload(
        self, xb_cmd: list[str], cloud_params: str, name: str, label: str, backup_log: str, upload_log: str
    ) -> None:
        """Back up through the xbstream FIFO data sink and upload it with ``xbcloud put`` as ``name``.

        FIFO counterpart of :meth:`_cloud_upload`: instead of a pipe, xtrabackup
        writes the stream to ``fifo_streams`` named pipes in ``fifo_dir`` and
        ``xbcloud put`` reads them in parallel. xtrabackup is started first, in
        the background, and ``xbcloud put`` once xtrabackup has created the
        pipes (see :meth:`_wait_for_fifos`). Both exit codes are checked, and
        an "Upload failed" message in the xbcloud log also fails. Like
        run_command(), a backup that fails on the transient Fortanix KMIP
        cold start is retried (XTRABACKUP_KEYRING_RETRY times, after deleting
        any partial upload); the logs keep every attempt.
        """
        xbcloud = os.path.join(self.xtrabackup_dir, "xbcloud")
        backup_cmd = xb_cmd + self._fifo_params()
        put_cmd = [xbcloud, "put"] + cloud_params.split() + self._fifo_params() + [name]
        attempt = 0
        while True:
            self._reset_fifo_dir()
            # The first attempt starts both logs; retries append to them.
            mode = "w" if attempt == 0 else "a"
            # Where this attempt's output starts in each log: earlier attempts
            # stay in the logs for diagnosis, but only this one is checked.
            start = os.path.getsize(backup_log) if attempt and os.path.exists(backup_log) else 0
            upload_start = os.path.getsize(upload_log) if attempt and os.path.exists(upload_log) else 0
            with open(backup_log, mode) as blog, open(upload_log, mode) as ulog:
                blog.write(f"Command: {' '.join(backup_cmd)}\nTime: {datetime.now()}\n")
                ulog.write(f"Command: {' '.join(put_cmd)}\nTime: {datetime.now()}\n")
                blog.flush()
                ulog.flush()
                xb = subprocess.Popen(self._ptrace_launch(backup_cmd), stdout=blog, stderr=subprocess.STDOUT)
                put = None
                fifos = self._wait_for_fifos(xb)
                if fifos:
                    put = subprocess.Popen(self._ptrace_launch(put_cmd), stdout=ulog, stderr=subprocess.STDOUT)
                    xb_rc = self._fifo_transfer_wait(
                        label, ("xbcloud put", put, upload_log), ("xtrabackup", xb, backup_log),
                    )
                else:
                    ulog.write("Not started: xtrabackup created no named pipe (see the backup log)\n")
                    xb_rc = xb.returncode
            # Same retry as run_command(): xtrabackup failed on the transient
            # Fortanix KMIP cold start (MY-013714 + "Encryption can't find master key").
            if xb_rc in (0, None) or attempt >= XTRABACKUP_KEYRING_RETRY:
                break
            with open(backup_log, "rb") as f:
                f.seek(start)
                if not self._is_keyring_cold_start(f.read().decode("utf-8", errors="replace")):
                    break
            attempt += 1
            notice = (f"=== FIFO backup retry {attempt}/{XTRABACKUP_KEYRING_RETRY} (Fortanix KMIP cold-start "
                      f"detected; sleeping {XTRABACKUP_KEYRING_RETRY_DELAY}s before retry) ===")
            print(notice)
            with open(backup_log, "a") as blog, open(upload_log, "a") as ulog:
                blog.write(f"\n{notice}\n")
                ulog.write(f"\n{notice}\n")
                if put is not None:
                    # Drop what the failed attempt uploaded: xbcloud put does not
                    # overwrite an existing backup of the same name.
                    ulog.write(f"Deleting the partial upload of {name} before the retry\n")
                    ulog.flush()
                    subprocess.run([xbcloud, "delete"] + cloud_params.split() + [name],
                                   stdout=ulog, stderr=subprocess.STDOUT, check=False)
            time.sleep(XTRABACKUP_KEYRING_RETRY_DELAY)
        failed = []
        if put is None:
            if fifos is None:
                how = f"killed after {FIFO_WAIT_TIMEOUT}s"
            elif xb_rc is not None and xb_rc < 0:
                try:
                    how = f"killed by {signal.Signals(-xb_rc).name}, exit code {xb_rc}"
                except ValueError:
                    how = f"killed by signal {-xb_rc}, exit code {xb_rc}"
            else:
                how = f"exit code {xb_rc}"
            failed.append(f"xtrabackup created no named pipe in {self.fifo_dir} ({how}), "
                          f"xbcloud put was not started, log: {backup_log}")
        elif xb_rc is None:
            failed.append(f"xtrabackup still running {FIFO_WAIT_TIMEOUT}s after xbcloud put exited (killed), log: {backup_log}")
        elif xb_rc != 0:
            failed.append(f"xtrabackup exit code {xb_rc}, log: {backup_log}")
        if put is not None and put.returncode != 0:
            failed.append(f"xbcloud put exit code {put.returncode}, log: {upload_log}")
        elif put is not None and self._log_contains(upload_log, "Upload failed", start=upload_start):
            failed.append(f"xbcloud put reported 'Upload failed', log: {upload_log}")
        if failed:
            pytest.fail(f"ERR: FIFO backup and upload of {label} failed:\n  " + "\n  ".join(failed))
        print(f"..{label[:1].upper() + label[1:]} was successfully created and uploaded through "
              f"{self.fifo_streams} FIFO streams as {name}.\n"
              f"  Logs available at: {backup_log} and {upload_log}")

    def _fifo_download(
        self, cloud_params: str, name: str, target_dir: str, label: str, download_log: str, stream_log: str
    ) -> None:
        """Download ``name`` with ``xbcloud get`` through FIFO streams and extract it into ``target_dir``.

        FIFO counterpart of :meth:`_cloud_download`. As in the bash script,
        ``xbstream -x`` is started first, in the background, reading the
        named pipes that ``xbcloud get`` writes.
        """
        print(f"=>Downloading {label} through {self.fifo_streams} FIFO streams")
        self._reset_fifo_dir()
        os.makedirs(target_dir, exist_ok=True)
        xbcloud = os.path.join(self.xtrabackup_dir, "xbcloud")
        xbstream = os.path.join(self.xtrabackup_dir, "xbstream")
        xbs_cmd = [xbstream, "-xv", "-C", target_dir] + self._fifo_params() + [f"--parallel={FIFO_PARALLEL}"]
        get_cmd = [xbcloud, "get"] + cloud_params.split() + self._fifo_params() + [name]
        with open(download_log, "w") as dlog, open(stream_log, "w") as slog:
            dlog.write(f"Command: {' '.join(get_cmd)}\nTime: {datetime.now()}\n")
            slog.write(f"Command: {' '.join(xbs_cmd)}\nTime: {datetime.now()}\n")
            dlog.flush()
            slog.flush()
            xbs = subprocess.Popen(self._ptrace_launch(xbs_cmd), stdout=slog, stderr=subprocess.STDOUT)
            get = subprocess.Popen(self._ptrace_launch(get_cmd), stdout=dlog, stderr=subprocess.STDOUT)
            xbs_rc = self._fifo_transfer_wait(
                label, ("xbcloud get", get, download_log), ("xbstream", xbs, stream_log),
            )
        failed = []
        if get.returncode != 0:
            failed.append(f"xbcloud get exit code {get.returncode}, log: {download_log}")
        elif self._log_contains(download_log, "Download failed"):
            failed.append(f"xbcloud get reported 'Download failed', log: {download_log}")
        if xbs_rc is None:
            failed.append(f"xbstream still running {FIFO_WAIT_TIMEOUT}s after xbcloud get exited (killed), log: {stream_log}")
        elif xbs_rc != 0:
            failed.append(f"xbstream exit code {xbs_rc}, log: {stream_log}")
        if failed:
            pytest.fail(f"ERR: FIFO download of {label} failed:\n  " + "\n  ".join(failed))
        print(f"..{label[:1].upper() + label[1:]} was successfully downloaded at: {target_dir}\n"
              f"  Logs available at: {download_log} and {stream_log}")

    def take_backup(
        self,
        backup_type: str = "",
        cloud_params: str = "",
        single_incremental: bool = False,
        databases: list[str] | None = None,
        cloud_name: str | None = None,
        upload_only: bool = False,
        log_file: str | None = None,
        full_only: bool = False,
    ):
        """Take incremental backup with full/inc/prepare/restore cycle.

        Args:
            backup_type: "" (normal), "stream", "tar", "cloud" or "fifo".
                "fifo" is "cloud" through the xbstream FIFO data sink:
                xtrabackup/xbcloud/xbstream exchange the stream through
                ``fifo_streams`` named pipes in ``fifo_dir`` instead of a pipe.
            cloud_params: xbcloud options (used when backup_type is "cloud" or "fifo").
            single_incremental: when True, take exactly one incremental then stop.
            databases: list of databases to verify (default ["test"]).
            cloud_name: remote name for the full cloud backup. Default
                ``full_<timestamp>``. Incremental objects keep their own names.
            upload_only: with ``backup_type="cloud"``, upload the full backup
                and return, leaving the remote objects in place. The normal
                cloud path downloads the backup, deletes the remote objects,
                then prepares and restores over the primary, which a test
                that must inspect those objects (or restore onto a replica)
                cannot use.
            log_file: log for the full backup. Default is a timestamped file
                under ``logdir``. Later steps in this method keep their own logs.
            full_only: take, prepare and restore the full backup only, with no
                incremental backups.
        """
        if upload_only and backup_type not in ("cloud", "fifo"):
            pytest.fail("upload_only requires backup_type='cloud' or 'fifo'")
        if full_only and single_incremental:
            pytest.fail("full_only and single_incremental cannot be used together")
        if upload_only and not cloud_name:
            pytest.fail("upload_only requires cloud_name")
        if databases is None:
            databases = ["test"]

        if os.path.exists(self.backup_dir):
            shutil.rmtree(self.backup_dir)
        os.makedirs(self.backup_dir)

        log_date = datetime.now().strftime("%Y%m%d_%H%M%S")
        # "fifo" uploads/downloads like "cloud", through named pipes.
        upload = self._fifo_upload if backup_type == "fifo" else self._cloud_upload
        download = self._fifo_download if backup_type == "fifo" else self._cloud_download

        # --- Full backup ---
        print("=>Taking full backup and uploading it" if backup_type in ("cloud", "fifo") else "=>Taking full backup")
        full_target = os.path.join(self.backup_dir, "full")
        if backup_type in ("stream", "cloud", "fifo"):
            os.makedirs(full_target, exist_ok=True)
            xb_cmd = self._xtrabackup_cmd_prefix() + [
                "--no-defaults", f"--user={self.backup_user}", "--password=",
                "--backup", f"--target-dir={full_target}_tmp",
                f"-S{self.socket_path}", f"--datadir={self.datadir}",
                "--stream=xbstream",
            ] + self.backup_params.split() + self._fifo_backup_args(backup_type)

            full_log = log_file or os.path.join(self.logdir, f"full_backup_{log_date}_log")
            if backup_type in ("cloud", "fifo"):
                full_cloud_name = cloud_name or f"full_{log_date}"
                upload(xb_cmd, cloud_params, full_cloud_name, "full backup", full_log,
                                   self._cloud_log("upload", full_log))
                if upload_only:
                    return
                download(cloud_params, full_cloud_name, full_target, "full backup",
                                     self._cloud_log("download", full_log),
                                     self._cloud_log("download_stream", full_log))
                self._decrypt_decompress(full_target, self.backup_params)
                self._cloud_delete(cloud_params, full_cloud_name, "full backup",
                                   self._cloud_log("delete", full_log))
            else:
                stream_file = os.path.join(full_target, "full_backup.xbstream")
                with open(stream_file, "wb") as sf, open(full_log, "w") as lf:
                    proc = subprocess.run(xb_cmd, stdout=sf, stderr=lf, check=False)
                if proc.returncode != 0:
                    pytest.fail(f"ERR: Full Backup (stream) failed. Please check the log at: {full_log}")
                self.process_backup("stream", self.backup_params, full_target)
        elif backup_type == "tar":
            os.makedirs(full_target, exist_ok=True)
            xb_cmd = self._xtrabackup_cmd_prefix() + [
                "--no-defaults", f"--user={self.backup_user}", "--password=",
                "--backup", f"--target-dir={full_target}_tmp",
                f"-S{self.socket_path}", f"--datadir={self.datadir}",
                "--stream=tar",
            ] + self.backup_params.split()
            tar_file = os.path.join(full_target, "full_backup.tar")
            log_file = log_file or os.path.join(self.logdir, f"full_backup_{log_date}_log")
            with open(tar_file, "wb") as tf, open(log_file, "w") as lf:
                proc = subprocess.run(xb_cmd, stdout=tf, stderr=lf, check=False)
            if proc.returncode != 0:
                pytest.fail(f"ERR: Full Backup (tar) failed. Please check the log at: {log_file}")
            self.process_backup("tar", self.backup_params, full_target)
        else:
            cmd = self._xtrabackup_cmd_prefix() + [
                "--no-defaults", f"--user={self.backup_user}", "--password=",
                "--backup", f"--target-dir={full_target}",
                f"-S{self.socket_path}", f"--datadir={self.datadir}",
            ] + self.backup_params.split() + ["--register-redo-log-consumer"]

            log_file = log_file or os.path.join(self.logdir, f"full_backup_{log_date}_log")
            result = self.run_command(cmd, check=False, log_file=log_file)
            if result.returncode != 0:
                pytest.fail(f"ERR: Full Backup failed. Please check the log at: {log_file}")
            else:
                print(f"..Full backup was successfully created at: {full_target}.\n  Logs available at: {log_file}")
            self.process_backup("", self.backup_params, full_target)

        time.sleep(1)

        # --- Incremental backups ---
        inc_num = 1
        if full_only:
            print("..Full backup only: no incremental backups")
        elif single_incremental:
            if backup_type in ("stream", "cloud", "fifo"):
                inc_target = os.path.join(self.backup_dir, "inc1")
                os.makedirs(inc_target, exist_ok=True)
                base_dir = full_target
                xb_cmd = self._xtrabackup_cmd_prefix() + [
                    "--no-defaults", f"--user={self.backup_user}", "--password=",
                    "--backup", f"--target-dir={inc_target}_tmp",
                    f"{self.xb_opt('incremental-basedir')}={base_dir}",
                    f"-S{self.socket_path}", f"--datadir={self.datadir}",
                    "--stream=xbstream",
                ] + self.backup_params.split() + self._fifo_backup_args(backup_type)

                log_file = os.path.join(self.logdir, f"inc1_backup_{log_date}_log")
                if backup_type in ("cloud", "fifo"):
                    inc_cloud_name = f"inc1_{log_date}"
                    print("=>Taking incremental backup: 1 and uploading it")
                    upload(xb_cmd, cloud_params, inc_cloud_name, "incremental backup 1", log_file,
                                       self._cloud_log("upload", log_file))
                    download(cloud_params, inc_cloud_name, inc_target, "incremental backup 1",
                                         self._cloud_log("download", log_file),
                                         self._cloud_log("download_stream", log_file))
                    self._decrypt_decompress(inc_target, self.backup_params)
                    self._cloud_delete(cloud_params, inc_cloud_name, "incremental backup 1",
                                       self._cloud_log("delete", log_file))
                else:
                    stream_file = os.path.join(inc_target, "inc_backup.xbstream")
                    with open(stream_file, "wb") as sf, open(log_file, "w") as lf:
                        proc = subprocess.run(xb_cmd, stdout=sf, stderr=lf, check=False)
                    if proc.returncode != 0:
                        pytest.fail(f"ERR: Incremental Backup (stream) failed. Please check the log at: {log_file}")
                    self.process_backup("stream", self.backup_params, inc_target)
            elif backup_type == "tar":
                pytest.fail("Incremental backup is not supported with tar streaming")
            else:
                print("=>Taking incremental backup: 1")
                base_dir = full_target
                inc_target = os.path.join(self.backup_dir, "inc1")
                cmd = self._xtrabackup_cmd_prefix() + [
                    "--no-defaults", f"--user={self.backup_user}", "--password=",
                    "--backup", f"--target-dir={inc_target}",
                    f"{self.xb_opt('incremental-basedir')}={base_dir}",
                    f"-S{self.socket_path}", f"--datadir={self.datadir}",
                ] + self.backup_params.split() + ["--register-redo-log-consumer"]

                log_file = os.path.join(self.logdir, f"inc1_backup_{log_date}_log")
                result = self.run_command(cmd, check=False, log_file=log_file)
                if result.returncode != 0:
                    with open(log_file, "r") as f:
                        log_content = f.read()
                    if "PXB will not be able to make a consistent backup" in log_content or "PXB will not be able to take a consistent backup" in log_content:
                        print("Retrying incremental backup with --lock-ddl option")
                        if os.path.exists(inc_target):
                            shutil.rmtree(inc_target)
                        cmd = self._xtrabackup_cmd_prefix() + [
                            "--no-defaults", f"--user={self.backup_user}", "--password=",
                            "--backup", f"--target-dir={inc_target}",
                            f"{self.xb_opt('incremental-basedir')}={base_dir}",
                            f"-S{self.socket_path}", f"--datadir={self.datadir}",
                        ] + self.backup_params.split() + [f"--lock-ddl={self.lock_ddl}", "--register-redo-log-consumer"]
                        result = self.run_command(cmd, check=False, log_file=log_file)
                        if result.returncode != 0:
                            pytest.fail(f"ERR: Incremental Backup failed. Please check the log at: {log_file}")
                    else:
                        pytest.fail(f"ERR: Incremental Backup failed. Please check the log at: {log_file}")
                else:
                    print(f"..Inc backup was successfully created at: {inc_target}.\n  Logs available at: {log_file}")
                self.process_backup("", self.backup_params, inc_target)
            inc_num = 2  # We took exactly one incremental (inc1)
        else:
            # At least one incremental, then more while the load runs. When the
            # full backup outlasts the load (slow FIFO upload/download, a KMIP
            # cold start), "while load running" alone would take none, and the
            # test would pass having prepared and restored the full backup only.
            while inc_num == 1 or self.is_load_running():
                if inc_num == 1 and not self.is_load_running():
                    print(f"..The {self.load_tool} load finished before the first incremental backup; "
                          "taking one incremental backup anyway")
                print(f"=>Taking incremental backup: {inc_num}")
                base_dir = full_target if inc_num == 1 else os.path.join(self.backup_dir, f"inc{inc_num - 1}")
                inc_target = os.path.join(self.backup_dir, f"inc{inc_num}")

                if backup_type in ("stream", "cloud", "fifo"):
                    os.makedirs(inc_target, exist_ok=True)
                    xb_cmd = self._xtrabackup_cmd_prefix() + [
                        "--no-defaults", f"--user={self.backup_user}", "--password=",
                        "--backup", f"--target-dir={inc_target}_tmp",
                        f"{self.xb_opt('incremental-basedir')}={base_dir}",
                        f"-S{self.socket_path}", f"--datadir={self.datadir}",
                        "--stream=xbstream",
                    ] + self.backup_params.split() + self._fifo_backup_args(backup_type)

                    log_file = os.path.join(self.logdir, f"inc{inc_num}_backup_{log_date}_log")
                    if backup_type in ("cloud", "fifo"):
                        inc_cloud_name = f"inc{inc_num}_{log_date}"
                        label = f"incremental backup {inc_num}"
                        upload(xb_cmd, cloud_params, inc_cloud_name, label, log_file,
                                           self._cloud_log("upload", log_file))
                        download(cloud_params, inc_cloud_name, inc_target, label,
                                             self._cloud_log("download", log_file),
                                             self._cloud_log("download_stream", log_file))
                        self._decrypt_decompress(inc_target, self.backup_params)
                        self._cloud_delete(cloud_params, inc_cloud_name, label,
                                           self._cloud_log("delete", log_file))
                    else:
                        stream_file = os.path.join(inc_target, "inc_backup.xbstream")
                        with open(stream_file, "wb") as sf, open(log_file, "w") as lf:
                            proc = subprocess.run(xb_cmd, stdout=sf, stderr=lf, check=False)
                        if proc.returncode != 0:
                            pytest.fail(f"ERR: Inc{inc_num} stream backup failed. Log: {log_file}")
                        self.process_backup("stream", self.backup_params, inc_target)
                else:
                    cmd = self._xtrabackup_cmd_prefix() + [
                        "--no-defaults", f"--user={self.backup_user}", "--password=",
                        "--backup", f"--target-dir={inc_target}",
                        f"{self.xb_opt('incremental-basedir')}={base_dir}",
                        f"-S{self.socket_path}", f"--datadir={self.datadir}",
                    ] + self.backup_params.split() + ["--register-redo-log-consumer"]

                    log_file = os.path.join(self.logdir, f"inc{inc_num}_backup_{log_date}_log")
                    result = self.run_command(cmd, check=False, log_file=log_file)

                    if result.returncode != 0:
                        with open(log_file, "r") as f:
                            log_content = f.read()
                        if "PXB will not be able to make a consistent backup" in log_content or "PXB will not be able to take a consistent backup" in log_content:
                            print("Retrying incremental backup with --lock-ddl option")
                            if os.path.exists(inc_target):
                                shutil.rmtree(inc_target)
                            cmd = self._xtrabackup_cmd_prefix() + [
                                "--no-defaults", f"--user={self.backup_user}", "--password=",
                                "--backup", f"--target-dir={inc_target}",
                                f"{self.xb_opt('incremental-basedir')}={base_dir}",
                                f"-S{self.socket_path}", f"--datadir={self.datadir}",
                            ] + self.backup_params.split() + [f"--lock-ddl={self.lock_ddl}", "--register-redo-log-consumer"]
                            result = self.run_command(cmd, check=False, log_file=log_file)
                            if result.returncode != 0:
                                pytest.fail(f"ERR: Incremental Backup failed. Please check the log at: {log_file}")
                        else:
                            pytest.fail(f"ERR: Incremental Backup failed. Please check the log at: {log_file}")
                    else:
                        print(f"..Inc backup was successfully created at: {inc_target}.\n  Logs available at: {log_file}")
                    self.process_backup("", self.backup_params, inc_target)

                inc_num += 1
                time.sleep(10)


        # --- Prepare backups ---
        total_inc = inc_num - 1
        if KEEP_UNPREPARED_BACKUP:
            self._keep_unprepared_backup(total_inc)
        print("=>Preparing full backup")
        # Only the last prepare of a chain may skip --apply-log-only; with no
        # incremental backups (full_only, or the load ended before the first
        # one) that is the full backup itself.
        apply_log_only = [self.xb_opt("apply-log-only")] if total_inc > 0 else []
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults", "--prepare", *apply_log_only,
            f"--target_dir={full_target}",
        ] + self._prepare_args_for_pxb_version(self.prepare_params)

        log_file = os.path.join(self.logdir, f"prepare_full_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: Prepare of full backup failed. Please check the log at: {log_file}")
        else:
            print(f"..Prepare of full backup was successful.\n  Logs available at: {log_file}")

        for i in range(1, total_inc + 1):
            print(f"=>Preparing incremental backup: {i}")
            if i == total_inc:
                cmd = self._xtrabackup_cmd_prefix() + [
                    "--no-defaults", "--prepare",
                    f"--target_dir={full_target}",
                    f"{self.xb_opt('incremental-dir')}={self.backup_dir}/inc{i}",
                ] + self._prepare_args_for_pxb_version(self.prepare_params)
            else:
                cmd = self._xtrabackup_cmd_prefix() + [
                    "--no-defaults", "--prepare", self.xb_opt("apply-log-only"),
                    f"--target_dir={full_target}",
                    f"{self.xb_opt('incremental-dir')}={self.backup_dir}/inc{i}",
                ] + self._prepare_args_for_pxb_version(self.prepare_params)

            log_file = os.path.join(self.logdir, f"prepare_inc{i}_backup_{log_date}_log")
            result = self.run_command(cmd, check=False, log_file=log_file)
            if result.returncode != 0:
                pytest.fail(f"ERR: Prepare of incremental backup failed. Please check the log at: {log_file}")
            else:
                print(f"..Prepare of incremental backup was successful.\n  Logs available at: {log_file}")

        # --- Collect data before restore ---
        # Let the background load and DDL threads finish before the baseline
        # is recorded; see _wait_for_writers(). Done after the prepares, so
        # they have had that time to finish on their own.
        self._wait_for_writers()

        # pt-table-checksum aborts when the server has any RocksDB table
        # (it needs binlog_format=STATEMENT), so use per-table verification
        # then, as well as when the tool is not installed.
        use_detailed_verify = (
            self.detailed_verify
            or "test_rocksdb" in databases
            or not shutil.which("pt-table-checksum")
            or self._server_has_rocksdb_tables()
        )
        if use_detailed_verify:
            print("Collecting table data before restore (detailed verify)")
            orig_data = self.collect_table_data(databases)
        else:
            print("Collecting existing table count")
            self._pt_table_checksum_counts("file1")

        time.sleep(2)

        # --- Stop server and move data directory ---
        print("Stopping mysql server and moving data directory")
        self.primary.stop(timeout=MYSQL_SHUTDOWN_TIMEOUT)

        data_orig = os.path.join(self.backup_dir, f"data_orig_{datetime.now().strftime('%Y%m%d_%H%M%S')}")
        if os.path.exists(data_orig):
            shutil.rmtree(data_orig)
        shutil.move(self.datadir, data_orig)

        # --- Restore backup ---
        print("=>Restoring full backup")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults", "--copy-back",
            f"--target-dir={full_target}",
            f"--datadir={self.datadir}",
        ] + self.restore_params.split()

        log_file = os.path.join(self.logdir, f"res_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: Restore of full backup failed. Please check the log at: {log_file}")
        else:
            print(f"..Restore of full backup was successful.\n  Logs available at: {log_file}")

        # Copy .pem files from original datadir for SSL
        for pem_file in glob.glob(os.path.join(data_orig, "*.pem")):
            shutil.copy2(pem_file, self.datadir)

        # Copy keyring file if it exists as transition-key
        keyring_in_backup = os.path.join(full_target, "keyring")
        if os.path.isfile(keyring_in_backup):
            shutil.copy2(keyring_in_backup, self.logdir)

        self.start_server()

        # --- Replay binlog written after the backup ---
        # The "before" snapshot was taken from the live server after the
        # backup, so the restored data only matches it once the binlog
        # events from the backup position onward have been replayed.
        if self.replay_binlog:
            binlog_applied = self._apply_binlog_since_backup(full_target, data_orig)
        else:
            print("Binlog replay disabled for this test (replay_binlog=False)")
            binlog_applied = False

        # --- Verify ---
        if not binlog_applied:
            print("Binlog applying skipped, ignore differences between actual data and restored data")
        if use_detailed_verify:
            self.verify_data_integrity(
                databases, orig_data, compare_data=binlog_applied,
                # sysbench oltp_insert only inserts, so ids must have no gaps.
                check_id_gaps=self.detailed_verify and self.load_tool == "sysbench",
            )
        else:
            # CHECK TABLE on every table (and server alive check), like the
            # bash script, before the pt-table-checksum comparison.
            self.verify_data_integrity(databases, compare_data=False)
        if not use_detailed_verify and binlog_applied:
            print("Collecting table count after restore")
            self._pt_table_checksum_counts("file2")
            old_cwd = os.getcwd()
            os.chdir(self.logdir)
            try:
                result = subprocess.run(["diff", "file1", "file2"], capture_output=True, text=True)
                if result.returncode != 0:
                    print("ERR: Difference found in table count before and after restore.")
                else:
                    print("Data is the same before and after restore: Pass")
                    os.remove("file1")
                    os.remove("file2")
            finally:
                os.chdir(old_cwd)

    def _server_has_rocksdb_tables(self) -> bool:
        """Whether any table on the primary uses the ROCKSDB engine, in any database."""
        out = self.primary.mysql(
            "SELECT COUNT(*) FROM information_schema.TABLES WHERE ENGINE = 'ROCKSDB';",
            capture=True, check=False,
        )
        last = out.split()[-1] if out else ""
        return last.isdigit() and int(last) > 0

    def _wait_for_writers(self, timeout: int = WRITERS_QUIESCE_TIMEOUT) -> None:
        """Wait for the background load tool and ``ddl_*`` threads to finish.

        The ``ddl_*`` loops are asked to stop at their next iteration, so only
        the statement each one is running has to complete.

        The pre-restore baseline must include every write that the binlog
        replay later applies to the restored server. A writer still running
        after the baseline is recorded commits rows that the replay adds but
        the baseline lacks, giving false row count/checksum mismatches. Both
        writers are time- or iteration-bounded, so this wait is short.

        Fails the test if they are still running after ``timeout`` seconds.
        """
        deadline = time.monotonic() + timeout
        if self.is_load_running():
            print(f"Waiting for {self.load_tool} load to finish before collecting data")
            while self.is_load_running():
                if time.monotonic() >= deadline:
                    pytest.fail(f"ERR: {self.load_tool} load still running after {timeout}s")
                time.sleep(1)

        # The backups are done, so the DDL loops have served their purpose:
        # let them stop after the statement they are running now.
        self._ddl_stop.set()
        ddl_threads = [t for t in threading.enumerate() if t.name.startswith("ddl_") and t.is_alive()]
        if ddl_threads:
            print(f"Stopping DDL threads and waiting for their current statement: "
                  f"{', '.join(t.name for t in ddl_threads)}")
        for t in ddl_threads:
            t.join(timeout=max(0.0, deadline - time.monotonic()))
            if t.is_alive():
                pytest.fail(f"ERR: DDL thread {t.name} still running after {timeout}s")

    def _pt_table_checksum_counts(self, out_name: str) -> None:
        """Write ``<ROWS> <TABLE>`` per table of the ``test`` database to ``logdir/out_name``.

        Uses pt-table-checksum. Fails the test if pt-table-checksum produced no
        table rows: it can abort (for example when RocksDB tables exist on the
        server) and still exit 0, which would leave both files empty and make
        the before/after diff pass without checking anything.
        """
        out_path = os.path.join(self.logdir, out_name)
        result = subprocess.run(
            ["pt-table-checksum", f"S={self.socket_path},u=root",
             "-d", "test", "--recursion-method", "none", "--no-check-binlog-format"],
            capture_output=True, text=True, check=False, cwd=self.logdir,
        )
        if result.returncode not in (0, 64):
            raise subprocess.CalledProcessError(result.returncode, result.args, result.stdout, result.stderr)

        rows = []
        for line in result.stdout.splitlines():
            parts = line.split()
            # Skip the "TS ERRORS DIFFS ROWS ... TABLE" header line.
            if len(parts) >= 9 and parts[0] != "TS":
                rows.append(f"{parts[3]} {parts[8]}")
        if not rows:
            pytest.fail(
                "ERR: pt-table-checksum returned no table checksums, cannot compare data "
                f"before and after restore.\npt-table-checksum output:\n{result.stdout}{result.stderr}"
            )
        with open(out_path, "w") as f:
            f.write("ROWS TABLE\n")
            f.writelines(f"{r}\n" for r in rows)

    @staticmethod
    def _binlog_is_encrypted(binlog_path: str) -> bool:
        """Whether a binlog file is encrypted (``binlog_encryption=ON`` when written).

        Decided from the file itself, not from the current server options: a
        test can drop ``--binlog-encryption`` from ``mysqld_options`` while the
        running server still writes encrypted binlogs. Encrypted binlogs start
        with the magic ``\\xfdbin``, plain ones with ``\\xfebin``; ``mysqlbinlog``
        cannot read encrypted files directly.
        """
        with open(binlog_path, "rb") as f:
            return f.read(4) == b"\xfdbin"

    def _binlog_replay_mysql_cmd(self) -> list[str]:
        """``mysql`` client command that reads ``mysqlbinlog`` output on stdin.

        On 8.4.x servers, CREATE TABLE ... SELECT is binlogged as
        ``CREATE TABLE ... START TRANSACTION`` followed by row events. The 8.4
        ``mysql`` client sends comments to the server by default
        (``--comments``), so the ``/*!*/`` that ``mysqlbinlog`` writes after it
        reaches the server, which rejects it with ERROR 3977 ("Only BINLOG
        INSERT, COMMIT and ROLLBACK statements are allowed after CREATE TABLE
        with START TRANSACTION statement"); upstream Bug #117530. Replaying with
        ``--skip-comments`` avoids it. 9.7 servers accept the same output, so
        the option is only added for 8.4.x.
        """
        if not self.server_version_normalized:
            self.server_version, self.server_version_normalized = self.get_mysql_version()
        cmd = [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}"]
        if 80400 <= self.server_version_normalized < 80500:
            cmd.append("--skip-comments")
        return cmd

    def _replay_binlog(self, binlog_path: str, start_pos: str, log_name: str = "binlog_replay") -> None:
        """Replay ``binlog_path`` from ``start_pos`` on the primary; fail the test on any error.

        ``mysqlbinlog`` writes the SQL to ``<logdir>/<log_name>.sql`` first, then
        the ``mysql`` client (see :meth:`_binlog_replay_mysql_cmd`) runs it, with
        its output in ``<logdir>/<log_name>_log``. On failure the message shows
        mysql's ERROR line(s); "at line N" refers to the .sql file, which is
        kept. It is removed after a successful replay.
        """
        sql_file = os.path.join(self.logdir, f"{log_name}.sql")
        log_file = os.path.join(self.logdir, f"{log_name}_log")
        dump_cmd = [os.path.join(self.mysqldir, "bin/mysqlbinlog"), binlog_path, f"--start-position={start_pos}"]
        replay_cmd = self._binlog_replay_mysql_cmd()
        with open(sql_file, "wb") as sql, open(log_file, "w") as log:
            log.write(f"Command: {' '.join(dump_cmd)} > {sql_file}\nTime: {datetime.now()}\n")
            log.flush()
            dump = subprocess.run(dump_cmd, stdout=sql, stderr=log, check=False)
        if dump.returncode != 0:
            pytest.fail(
                f"ERR: mysqlbinlog could not read {binlog_path} (exit code {dump.returncode}). Log: {log_file}"
            )
        with open(sql_file, "rb") as sql, open(log_file, "a") as log:
            log.write(f"Command: {' '.join(replay_cmd)} < {sql_file}\nTime: {datetime.now()}\n")
            log.flush()
            replay = subprocess.run(replay_cmd, stdin=sql, stdout=log, stderr=subprocess.PIPE, text=True, check=False)
            log.write(replay.stderr)
        if replay.returncode != 0:
            lines = replay.stderr.strip().splitlines()
            errors = [line for line in lines if line.startswith("ERROR")] or lines[-5:]
            details = [*errors, f"Replayed SQL: {sql_file}", f"Log: {log_file}"]
            details += self._binlog_replay_failure_details(dump_cmd, sql_file, errors, log_name)
            pytest.fail(
                f"ERR: The binlog could not be applied to the restored data (mysql exit code {replay.returncode}):\n  "
                + "\n  ".join(details)
            )
        os.remove(sql_file)

    def _binlog_replay_failure_details(
        self, dump_cmd: list[str], sql_file: str, errors: list[str], log_name: str
    ) -> list[str]:
        """Lines for the failure message that point at the transaction replay stopped in.

        Finds the GTID of the transaction around mysql's "at line N" in
        ``sql_file`` and writes ``<log_name>_decoded.sql``: the same binlog
        range with the row events decoded (``mysqlbinlog -vv
        --base64-output=decode-rows``), where that GTID shows the rows the
        transaction changed (e.g. the row ERROR 1032 could not find).
        """
        details = []
        match = re.search(r" at line (\d+)", errors[0]) if errors else None
        if match:
            fail_line = int(match.group(1))
            gtid = ""
            with open(sql_file, encoding="utf-8", errors="replace") as f:
                for num, line in enumerate(f, 1):
                    if num > fail_line:
                        break
                    if "GTID_NEXT=" in line:
                        gtid_match = re.search(r"GTID_NEXT=\s*'([^']+)'", line)
                        gtid = gtid_match.group(1) if gtid_match else gtid
            if gtid:
                details.append(f"Failing transaction: GTID {gtid}")
        decoded = os.path.join(self.logdir, f"{log_name}_decoded.sql")
        with open(decoded, "w") as out:
            result = subprocess.run(
                [dump_cmd[0], "-vv", "--base64-output=decode-rows", *dump_cmd[1:]],
                stdout=out, stderr=subprocess.STDOUT, check=False,
            )
        if result.returncode == 0:
            details.append(f"Decoded row events: {decoded}")
        return details

    def _apply_binlog_since_backup(self, full_target: str, data_orig: str) -> bool:
        """Replay binlog events written after the backup onto the restored server.

        Reads the binlog file/position from ``xtrabackup_binlog_info`` in the
        backup and replays ``mysqlbinlog --start-position`` output from the
        original (moved-aside) datadir on the restored server (:meth:`_replay_binlog`).

        Returns True if the binlog was replayed, so before/after data can be
        compared; False only when replay is intentionally not possible
        (binlog encrypted, or binary logging disabled on the server).

        Fails the test if binary logging is enabled but the replay
        prerequisites are missing (no ``xtrabackup_binlog_info``, no binlog
        file name in it, or the binlog file is not in the original datadir),
        or if ``mysqlbinlog`` or ``mysql`` exits with an error during replay,
        since the restored data could otherwise go unverified.
        """
        if (
            "binlog-encryption" in self.mysqld_options
            or "encrypt-binlog" in self.mysqld_options
            or "skip-log-bin" in self.mysqld_options
        ):
            return False

        # Binary logging can also be off without --skip-log-bin (e.g. the
        # server default on 5.7); then there is nothing to replay.
        log_bin = self.primary.mysql("SELECT @@log_bin;", capture=True, check=False)
        if log_bin is not None and log_bin.split()[-1:] == ["0"]:
            print("Binary logging is disabled on the server, binlog cannot be applied")
            return False

        print("Check xtrabackup for binlog position")
        binlog_info_file = os.path.join(full_target, "xtrabackup_binlog_info")
        if not os.path.isfile(binlog_info_file):
            pytest.fail(f"ERR: {binlog_info_file} not found, cannot apply binlog to restored data")
        with open(binlog_info_file, "r") as f:
            parts = f.readline().strip().split()
        xb_binlog_file = parts[0] if parts else ""
        xb_binlog_pos = parts[1] if len(parts) > 1 else ""

        print(f"Xtrabackup binlog position: {xb_binlog_file}, {xb_binlog_pos}")
        binlog_path = os.path.join(data_orig, xb_binlog_file)
        if not xb_binlog_file:
            pytest.fail(f"ERR: No binlog file name in {binlog_info_file}, cannot apply binlog to restored data")
        if not os.path.exists(binlog_path):
            pytest.fail(f"ERR: Binlog file {binlog_path} not found, cannot apply binlog to restored data")
        if self._binlog_is_encrypted(binlog_path):
            print(f"Binlog {xb_binlog_file} is encrypted, mysqlbinlog cannot read it: binlog not applied")
            return False

        print(f"Applying binlog to restored data starting from {xb_binlog_file}, {xb_binlog_pos}")
        self._replay_binlog(binlog_path, xb_binlog_pos)

        time.sleep(5)
        return True

    def _decrypt_decompress(self, target_dir: str, backup_params: str):
        """Run decrypt / decompress passes if backup_params requested them and
        sanity-check that the resulting directory looks like a valid backup.

        Used by both ``process_backup`` (after xbstream/tar extraction) and by
        the cloud branches of ``take_backup`` (where ``xbcloud get | xbstream
        -x`` already laid the encrypted/compressed files on disk and only the
        decrypt/decompress passes remain).

        The xtrabackup_info presence check at the end converts silent failures
        (e.g. an upload pipe that returned 0 but only transmitted part of the
        stream) into an immediate, descriptive test failure instead of letting
        the test crash later during ``--prepare``.
        """
        if "--encrypt=" in backup_params:
            print(f"Decrypting backup files in {target_dir}")
            xb_cmd = self._xtrabackup_cmd_prefix() + [
                "--decrypt=AES256", f"--encrypt-key={self.encrypt_key}", f"--target-dir={target_dir}",
            ]
            subprocess.run(xb_cmd, capture_output=True, check=True)
            for enc_file in glob.glob(os.path.join(target_dir, "**/*.xbcrypt"), recursive=True):
                os.remove(enc_file)

        if "--compress" in backup_params:
            print(f"Decompressing backup files in {target_dir}")
            xb_cmd = self._xtrabackup_cmd_prefix() + ["--decompress", f"--target-dir={target_dir}"]
            subprocess.run(xb_cmd, capture_output=True, check=True)
            for qp_file in glob.glob(os.path.join(target_dir, "**/*.qp"), recursive=True):
                os.remove(qp_file)
            for lz4_file in glob.glob(os.path.join(target_dir, "**/*.lz4"), recursive=True):
                os.remove(lz4_file)
            for zst_file in glob.glob(os.path.join(target_dir, "**/*.zst"), recursive=True):
                os.remove(zst_file)

        info_path = os.path.join(target_dir, "xtrabackup_info")
        if not os.path.isfile(info_path):
            pytest.fail(
                f"ERR: Post-extract sanity check failed: {info_path} is missing. "
                "The backup directory was not populated correctly (possible causes: "
                "truncated upload, failed decrypt, or failed decompress)."
            )

    def process_backup(self, backup_type: str, backup_params: str, target_dir: str):
        """Post-backup processing: extract xbstream/tar, decrypt, decompress."""
        if backup_type == "stream":
            stream_file = os.path.join(target_dir, "full_backup.xbstream")
            if not os.path.isfile(stream_file):
                stream_file = os.path.join(target_dir, "inc_backup.xbstream")
            if os.path.isfile(stream_file):
                print(f"Extracting xbstream from {stream_file}")
                with open(stream_file, "rb") as sf:
                    subprocess.run(
                        [os.path.join(self.xtrabackup_dir, "xbstream"), "-xvC", target_dir],
                        stdin=sf, capture_output=True, check=True,
                    )
                os.remove(stream_file)
        elif backup_type == "tar":
            tar_file = os.path.join(target_dir, "full_backup.tar")
            if os.path.isfile(tar_file):
                print(f"Extracting tar from {tar_file}")
                subprocess.run(["tar", "-xvf", tar_file, "-C", target_dir], capture_output=True, check=True)
                os.remove(tar_file)

        self._decrypt_decompress(target_dir, backup_params)

    def collect_table_data(
        self, databases: list[str], server: MySQLServer | None = None
    ) -> dict[str, dict[str, tuple[str, str]]]:
        """Collect per-table COUNT(*) and CHECKSUM for verification.

        Args:
            databases: databases to inspect.
            server: MySQLServer to query (default: the primary). Pass a
                replica here to verify a restored backup on it directly,
                instead of duplicating this method's query logic against a
                different socket/basedir.

        Returns dict: {db: {table: (count, checksum)}}
        """
        if server is None:
            server = self.primary
        mysql_bin = os.path.join(server.basedir, "bin/mysql")
        data: dict[str, dict[str, tuple[str, str]]] = {}
        for db in databases:
            data[db] = {}
            result = subprocess.run(
                [mysql_bin, "-uroot", f"-S{server.socket_path}", "-BNe",
                 f"SHOW TABLES FROM {db};"],
                capture_output=True, text=True, check=False,
            )
            if result.returncode != 0:
                continue
            tables = [t.strip() for t in result.stdout.strip().split("\n") if t.strip()]
            for table in tables:
                count_result = subprocess.run(
                    [mysql_bin, "-uroot", f"-S{server.socket_path}", "-BNe",
                     f"SELECT COUNT(*) FROM {db}.{table}"],
                    capture_output=True, text=True, check=False,
                )
                count = count_result.stdout.strip() if count_result.returncode == 0 else "ERR"
                cksum_result = subprocess.run(
                    [mysql_bin, "-uroot", f"-S{server.socket_path}", "-BNe",
                     f"CHECKSUM TABLE {db}.{table}"],
                    capture_output=True, text=True, check=False,
                )
                cksum_parts = cksum_result.stdout.strip().split() if cksum_result.returncode == 0 else []
                cksum = cksum_parts[1] if len(cksum_parts) >= 2 else "ERR"
                data[db][table] = (count, cksum)
        return data

    def verify_data_integrity(
        self,
        databases: list[str],
        orig_data: dict | None = None,
        compare_data: bool = True,
        check_id_gaps: bool = False,
    ):
        """Per-table CHECK TABLE, plus record count and checksum comparison with ``orig_data``.

        Args:
            databases: databases to check.
            orig_data: ``collect_table_data()`` snapshot taken before restore.
            compare_data: compare row counts/checksums with ``orig_data``. Pass
                False when the binlog could not be replayed onto the restored
                data, since differences are then expected, or to run only the
                table checks (as take_backup() does before pt-table-checksum).
            check_id_gaps: also check that the ``id`` column of each sysbench
                table (``sbtestN``) runs 1..N without gaps. Only valid for
                insert-only sysbench data; a gap is printed as ERR but does
                not fail the test (same as the bash script).

        Fails the test if the server went down, if a database cannot be
        listed, if any table does not pass ``CHECK TABLE``, or (when
        ``compare_data``) if a table in ``orig_data`` is missing after restore.
        The bash script ran ``CHECK TABLE`` on the expected table list and
        exited on failure, so a missing table failed the test there too.
        Row count/checksum differences from ``orig_data`` are printed as ERR
        but do not fail the test (same as the bash script).
        """
        mysql_bin = os.path.join(self.mysqldir, "bin/mysql")
        db_list = " ".join(databases)

        def query(sql: str) -> subprocess.CompletedProcess:
            return subprocess.run(
                [mysql_bin, "-uroot", f"-S{self.socket_path}", "-BNe", sql],
                capture_output=True, text=True, check=False,
            )

        # --- Table status (CHECK TABLE) ---
        check_failures: list[str] = []
        sbtest_tables: list[tuple[str, str]] = []
        print(f"Check the table status in databases: {db_list}")
        for db in databases:
            result = query(f"SHOW TABLES FROM {db};")
            if result.returncode != 0:
                status = result.stderr.strip() or result.stdout.strip()
                print(f"ERR: Could not list tables in {db}: {status}")
                check_failures.append(f"{db}: could not list tables: {status}")
                continue
            tables = [t.strip() for t in result.stdout.strip().split("\n") if t.strip()]
            sbtest_tables += [(db, t) for t in tables if re.fullmatch(r"sbtest\d+", t)]

            # Every table recorded before restore must still exist. Without a
            # binlog replay, tables created after the backup are expected to
            # be missing, so only check this when comparing data.
            if compare_data and orig_data:
                for table in sorted(set(orig_data.get(db, {})) - set(tables)):
                    print(f"ERR: Table {db}.{table} is missing after restore")
                    check_failures.append(f"{db}.{table}: missing after restore")

            for table in tables:
                check_result = query(f"CHECK TABLE {db}.{table}")
                if check_result.returncode != 0 or "OK" not in check_result.stdout:
                    status = check_result.stdout.strip() or check_result.stderr.strip()
                    print(f"ERR: CHECK TABLE {db}.{table} failed: {status}")
                    check_failures.append(f"{db}.{table}: {status}")

        ping_result = subprocess.run(
            [os.path.join(self.mysqldir, "bin/mysqladmin"), "ping", "--user=root", f"--socket={self.socket_path}"],
            capture_output=True, check=False,
        )
        if ping_result.returncode != 0:
            pytest.fail("ERR: The database has gone down due to corruption, the restore was unsuccessful")

        if check_failures:
            pytest.fail(
                "ERR: After restore, some tables are missing or may be corrupt (check table status is not OK):\n  "
                + "\n  ".join(check_failures)
            )
        print("All table status: OK")

        if compare_data and orig_data:
            self._compare_with_orig_data(databases, orig_data, query)

        if check_id_gaps:
            self._check_id_gaps(sbtest_tables, query)

    def _compare_with_orig_data(self, databases: list[str], orig_data: dict, query) -> None:
        """Compare record count and checksum of every table in ``orig_data`` (bash order and messages)."""
        db_list = " ".join(databases)

        # Like the bash script, a record count/checksum mismatch is reported
        # as ERR but does not fail the test. Every table in orig_data exists
        # at this point (missing ones failed above).
        compared = [(db, table) for db in databases for table in sorted(orig_data.get(db, {}))]

        # --- Record count of each table ---
        print(f"Check the record count of tables in databases: {db_list}")
        rc_err = False
        for db, table in compared:
            orig_count = orig_data[db][table][0]
            count_result = query(f"SELECT COUNT(*) FROM {db}.{table}")
            new_count = count_result.stdout.strip() if count_result.returncode == 0 else "ERR"
            if new_count != orig_count:
                print(f"ERR: The record count of {db}.{table} changed after restore. "
                      f"Record count in original data: {orig_count}. Record count in restored data: {new_count}.")
                rc_err = True
        if not rc_err:
            print(f"Match record count of tables in databases {db_list} with original data: Pass")

        # --- Checksum of each table ---
        print(f"Check the checksum of each table in databases: {db_list}")
        checksum_err = False
        for db, table in compared:
            orig_cksum = orig_data[db][table][1]
            cksum_result = query(f"CHECKSUM TABLE {db}.{table}")
            cksum_parts = cksum_result.stdout.strip().split() if cksum_result.returncode == 0 else []
            new_cksum = cksum_parts[1] if len(cksum_parts) >= 2 else "ERR"
            if new_cksum != orig_cksum:
                print(f"ERR: The checksum of {db}.{table} changed after restore. "
                      f"Checksum in original data: {orig_cksum}. Checksum in restored data: {new_cksum}.")
                checksum_err = True
        if not checksum_err:
            print(f"Match checksum of all tables in databases {db_list} with original data: Pass")

    @staticmethod
    def _check_id_gaps(tables: list[tuple[str, str]], query) -> None:
        """Check that ``id`` in each (db, sbtestN) table runs 1..COUNT(*) without gaps.

        Port of the bash gap check. Reports the first gap per table as ERR
        and does not fail the test.
        """
        print("Check for gaps in primary sequence id of tables")
        gap_found = False
        for db, table in tables:
            r = query(f"SELECT COUNT(*), COALESCE(MIN(id), 0), COALESCE(MAX(id), 0) FROM {db}.{table}")
            parts = r.stdout.split() if r.returncode == 0 else []
            if len(parts) != 3 or not all(p.isdigit() for p in parts):
                print(f"ERR: Could not read id range of {db}.{table}: {r.stderr.strip() or r.stdout.strip()}")
                gap_found = True
                continue
            count, min_id, max_id = (int(p) for p in parts)
            if count == 0 or (min_id == 1 and max_id == count):
                continue
            if min_id != 1:
                expected, actual = 1, min_id
            else:
                # First id whose successor is missing; the gap starts right after it.
                r = query(
                    f"SELECT MIN(t1.id) + 1 FROM {db}.{table} t1 LEFT JOIN {db}.{table} t2 "
                    f"ON t2.id = t1.id + 1 WHERE t2.id IS NULL AND t1.id < {max_id}"
                )
                expected = r.stdout.strip()
                r = query(f"SELECT MIN(id) FROM {db}.{table} WHERE id > {expected or 0}")
                actual = r.stdout.strip()
            print(f"ERR: Gap found in {db}.{table}. Expected sequence number for ID is: {expected}. "
                  f"Actual sequence number for ID is: {actual}.")
            gap_found = True
        if not gap_found:
            print("No gaps found in primary sequence id of tables: Pass")

    def stop_vault_server(self) -> None:
        """Kill any running HashiCorp Vault server process."""
        result = subprocess.run(
            ["pgrep", "-f", "vault server"],
            capture_output=True, text=True, check=False,
        )
        pids = result.stdout.strip().split()
        if pids:
            print(f"Stopping vault server (PIDs: {', '.join(pids)})...")
            for pid in pids:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except (ProcessLookupError, OSError, ValueError):
                    pass
            for _ in range(10):
                time.sleep(1)
                check = subprocess.run(
                    ["pgrep", "-f", "vault server"],
                    capture_output=True, text=True, check=False,
                )
                if not check.stdout.strip():
                    break
            else:
                for pid in pids:
                    try:
                        os.kill(int(pid), signal.SIGKILL)
                    except (ProcessLookupError, OSError, ValueError):
                        pass

    def start_vault_server(self) -> dict[str, str]:
        """Start Vault server using vault_test_setup.sh and return vault config dict."""
        self.stop_vault_server()
        vault_setup = os.path.join(self.qascripts, "vault_test_setup.sh")
        if not os.path.isfile(vault_setup):
            pytest.fail(f"vault_test_setup.sh not found at {vault_setup}")

        vault_dir = os.path.join(HOME, "vault")
        log_file = os.path.join(self.logdir, "vault_setup.log")
        result = subprocess.run(
            ["bash", vault_setup, f"--workdir={vault_dir}", "--use-ssl"],
            capture_output=True, text=True, check=False,
        )
        with open(log_file, "w") as f:
            f.write(result.stdout + "\n" + result.stderr)
        if result.returncode != 0:
            pytest.fail(f"Vault setup failed. Log: {log_file}")

        vault_config: dict[str, str] = {}
        cnf_file = os.path.join(vault_dir, "keyring_vault_ps.cnf")
        if os.path.isfile(cnf_file):
            with open(cnf_file, "r") as f:
                for line in f:
                    line = line.strip()
                    if "=" in line:
                        key, val = line.split("=", 1)
                        vault_config[key.strip()] = val.strip()
        vault_config["cnf_file"] = cnf_file
        vault_config["vault_dir"] = vault_dir
        return vault_config

    def create_keyring_manifest(self, component_name: str):
        """Create mysqld.my manifest file for component-based keyrings."""
        manifest_file = os.path.join(self.mysqldir, "bin/mysqld.my")
        with open(manifest_file, "w", encoding="utf-8") as f:
            f.write(f'{{\n  "components": "file://{component_name}"\n}}\n')
        return manifest_file

    def create_keyring_config(self, encrypt_type: str, **kwargs) -> str:
        """Create component configuration file for the given encryption type.

        Returns path to the created config file.
        """
        plugin_dir = os.path.join(self.mysqldir, "lib/plugin")
        os.makedirs(plugin_dir, exist_ok=True)

        if encrypt_type in ("keyring_file_component", "keyring_file"):
            config_file = os.path.join(plugin_dir, "component_keyring_file.cnf")
            keyring_path = kwargs.get("keyring_path", os.path.join(self.logdir, "keyring"))
            with open(config_file, "w", encoding="utf-8") as f:
                f.write(f'{{\n  "path": "{keyring_path}",\n  "read_only": false\n}}\n')
        elif encrypt_type in ("keyring_vault_component", "keyring_vault"):
            config_file = os.path.join(plugin_dir, "component_keyring_vault.cnf")
            vault_config = kwargs.get("vault_config", {})
            vault_url = vault_config.get("vault_url", "")
            secret_mount_point = vault_config.get("secret_mount_point", "")
            token = vault_config.get("token", "")
            vault_ca = vault_config.get("vault_ca", "")
            with open(config_file, "w", encoding="utf-8") as f:
                content = (
                    f'{{\n  "vault_url": "{vault_url}",\n'
                    f'  "secret_mount_point": "{secret_mount_point}",\n'
                    f'  "token": "{token}",\n'
                    f'  "vault_ca": "{vault_ca}"\n}}\n'
                )
                f.write(content)
        elif encrypt_type in ("keyring_kmip_component", "keyring_kmip"):
            cert_dir = kwargs.get("cert_dir", "")
            config_file = os.path.join(plugin_dir, "component_keyring_kmip.cnf")
            src = os.path.join(cert_dir, "component_keyring_kmip.cnf")
            if os.path.isfile(src):
                shutil.copy2(src, config_file)
        elif encrypt_type in ("keyring_kms_component", "keyring_kms"):
            config_file = os.path.join(plugin_dir, "component_keyring_kms.cnf")
            keyring_path = kwargs.get("keyring_path", os.path.join(self.logdir, "keyring_kms"))
            with open(config_file, "w", encoding="utf-8") as f:
                f.write(
                    f'{{\n  "path": "{keyring_path}", "region": "{self.kms_region}", '
                    f'"kms_key": "{self.kms_id}", "auth_key": "{self.kms_auth_key}", '
                    f'"secret_access_key": "{self.kms_secret_key}", "read_only": false\n}}\n'
                )
        else:
            pytest.fail(f"Unknown encrypt_type: {encrypt_type}")
            return ""
        return config_file

    def cleanup_keyring_configs(self):
        """Remove manifest and config files."""
        manifest = os.path.join(self.mysqldir, "bin/mysqld.my")
        if os.path.isfile(manifest):
            os.remove(manifest)
        plugin_dir = os.path.join(self.mysqldir, "lib/plugin")
        for cnf in ["component_keyring_file.cnf", "component_keyring_vault.cnf",
                     "component_keyring_kmip.cnf", "component_keyring_kms.cnf"]:
            path = os.path.join(plugin_dir, cnf)
            if os.path.isfile(path):
                os.remove(path)

    def build_cloud_params(
        self, verbose: bool = True, access_key: str | None = None, secret_key: str | None = None
    ) -> str:
        """Assemble the xbcloud option string from S3 env vars.

        Reads S3_BUCKET, S3_ACCESS_KEY, S3_SECRET_KEY, S3_REGION and S3_ENDPOINT
        from the instance attributes populated at construction time, and returns
        a single space-separated string ready to be injected after the xbcloud
        subcommand (put/get/delete). Fixed defaults (--storage=s3,
        --s3-bucket-lookup=auto, --s3-api-version=4, --parallel=4) are always
        included.

        These are inline CLI flags rather than a --defaults-file because
        xbcloud's underlying MySQL load_defaults() only honors --defaults-file
        when it is argv[1]; placing it after the subcommand silently falls back
        to the Swift storage backend.

        access_key / secret_key override S3_ACCESS_KEY / S3_SECRET_KEY, to act
        as a different (e.g. restricted) user on the same bucket.

        If any required env var is missing the test fails with a message
        naming the missing variables, so it is obvious that the test was
        invoked without the configuration it needs.
        """
        required = {
            "S3_BUCKET": self.s3_bucket,
            "S3_ACCESS_KEY": self.s3_access_key,
            "S3_SECRET_KEY": self.s3_secret_key,
            "S3_REGION": self.s3_region,
            "S3_ENDPOINT": self.s3_endpoint,
        }
        missing = [name for name, value in required.items() if not value]
        if missing:
            pytest.fail(
                "Cloud backup test requires the following environment "
                f"variables to be set: {', '.join(missing)}"
            )

        params = [
            "--storage=s3",
            f"--s3-endpoint={self.s3_endpoint}",
            f"--s3-region={self.s3_region}",
            f"--s3-bucket={self.s3_bucket}",
            f"--s3-access-key={access_key or self.s3_access_key}",
            f"--s3-secret-key={secret_key or self.s3_secret_key}",
            "--s3-bucket-lookup=auto",
            "--s3-api-version=4",
            "--parallel=4",
        ]
        if verbose:
            params.append("--verbose")
        return " ".join(params)

    def xbcloud_put(self, cloud_params: str, name: str, stream_file: str):
        """Upload backup stream to cloud."""
        cmd = f"cat {stream_file} | {os.path.join(self.xtrabackup_dir, 'xbcloud')} put {cloud_params} {name}"
        log_file = os.path.join(self.logdir, f"xbcloud_put_{name}.log")
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=False)
        with open(log_file, "w") as f:
            f.write(result.stdout + "\n" + result.stderr)
        if result.returncode != 0:
            pytest.fail(f"xbcloud put failed for {name}. Log: {log_file}")

    def xbcloud_get(self, cloud_params: str, name: str, target_dir: str):
        """Download backup from cloud."""
        os.makedirs(target_dir, exist_ok=True)
        cmd = f"{os.path.join(self.xtrabackup_dir, 'xbcloud')} get {cloud_params} {name} | {os.path.join(self.xtrabackup_dir, 'xbstream')} -xvC {target_dir}"
        log_file = os.path.join(self.logdir, f"xbcloud_get_{name}.log")
        result = subprocess.run(cmd, shell=True, capture_output=True, text=True, check=False)
        with open(log_file, "w") as f:
            f.write(result.stdout + "\n" + result.stderr)
        if result.returncode != 0:
            pytest.fail(f"xbcloud get failed for {name}. Log: {log_file}")

    def xbcloud_delete(self, cloud_params: str, name: str):
        """Delete backup from cloud."""
        cmd = f"{os.path.join(self.xtrabackup_dir, 'xbcloud')} delete {cloud_params} {name}"
        subprocess.run(cmd, shell=True, capture_output=True, check=False)

    def s3_list_objects(self, prefix: str = "") -> list[str]:
        """List object keys in the S3 bucket, optionally filtered by prefix.

        Talks to the S3-compatible endpoint directly via curl's built-in AWS
        SigV4 signing (``--aws-sigv4``, curl >= 7.75) so inspecting what
        xbcloud actually left in the bucket does not require a boto3/awscli
        dependency that the rest of this test suite doesn't otherwise need.

        curl exits 0 even when the server responds with an HTTP error (e.g.
        403 for a signature/credentials mismatch), so the response's own
        status line is checked explicitly here; otherwise an auth/config
        problem would silently look like "the bucket has no matching
        objects" instead of a clear, actionable error.
        """
        url = f"{self.s3_endpoint}/{self.s3_bucket}?list-type=2"
        if prefix:
            url += f"&prefix={prefix}"
        cmd = [
            "curl", "-s", "-w", "\n%{http_code}",
            "--aws-sigv4", f"aws:amz:{self.s3_region}:s3",
            "--user", f"{self.s3_access_key}:{self.s3_secret_key}",
            "-H", f"x-amz-content-sha256: {S3_EMPTY_PAYLOAD_SHA256}", url,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            pytest.fail(f"ERR: Listing S3 objects (prefix={prefix!r}) failed to run curl: {result.stderr}")
        body, _, status = result.stdout.rpartition("\n")
        if status.strip() != "200":
            pytest.fail(
                f"ERR: Listing S3 objects (prefix={prefix!r}) failed with HTTP {status.strip()}: {body.strip()}"
            )
        return re.findall(r"<Key>(.*?)</Key>", body)

    def s3_delete_object(self, key: str):
        """Delete a single object directly from the S3 bucket via a REST DELETE.

        Used to simulate the md5-sidecar cleanup option that xbcloud does not
        currently provide (see ``test_cloud_backup_md5_delete``).
        """
        url = f"{self.s3_endpoint}/{self.s3_bucket}/{key}"
        cmd = [
            "curl", "-s", "-w", "\n%{http_code}", "-X", "DELETE",
            "--aws-sigv4", f"aws:amz:{self.s3_region}:s3",
            "--user", f"{self.s3_access_key}:{self.s3_secret_key}",
            "-H", f"x-amz-content-sha256: {S3_EMPTY_PAYLOAD_SHA256}", url,
        ]
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        body, _, status = result.stdout.rpartition("\n")
        if status.strip() not in ("200", "204"):
            pytest.fail(f"ERR: Deleting S3 object '{key}' failed with HTTP {status.strip()}: {body.strip()}")

    def run_ddl_in_background(self, ddl_func, *args, **kwargs) -> threading.Thread:
        """Launch a DDL operation in a background thread. Returns the thread handle."""
        # The "ddl_" prefix is how _wait_for_writers() finds these threads.
        # The DDL functions are already named ddl_*, so don't add it twice.
        self._ddl_stop.clear()
        name = ddl_func.__name__
        if not name.startswith("ddl_"):
            name = f"ddl_{name}"
        thread = threading.Thread(target=ddl_func, args=args, kwargs=kwargs, daemon=True, name=name)
        thread.start()
        return thread

    def _ddl_continue(self) -> bool:
        """Whether a ddl_* loop should run another iteration: not asked to stop and server alive."""
        return not self._ddl_stop.is_set() and self._is_server_alive()

    def _is_server_alive(self) -> bool:
        """Check if the primary MySQL server is alive via ``mysqladmin ping``."""
        return self.primary.is_alive()

    def _run_sql(self, sql: str, check: bool = False) -> bool:
        """Run SQL statement; returns True on success."""
        result = subprocess.run(
            [os.path.join(self.mysqldir, "bin/mysql"), "-uroot", f"-S{self.socket_path}", "-e", sql],
            capture_output=True, text=True, check=False,
        )
        return result.returncode == 0

    # --- DDL operation methods (each runs in background via run_ddl_in_background) ---

    def ddl_change_storage_engine(self):
        """Change storage engine of tables between MYISAM and INNODB (and ROCKSDB if enabled)."""
        print("DDL: Change storage engine of test.sbtest1")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 ENGINE=MYISAM;")
            self._run_sql("ALTER TABLE test.sbtest1 ENGINE=INNODB;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 ENGINE=INNODB;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 ENGINE=ROCKSDB;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 ENGINE=MYISAM;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 ENGINE=ROCKSDB;")

    def ddl_add_drop_index(self):
        """Add and drop indexes on tables."""
        print("DDL: Add and drop index on test.sbtest1")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("CREATE INDEX kc ON test.sbtest1 (k,c);")
            self._run_sql("ALTER TABLE test.sbtest1 ADD INDEX kc2 (k,c);")
            self._run_sql("DROP INDEX kc2 ON test.sbtest1;")
            self._run_sql("DROP INDEX kc ON test.sbtest1;")
            self._run_sql("ALTER TABLE test.sbtest1 ADD INDEX kc (k,c), ALGORITHM=COPY, LOCK=EXCLUSIVE;")
            self._run_sql("DROP INDEX kc ON test.sbtest1;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("CREATE INDEX kc ON test_rocksdb.sbtest1 (k,c);")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 ADD INDEX kc2 (k,c);")
                self._run_sql("DROP INDEX kc2 ON test_rocksdb.sbtest1;")
                self._run_sql("DROP INDEX kc ON test_rocksdb.sbtest1;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 ADD INDEX kc (k,c), ALGORITHM=COPY, LOCK=EXCLUSIVE;")
                self._run_sql("DROP INDEX kc ON test_rocksdb.sbtest1;")

    def ddl_rename_index(self):
        """Rename indexes on tables."""
        print("DDL: Rename index on test.sbtest1")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 RENAME INDEX k_1 TO k_2, ALGORITHM=INPLACE, LOCK=NONE;")
            self._run_sql("ALTER TABLE test.sbtest1 RENAME INDEX k_2 TO k_1, ALGORITHM=INPLACE, LOCK=NONE;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 RENAME INDEX k_1 TO k_2, ALGORITHM=INPLACE, LOCK=NONE;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 RENAME INDEX k_2 TO k_1, ALGORITHM=INPLACE, LOCK=NONE;")

    def ddl_add_drop_full_text_index(self):
        """Add and drop full text index."""
        print("DDL: Add and drop full text index on test.sbtest1")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("CREATE FULLTEXT INDEX full_index ON test.sbtest1 (pad);")
            self._run_sql("DROP INDEX full_index ON test.sbtest1;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("CREATE FULLTEXT INDEX full_index ON test_rocksdb.sbtest1 (pad);")
                self._run_sql("DROP INDEX full_index ON test_rocksdb.sbtest1;")

    def ddl_change_index_type(self):
        """Change index type between BTREE and HASH."""
        print("DDL: Change index type on test.sbtest1")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 DROP INDEX k_1, ADD INDEX k_1(k) USING BTREE, ALGORITHM=INSTANT;")
            self._run_sql("ALTER TABLE test.sbtest1 DROP INDEX k_1, ADD INDEX k_1(k) USING HASH, ALGORITHM=INSTANT;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 DROP INDEX k_1, ADD INDEX k_1(k) USING BTREE, ALGORITHM=INSTANT;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 DROP INDEX k_1, ADD INDEX k_1(k) USING HASH, ALGORITHM=INSTANT;")

    def ddl_add_drop_spatial_index(self):
        """Add data to spatial table and add/drop spatial index."""
        print("DDL: Spatial data and index on test.geom")
        a, b = 1, 2
        for _ in range(100):
            if not self._ddl_continue():
                break
            self._run_sql(f"INSERT INTO test.geom VALUES(POINT({a},{b}));")
            a += 1
            b += 1
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("CREATE SPATIAL INDEX spa_index ON test.geom (g), ALGORITHM=INPLACE, LOCK=SHARED;")
                self._run_sql("DROP INDEX spa_index ON test.geom;")

    def ddl_add_drop_tablespace(self):
        """Add table to tablespace and drop both."""
        print("DDL: Add and drop tablespace")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("CREATE TABLESPACE ts1 ADD DATAFILE 'ts1.ibd' Engine=InnoDB;")
            self._run_sql("CREATE TABLE test.sbtest1copy SELECT * FROM test.sbtest1;")
            self._run_sql("ALTER TABLE test.sbtest1copy TABLESPACE ts1;")
            self._run_sql("DROP TABLE test.sbtest1copy;")
            self._run_sql("DROP TABLESPACE ts1;")
        if self.rocksdb == "enabled":
            for i in range(1, 11):
                if not self._ddl_continue():
                    break
                self._run_sql(f"CREATE TABLE test_rocksdb.sbrcopy{i} Engine=ROCKSDB SELECT * FROM test.sbtest1;")
                self._run_sql(f"DROP TABLE test_rocksdb.sbrcopy{i};")

    def ddl_change_compression(self):
        """Change compression of tables."""
        print("DDL: Change compression")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 COMPRESSION='lz4';")
            self._run_sql("ALTER TABLE test.sbtest1 COMPRESSION='zlib';")
            self._run_sql("ALTER TABLE test.sbtest1 COMPRESSION='';")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 COMMENT = 'cfname=cf1';")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 COMMENT = 'cfname=cf2';")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 COMMENT = 'cfname=cf3';")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest1 COMMENT = 'cfname=cf4';")

    def ddl_change_row_format(self):
        """Change row format of tables."""
        print("DDL: Change row format")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest2 ROW_FORMAT=COMPRESSED;")
            self._run_sql("ALTER TABLE test.sbtest2 ROW_FORMAT=DYNAMIC;")
            self._run_sql("ALTER TABLE test.sbtest2 ROW_FORMAT=COMPACT;")
            self._run_sql("ALTER TABLE test.sbtest2 ROW_FORMAT=REDUNDANT;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("ALTER TABLE test_rocksdb.sbtest2 ROW_FORMAT=COMPRESSED;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest2 ROW_FORMAT=DYNAMIC;")
                self._run_sql("ALTER TABLE test_rocksdb.sbtest2 ROW_FORMAT=FIXED;")

    def ddl_add_data_transaction(self):
        """Add data in both innodb and myrocks tables in a single transaction."""
        print("DDL: Cross-engine transaction inserts")
        self._run_sql("CREATE TABLE IF NOT EXISTS test.innodb_t(id int(11) PRIMARY KEY AUTO_INCREMENT, k int(11), c char(120), pad char(60), KEY k_1(k), KEY kc(k,c)) ENGINE=InnoDB;")
        self._run_sql("CREATE TABLE IF NOT EXISTS test.myrocks_t(id int(11) PRIMARY KEY AUTO_INCREMENT, k int(11), c char(120), pad char(60), KEY k_1(k), KEY kc(k,c)) ENGINE=ROCKSDB;")
        a, b, c = 1, 11, 101
        for _ in range(200):
            if not self._ddl_continue():
                break
            self._run_sql(f"START TRANSACTION; INSERT INTO test.innodb_t(k, c, pad) VALUES({a}, {b}, {c}); INSERT INTO test.myrocks_t(k, c, pad) VALUES({a}, {b}, {c}); COMMIT;")
            a += 1
            b += 1
            c += 1

    def ddl_update_truncate_table(self):
        """Update and truncate tables."""
        print("DDL: Update and truncate tables")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("UPDATE test.sbtest1 SET c='test_update_data';")
            self._run_sql("OPTIMIZE TABLE test.sbtest1;")
            self._run_sql("TRUNCATE test.sbtest1;")
        if self.rocksdb == "enabled":
            for _ in range(10):
                if not self._ddl_continue():
                    break
                self._run_sql("UPDATE test_rocksdb.sbtest2 SET c='test_update_data';")
                self._run_sql("OPTIMIZE TABLE test_rocksdb.sbtest2;")
                self._run_sql("TRUNCATE test_rocksdb.sbtest2;")

    def ddl_create_drop_database(self):
        """Create a database, add data, and drop it."""
        print("DDL: Create and drop database")
        for _ in range(3):
            if not self._ddl_continue():
                break
            self._run_sql("CREATE DATABASE IF NOT EXISTS test1_innodb;")
            subprocess.run(
                ["sysbench", "/usr/share/sysbench/oltp_insert.lua", "--tables=1", "--table-size=1000",
                 "--mysql-db=test1_innodb", "--mysql-user=root", "--threads=10", "--db-driver=mysql",
                 f"--mysql-socket={self.socket_path}", "prepare"],
                capture_output=True, check=False,
            )
            self._run_sql("ALTER TABLE test1_innodb.sbtest1 ADD COLUMN b JSON AS('{\"k1\": \"value\", \"k2\": [10, 20]}');")
            self._run_sql("CREATE INDEX jindex ON test1_innodb.sbtest1( (CAST(b->'$.k2' AS UNSIGNED ARRAY)) );")
            self._run_sql("DROP INDEX jindex ON test1_innodb.sbtest1;")
            self._run_sql("ALTER TABLE test1_innodb.sbtest1 DROP COLUMN b;")
            self._run_sql("DROP DATABASE test1_innodb;")
        if self.rocksdb == "enabled":
            for _ in range(3):
                if not self._ddl_continue():
                    break
                self._run_sql("CREATE DATABASE IF NOT EXISTS test1_rocksdb;")
                subprocess.run(
                    ["sysbench", "/usr/share/sysbench/oltp_insert.lua", "--tables=1", "--table-size=1000",
                     "--mysql-db=test1_rocksdb", "--mysql-user=root", "--threads=10", "--db-driver=mysql",
                     "--mysql-storage-engine=ROCKSDB", f"--mysql-socket={self.socket_path}", "prepare"],
                    capture_output=True, check=False,
                )
                self._run_sql("ALTER TABLE test1_rocksdb.sbtest1 ADD COLUMN b VARCHAR(255) DEFAULT '{\"k1\": \"value\", \"k2\": [10, 20]}';")
                self._run_sql("ALTER TABLE test1_rocksdb.sbtest1 DROP COLUMN b;")
                self._run_sql("DROP DATABASE test1_rocksdb;")

    def ddl_create_delete_encrypted_table(self):
        """Create an encrypted table, add data, and delete it."""
        print("DDL: Create and delete encrypted tables")
        self._run_sql("CREATE DATABASE IF NOT EXISTS test_innodb;")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("CREATE TABLE test_innodb.sbtest1 (id int(11) NOT NULL AUTO_INCREMENT, k int(11) NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k)) ENGINE=InnoDB DEFAULT CHARSET=latin1 ENCRYPTION='Y' COMPRESSION='lz4';")
            subprocess.run(
                ["sysbench", "/usr/share/sysbench/oltp_insert.lua", "--tables=1",
                 "--mysql-db=test_innodb", "--mysql-user=root", "--threads=100", "--db-driver=mysql",
                 f"--mysql-socket={self.socket_path}", "--time=1", "run"],
                capture_output=True, check=False,
            )
            self._run_sql("DROP TABLE test_innodb.sbtest1;")

    def ddl_change_encryption(self):
        """Toggle encryption on a table."""
        print("DDL: Change encryption")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 ENCRYPTION='N';")
            self._run_sql("ALTER TABLE test.sbtest1 ENCRYPTION='Y';")

    def ddl_compressed_column(self):
        """Compress and uncompress a column."""
        print("DDL: Compressed column")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 MODIFY c VARCHAR(250) COLUMN_FORMAT COMPRESSED NOT NULL DEFAULT '';")
            self._run_sql("ALTER TABLE test.sbtest1 MODIFY c CHAR(120) COLUMN_FORMAT DEFAULT NOT NULL DEFAULT '';")

    def ddl_compression_dictionary(self):
        """Use compression dictionary to compress columns."""
        print("DDL: Compression dictionary")
        if not self._run_sql("CREATE COMPRESSION_DICTIONARY numbers('08566691963-88624912351-16662227201-46648573979-64646226163-77505759394-75470094713-41097360717-15161106334-50535565977');"):
            print("Compression dictionary not supported, skipping")
            return
        for i in range(1, self.num_tables + 1):
            if not self._ddl_continue():
                break
            self._run_sql(f"ALTER TABLE test.sbtest{i} MODIFY c VARCHAR(250) COLUMN_FORMAT COMPRESSED WITH COMPRESSION_DICTIONARY numbers NOT NULL DEFAULT '';")
            self._run_sql(f"ALTER TABLE test.sbtest{i} MODIFY c CHAR(120) COLUMN_FORMAT DEFAULT NOT NULL DEFAULT '';")

    def ddl_partitioned_tables(self):
        """Create and manage partitioned tables."""
        print("DDL: Partitioned tables")
        self._run_sql("DROP TABLE IF EXISTS test.sbtest1; DROP TABLE IF EXISTS test.sbtest2; DROP TABLE IF EXISTS test.sbtest3;")
        self._run_sql("CREATE TABLE test.sbtest1 (id int NOT NULL AUTO_INCREMENT, k int NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k) ) PARTITION BY HASH(id) PARTITIONS 10;")
        self._run_sql("CREATE TABLE test.sbtest2 (id int NOT NULL AUTO_INCREMENT, k int NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k) ) PARTITION BY RANGE(id) (PARTITION p0 VALUES LESS THAN (500), PARTITION p1 VALUES LESS THAN (1000), PARTITION p2 VALUES LESS THAN MAXVALUE);")
        self._run_sql("CREATE TABLE test.sbtest3 (id int NOT NULL AUTO_INCREMENT, k int NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k) ) PARTITION BY KEY() PARTITIONS 5;")
        subprocess.run(
            ["sysbench", "/usr/share/sysbench/oltp_insert.lua", "--tables=3", "--mysql-db=test",
             "--mysql-user=root", "--threads=100", "--db-driver=mysql",
             f"--mysql-socket={self.socket_path}", "--time=5", "run"],
            capture_output=True, check=False,
        )
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 COALESCE PARTITION 5;")
            self._run_sql("ALTER TABLE test.sbtest1 PARTITION BY HASH(id) PARTITIONS 10;")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest2 DROP PARTITION p2;")
            self._run_sql("ALTER TABLE test.sbtest2 ADD PARTITION (PARTITION p2 VALUES LESS THAN MAXVALUE);")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest3 REBUILD PARTITION p0, p1;")
            self._run_sql("ALTER TABLE test.sbtest3 OPTIMIZE PARTITION p2;")
            self._run_sql("ALTER TABLE test.sbtest3 ANALYZE PARTITION p3,p4;")
        if self.rocksdb == "enabled":
            self._run_sql("DROP TABLE IF EXISTS test_rocksdb.sbtest1; DROP TABLE IF EXISTS test_rocksdb.sbtest2; DROP TABLE IF EXISTS test_rocksdb.sbtest3;")
            self._run_sql("CREATE TABLE test_rocksdb.sbtest1 (id int NOT NULL AUTO_INCREMENT, k int NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k) ) ENGINE=ROCKSDB PARTITION BY HASH(id) PARTITIONS 10;")
            self._run_sql("CREATE TABLE test_rocksdb.sbtest2 (id int NOT NULL AUTO_INCREMENT, k int NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k) ) ENGINE=ROCKSDB PARTITION BY RANGE(id) (PARTITION p0 VALUES LESS THAN (500), PARTITION p1 VALUES LESS THAN (1000), PARTITION p2 VALUES LESS THAN MAXVALUE);")
            self._run_sql("CREATE TABLE test_rocksdb.sbtest3 (id int NOT NULL AUTO_INCREMENT, k int NOT NULL DEFAULT '0', c char(120) NOT NULL DEFAULT '', pad char(60) NOT NULL DEFAULT '', PRIMARY KEY (id), KEY k_1 (k) ) ENGINE=ROCKSDB PARTITION BY KEY() PARTITIONS 5;")
            subprocess.run(
                ["sysbench", "/usr/share/sysbench/oltp_insert.lua", "--tables=3", "--mysql-db=test_rocksdb",
                 "--mysql-user=root", "--threads=100", "--db-driver=mysql",
                 "--mysql-storage-engine=ROCKSDB", f"--mysql-socket={self.socket_path}", "--time=5", "run"],
                capture_output=True, check=False,
            )

    def ddl_grant_tables(self):
        """Create user, grant privileges, then drop."""
        print("DDL: Grant tables")
        for _ in range(50):
            if not self._ddl_continue():
                break
            self._run_sql("CREATE USER 'bkpuser'@'localhost' IDENTIFIED BY 's3cret';")
            self._run_sql("GRANT RELOAD, LOCK TABLES, PROCESS, REPLICATION CLIENT ON *.* TO 'bkpuser'@'localhost'; FLUSH PRIVILEGES;")
            self._run_sql("DROP USER 'bkpuser'@'localhost';")

    def ddl_add_drop_invisible_column(self):
        """Add and drop invisible column."""
        print("DDL: Invisible column")
        for _ in range(10):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 ADD COLUMN invisible int DEFAULT 1 invisible first;")
            self._run_sql("UPDATE test.sbtest1 SET invisible = id;")
            self._run_sql("ALTER TABLE test.sbtest1 DROP COLUMN invisible;")

    def ddl_add_drop_blob_column(self):
        """Add and drop blob column."""
        print("DDL: Blob column")
        for _ in range(30):
            if not self._ddl_continue():
                break
            self._run_sql("ALTER TABLE test.sbtest1 ADD COLUMN blob_col blob;")
            self._run_sql("UPDATE test.sbtest1 SET blob_col = c;")
            self._run_sql("UPDATE test.sbtest1 SET blob_col = NULL;")
            self._run_sql("UPDATE test.sbtest1 SET blob_col = id;")
            self._run_sql("UPDATE test.sbtest1 SET blob_col = NULL;")
            self._run_sql("ALTER TABLE test.sbtest1 DROP COLUMN blob_col;")

    def ddl_add_drop_column_instant(self):
        """Add and drop column using INSTANT algorithm."""
        print("DDL: Add/drop column instant")
        for table in ["sbtest1", "sbtest2", "sbtest3", "sbtest4", "sbtest5"]:
            for _ in range(20):
                if not self._ddl_continue():
                    break
                self._run_sql(f"ALTER TABLE test.{table} ADD COLUMN b CHAR(50) NOT NULL DEFAULT '' AFTER k, ALGORITHM=INSTANT;")
                self._run_sql(f"UPDATE test.{table} SET b = k;")
                self._run_sql(f"ALTER TABLE test.{table} DROP COLUMN b, ALGORITHM=INSTANT;")
                self._run_sql(f"TRUNCATE TABLE test.{table};")

    def ddl_add_drop_column_algorithms(self):
        """Add and drop column using different algorithms."""
        print("DDL: Add/drop column with various algorithms")
        algos = [
            ("sbtest1", "ALGORITHM=DEFAULT", "ALGORITHM=DEFAULT"),
            ("sbtest2", "ALGORITHM=INPLACE", "ALGORITHM=INPLACE"),
            ("sbtest3", "ALGORITHM=COPY", "ALGORITHM=COPY"),
            ("sbtest4", "", ""),
            ("sbtest5", "ALGORITHM=INPLACE", "ALGORITHM=COPY"),
        ]
        for table, add_algo, drop_algo in algos:
            for _ in range(20):
                if not self._ddl_continue():
                    break
                add_clause = f", {add_algo}" if add_algo else ""
                drop_clause = f", {drop_algo}" if drop_algo else ""
                self._run_sql(f"ALTER TABLE test.{table} ADD COLUMN b CHAR(50) NOT NULL DEFAULT '' AFTER k{add_clause};")
                self._run_sql(f"UPDATE test.{table} SET b = k;")
                self._run_sql(f"ALTER TABLE test.{table} DROP COLUMN b{drop_clause};")

    def run_pstress_prepare(self, tool_options: str):
        """Run pstress with --prepare to create metadata."""
        print(f"=>Run pstress to prepare metadata: {tool_options}")
        pstress_logdir = os.path.join(self.logdir, "pstress")
        log_file = os.path.join(pstress_logdir, "pstress_prepare.log")
        cmd = [
            os.path.join(self.load_tool_dir, self.pstress_binary),
        ] + tool_options.split() + [
            "--prepare",
            "--exact-initial-records",
            f"--logdir={pstress_logdir}",
            f"--socket={self.socket_path}",
        ]
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: pstress prepare failed. Check {log_file}")
        print("..Metadata created")

    def take_full_backup(self, log_date: str) -> None:
        """Take a single full backup to backup_dir/full."""
        print("=>Taking full backup")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--user=root",
            "--password=",
            "--backup",
            f"--target-dir={self.backup_dir}/full",
            f"-S{self.socket_path}",
            f"--datadir={self.datadir}",
        ] + self.backup_params.split() + ["--register-redo-log-consumer"]
        log_file = os.path.join(self.logdir, f"full_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: Full Backup failed. Please check the log at: {log_file}")
        print(f"..Full backup was successfully created at: {self.backup_dir}/full")

    def take_incremental_backup(
        self, inc_num: int, incremental_basedir: str, log_date: str
    ) -> None:
        """Take one incremental backup."""
        print(f"=>Taking incremental backup: {inc_num}")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--user=root",
            "--password=",
            "--backup",
            f"--target-dir={self.backup_dir}/inc{inc_num}",
            f"{self.xb_opt('incremental-basedir')}={incremental_basedir}",
            f"-S{self.socket_path}",
            f"--datadir={self.datadir}",
        ] + self.backup_params.split() + ["--register-redo-log-consumer"]
        log_file = os.path.join(self.logdir, f"inc{inc_num}_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: Incremental Backup failed. Please check the log at: {log_file}")
        print(f"..Inc backup was successfully created at: {self.backup_dir}/inc{inc_num}")

    def crash_and_save_datadir(self, save_name: str) -> None:
        """Kill the server with SIGKILL and copy datadir to a sibling directory."""
        print("Crash the mysql server")
        if self.mysql_pid:
            try:
                os.kill(self.mysql_pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass
            self.mysql_pid = None
        time.sleep(1)
        crash_save_path = os.path.join(os.path.dirname(self.datadir), save_name)
        if os.path.exists(crash_save_path):
            shutil.rmtree(crash_save_path)
        shutil.copytree(self.datadir, crash_save_path)

    def _run_crash_flow(self, load_options: str, log_date: str) -> None:
        """
        Shared crash test flow: pstress prepare, full backup, crash, incremental backups,
        prepare chain, restore, optional binlog apply, check_tables.
        Assumes backup_params, prepare_params, restore_params, mysqld_options are set and
        initialize_db() has been called (server is running).
        """
        self.run_pstress_prepare(load_options)
        self.run_load(load_options + " --step 2")

        self.take_full_backup(log_date)
        if os.path.exists(f"{self.backup_dir}/full_save"):
            shutil.rmtree(f"{self.backup_dir}/full_save")
        shutil.copytree(f"{self.backup_dir}/full", f"{self.backup_dir}/full_save")
        time.sleep(1)

        self.crash_and_save_datadir("data_crash_save1")
        self.start_server()
        self.run_load(load_options + " --step 3")

        for inc_num in range(1, 5):
            base = f"{self.backup_dir}/full" if inc_num == 1 else f"{self.backup_dir}/inc{inc_num - 1}"
            self.take_incremental_backup(inc_num, base, log_date)
            inc_save = f"{self.backup_dir}/inc{inc_num}_save"
            if os.path.exists(inc_save):
                shutil.rmtree(inc_save)
            shutil.copytree(f"{self.backup_dir}/inc{inc_num}", inc_save)

        self.crash_and_save_datadir("data_crash_save2")
        self.start_server()
        self.run_load(load_options + " --step 4")

        for inc_num in range(5, 9):
            base = f"{self.backup_dir}/inc{inc_num - 1}"
            self.take_incremental_backup(inc_num, base, log_date)
            inc_save = f"{self.backup_dir}/inc{inc_num}_save"
            if os.path.exists(inc_save):
                shutil.rmtree(inc_save)
            shutil.copytree(f"{self.backup_dir}/inc{inc_num}", inc_save)

        self.prepare_crash_backup_chain(8, log_date)

        print("Collecting existing table count")
        orig_data = self.count_rows()

        print("Stopping mysql server and moving data directory")
        self.primary.stop(timeout=MYSQL_SHUTDOWN_TIMEOUT)
        data_orig = os.path.join(
            os.path.dirname(self.datadir),
            f"data_orig_{datetime.now().strftime('%Y%m%d_%H%M%S')}",
        )
        if os.path.exists(data_orig):
            shutil.rmtree(data_orig)
        shutil.move(self.datadir, data_orig)

        print("=>Restoring full backup")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--copy-back",
            f"--target-dir={self.backup_dir}/full",
            f"--datadir={self.datadir}",
        ] + self.restore_params.split()
        log_file = os.path.join(self.logdir, f"res_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: Restore of full backup failed. Please check the log at: {log_file}")
        self.start_server()

        if (
            "binlog-encryption" not in self.mysqld_options
            and "encrypt-binlog" not in self.mysqld_options
            and "skip-log-bin" not in self.mysqld_options
        ):
            print("Check xtrabackup for binlog position")
            binlog_info_file = os.path.join(self.backup_dir, "full/xtrabackup_binlog_info")
            with open(binlog_info_file, "r") as f:
                line = f.readline().strip()
                parts = line.split()
                xb_binlog_file = parts[0] if parts else ""
                xb_binlog_pos = parts[1] if len(parts) > 1 else ""
            print(f"Xtrabackup binlog position: {xb_binlog_file}, {xb_binlog_pos}")
            binlog_path = os.path.join(data_orig, xb_binlog_file)
            binlog_encrypted = os.path.exists(binlog_path) and self._binlog_is_encrypted(binlog_path)
            if binlog_encrypted:
                print(
                    f"Binlog {xb_binlog_file} is encrypted, mysqlbinlog cannot read it: "
                    "binlog not applied, data not compared"
                )
            elif os.path.exists(binlog_path):
                print(f"Applying binlog to restored data starting from {xb_binlog_file}, {xb_binlog_pos}")
                self._replay_binlog(binlog_path, xb_binlog_pos)
            if not binlog_encrypted:
                time.sleep(5)
                print("Collecting table count after restore")
                res_data = self.count_rows()
                if orig_data != res_data:
                    print("ERR: Data changed after restore.")
                    print("Original data:")
                    print(orig_data)
                    print("Restored data:")
                    print(res_data)
                    pytest.fail("Data mismatch after restore")
                print("Data is the same before and after restore: Pass")
        else:
            print("Binlog applying skipped, ignore differences between actual data and restored data")

        self.check_tables()

    def prepare_crash_backup_chain(self, num_incremental: int, log_date: str) -> None:
        """Prepare full backup then incremental 1..num_incremental (last one without --apply-redo-only/--apply-log-only)."""
        print("=>Preparing full backup")
        cmd = self._xtrabackup_cmd_prefix() + [
            "--no-defaults",
            "--prepare",
            self.xb_opt("apply-log-only"),
            f"--target_dir={self.backup_dir}/full",
        ] + self._prepare_args_for_pxb_version(self.prepare_params)
        log_file = os.path.join(self.logdir, f"prepare_full_backup_{log_date}_log")
        result = self.run_command(cmd, check=False, log_file=log_file)
        if result.returncode != 0:
            pytest.fail(f"ERR: Prepare of full backup failed. Please check the log at: {log_file}")

        for i in range(1, num_incremental + 1):
            print(f"=>Preparing incremental backup: {i}")
            if i == num_incremental:
                cmd = self._xtrabackup_cmd_prefix() + [
                    "--no-defaults",
                    "--prepare",
                    f"--target_dir={self.backup_dir}/full",
                    f"{self.xb_opt('incremental-dir')}={self.backup_dir}/inc{i}",
                ] + self._prepare_args_for_pxb_version(self.prepare_params)
            else:
                cmd = self._xtrabackup_cmd_prefix() + [
                    "--no-defaults",
                    "--prepare",
                    self.xb_opt("apply-log-only"),
                    f"--target_dir={self.backup_dir}/full",
                    f"{self.xb_opt('incremental-dir')}={self.backup_dir}/inc{i}",
                ] + self._prepare_args_for_pxb_version(self.prepare_params)
            log_file = os.path.join(self.logdir, f"prepare_inc{i}_backup_{log_date}_log")
            result = self.run_command(cmd, check=False, log_file=log_file)
            if result.returncode != 0:
                pytest.fail(f"ERR: Prepare of incremental backup failed. Please check the log at: {log_file}")

    def run_keyring_plugin_backup(self, page_tracking: bool = False) -> None:
        """
        Run backup with keyring_file plugin (encryption).
        Keyring plugin is not supported in 8.4+. page_tracking: if True, add --page-tracking to backup params.
        """
        if not self.server_version or not self.server_version_normalized:
            self.server_version, self.server_version_normalized = self.get_mysql_version()
        if not self.server_type:
            self.get_mysql_type()

        if self.server_version_normalized >= 80400:
            pytest.skip(
                f"Keyring plugin not supported in 8.4+ (detected version: {self.server_version}, normalized: {self.server_version_normalized})"
            )
        if page_tracking and self.server_version_normalized < 80000:
            pytest.skip("Page Tracking is not supported in MS/PS 5.7")

        self.backup_params = f"--keyring_file_data={self.logdir}/keyring --xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin {CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
        if page_tracking:
            self.backup_params += " --page-tracking"
        self.prepare_params = f"--keyring_file_data={self.logdir}/keyring --xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin {CORE_FILE_OPT}"
        self.restore_params = self.prepare_params

        if self.server_version_normalized >= 80000:
            if self.server_type == "MS":
                self.mysqld_options = f"--early-plugin-load=keyring_file.so --keyring_file_data={self.logdir}/keyring --innodb-undo-log-encrypt --innodb-redo-log-encrypt --default-table-encryption=ON --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --binlog-rotate-encryption-master-key-at-startup --table-encryption-privilege-check=ON --max-connections=5000 --binlog-encryption"
                tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --undo-tbs-sql 0 --no-column-compression"
            else:
                self.mysqld_options = f"--early-plugin-load=keyring_file.so --keyring_file_data={self.logdir}/keyring --innodb-undo-log-encrypt --innodb-redo-log-encrypt --default-table-encryption=ON --innodb_encrypt_online_alter_logs=ON --innodb_temp_tablespace_encrypt=ON --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --encrypt-tmp-files --table-encryption-privilege-check=ON --max-connections=5000"
                tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --undo-tbs-sql 0"
        else:
            if self.server_type == "MS":
                self.mysqld_options = f"--log-bin=binlog --early-plugin-load=keyring_file.so --keyring_file_data={self.logdir}/keyring --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --max-connections=5000"
                tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --undo-tbs-sql 0 --no-ddl --no-column-compression"
            else:
                self.mysqld_options = f"--log-bin=binlog --early-plugin-load=keyring_file.so --keyring_file_data={self.logdir}/keyring --innodb-encrypt-tables=ON --encrypt-binlog --encrypt-tmp-files --innodb-encrypt-online-alter-logs=ON --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --max-connections=5000"
                tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --undo-tbs-sql 0 --no-temp-tables"

        self.initialize_db()
        if page_tracking:
            subprocess.run(
                [
                    os.path.join(self.mysqldir, "bin/mysql"),
                    "-uroot",
                    f"-S{self.socket_path}",
                    "-e",
                    "INSTALL COMPONENT 'file://component_mysqlbackup';",
                ],
                check=True,
            )
        self.run_load(tool_options)
        self.take_backup()
        self.check_tables()

    def run_keyring_component_backup(
        self, page_tracking: bool = False, backup_type: str = "", cloud_params: str = "",
        load_options: str | None = None,
    ) -> None:
        """
        Run backup with keyring_file component (encryption).
        page_tracking: if True, add --page-tracking to backup params.
        backup_type, cloud_params: passed to take_backup() (e.g. "fifo" with the
        xbcloud options of the FIFO tests); default is a normal backup.
        load_options: pstress options to use instead of this method's own.
        """
        if not self.server_version or not self.server_version_normalized:
            self.server_version, self.server_version_normalized = self.get_mysql_version()
        if self.server_version_normalized < 80000:
            pytest.skip("Component not supported in 5.7")
        if not self.server_type:
            self.get_mysql_type()

        self.create_keyring_manifest("component_keyring_file")
        config_file = self.create_keyring_config(
            "keyring_file_component",
            keyring_path=os.path.join(self.logdir, "keyring"),
        )

        self.backup_params = f"--xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin {CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
        if page_tracking:
            self.backup_params += " --page-tracking"
        self.prepare_params = f"{self.backup_params} --component-keyring-config={config_file}"
        self.restore_params = self.prepare_params

        if self.server_type == "MS":
            self.mysqld_options = "--innodb-undo-log-encrypt --innodb-redo-log-encrypt --default-table-encryption=ON --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --binlog-rotate-encryption-master-key-at-startup --table-encryption-privilege-check=ON --max-connections=5000 --binlog-encryption"
            tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds 50 --undo-tbs-sql 0 --no-column-compression"
        else:
            self.mysqld_options = "--innodb-undo-log-encrypt --innodb-redo-log-encrypt --default-table-encryption=ON --innodb_encrypt_online_alter_logs=ON --innodb_temp_tablespace_encrypt=ON --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --encrypt-tmp-files --table-encryption-privilege-check=ON --max-connections=5000"
            tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds 50 --undo-tbs-sql 0"

        self.initialize_db()
        if page_tracking:
            subprocess.run(
                [
                    os.path.join(self.mysqldir, "bin/mysql"),
                    "-uroot",
                    f"-S{self.socket_path}",
                    "-e",
                    "INSTALL COMPONENT 'file://component_mysqlbackup';",
                ],
                check=True,
            )
        self.run_load(load_options if load_options is not None else tool_options)
        self.take_backup(backup_type=backup_type, cloud_params=cloud_params)
        self.check_tables()

    def run_kmip_component_backup(
        self, vault_type: str, backup_type: str = "", cloud_params: str = "",
        load_options: str | None = None,
    ) -> None:
        """
        Run backup with keyring_kmip component for the given vault type.
        Starts the KMIP server for vault_type, creates manifest and config, then runs backup flow.
        backup_type, cloud_params: passed to take_backup() (e.g. "fifo" with the
        xbcloud options of the FIFO tests); default is a normal backup.
        load_options: pstress options to use instead of this method's own.
        """
        if not self.server_version or not self.server_version_normalized:
            self.server_version, self.server_version_normalized = self.get_mysql_version()
        if not self.server_type:
            self.get_mysql_type()

        if self.server_version_normalized < 80000:
            pytest.skip("KMIP component is not supported in MS/PS 5.7")
        if self.server_type == "MS":
            pytest.skip("MS 8.0 does not support keyring kmip for encryption, skipping keyring kmip tests")

        if not KMIPHelper:
            pytest.skip("KMIP helper not available (kmip_helper module)")

        if vault_type not in KMIP_CONFIGS:
            pytest.skip(f"Unknown vault_type '{vault_type}'. Available: {list(KMIP_CONFIGS.keys())}")

        if vault_type == "fortanix" and (
            not os.environ.get("FORTANIX_EMAIL", "").strip() or not os.environ.get("FORTANIX_PASSWORD", "").strip()
        ):
            pytest.skip("Fortanix KMIP requires FORTANIX_EMAIL and FORTANIX_PASSWORD environment variables")

        if not self.kmip_helper:
            self.kmip_helper = KMIPHelper(KMIP_CONFIGS, cert_base_dir=TEST_BASE_DIR)
        if not self.kmip_helper.start_kmip_server(vault_type):
            detail = getattr(self.kmip_helper, "last_error", None) or "unknown"
            pytest.fail(f"Failed to start KMIP server for vault_type={vault_type}. {detail}")

        self.create_keyring_manifest("component_keyring_kmip")
        kmip_cnf_dst = self.create_keyring_config(
            "keyring_kmip_component",
            cert_dir=self.kmip_helper.kmip_config["cert_dir"],
        )

        self.backup_params = f"--xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin {CORE_FILE_OPT}"
        self.prepare_params = f"{self.backup_params} --component-keyring-config={kmip_cnf_dst}"
        self.restore_params = self.prepare_params

        self.mysqld_options = "--innodb-undo-log-encrypt --innodb-redo-log-encrypt --default-table-encryption=ON --innodb_encrypt_online_alter_logs=ON --innodb_temp_tablespace_encrypt=ON --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --encrypt-tmp-files --table-encryption-privilege-check=ON --max-connections=5000"
        tool_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --undo-tbs-sql 0"

        self.initialize_db()
        self.run_load(load_options if load_options is not None else tool_options)
        self.take_backup(backup_type=backup_type, cloud_params=cloud_params)
        self.check_tables()

    def run_kms_component_backup(self, page_tracking: bool = False) -> None:
        """
        Run backup with keyring_kms component (encryption).
        Requires KMS_KEYID, KMS_SECRET_KEY, KMS_AUTH_KEY, KMS_REGION environment variables.
        page_tracking: if True, add --page-tracking to backup params and install component_mysqlbackup.
        """
        if not self.server_version or not self.server_version_normalized:
            self.server_version, self.server_version_normalized = self.get_mysql_version()
        if not self.server_type:
            self.get_mysql_type()

        if self.server_version_normalized < 80000:
            pytest.skip("KMS component is not supported in MS/PS 5.7")
        if self.server_type == "MS":
            pytest.skip("MS 8.0 does not support keyring kms for encryption, skipping keyring kms tests")

        # Validate KMS env vars (read from instance attributes set in __init__ from env)
        if not (self.kms_id and self.kms_auth_key and self.kms_secret_key and self.kms_region):
            pytest.skip(
                "KMS tests require KMS_KEYID, KMS_SECRET_KEY, KMS_AUTH_KEY and KMS_REGION environment variables"
            )

        keyring_path = os.path.join(self.logdir, "keyring_kms")

        try:
            self.create_keyring_manifest("component_keyring_kms")
            config_file = self.create_keyring_config(
                "keyring_kms_component", keyring_path=keyring_path
            )

            self.backup_params = (
                f"--xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin {CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
            )
            if page_tracking:
                self.backup_params += " --page-tracking"
            self.prepare_params = f"{self.backup_params} --component-keyring-config={config_file}"
            self.restore_params = self.prepare_params

            self.mysqld_options = (
                "--innodb-undo-log-encrypt --innodb-redo-log-encrypt --default-table-encryption=ON "
                "--innodb_encrypt_online_alter_logs=ON --innodb_temp_tablespace_encrypt=ON --log-slave-updates "
                "--gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON "
                "--binlog_checksum=CRC32 --encrypt-tmp-files --table-encryption-privilege-check=ON --max-connections=5000"
            )
            tool_options = (
                f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} "
                f"--seconds {self.seconds} --undo-tbs-sql 0"
            )

            self.initialize_db()
            if page_tracking:
                subprocess.run(
                    [
                        os.path.join(self.mysqldir, "bin/mysql"),
                        "-uroot",
                        f"-S{self.socket_path}",
                        "-e",
                        "INSTALL COMPONENT 'file://component_mysqlbackup';",
                    ],
                    check=True,
                )
            self.run_load(tool_options)
            self.take_backup()
            self.check_tables()
        finally:
            self.cleanup_keyring_configs()

    def run_crash_tests_pstress(self, storage_engine: str, page_tracking: bool) -> None:
        """
        Run crash tests with pstress: crash server during load, then backup/restore and verify.
        storage_engine: 'innodb' or 'rocksdb'
        page_tracking: if True, enable page-tracking and component_mysqlbackup.
        """
        if self.load_tool != "pstress":
            pytest.skip("Crash tests require load_tool=pstress")

        # Set options based on storage engine
        if storage_engine == "rocksdb":
            result = subprocess.run(
                [os.path.join(self.mysqldir, "bin/mysqld"), "--version"],
                capture_output=True,
                text=True,
                check=True,
            )
            if "5.7" in result.stdout:
                pytest.skip("Rocksdb backup is not supported in MS/PS 5.7")
            if "MySQL Community Server" in result.stdout:
                pytest.skip("RocksDB is unsupported in MS")
            self.mysqld_options = "--log-bin=binlog --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --max-connections=5000"
            self.backup_params = f"{CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
            self.prepare_params = f"{CORE_FILE_OPT}"
            self.restore_params = ""
            load_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --no-encryption --engine=rocksdb --no-fk-tables"
        else:
            self.mysqld_options = "--log-bin=binlog --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --max-connections=5000"
            self.backup_params = f"{CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
            self.prepare_params = f"{CORE_FILE_OPT}"
            self.restore_params = ""
            load_options = ""  # set after initialize_db() when server_type is known

        if page_tracking:
            result = subprocess.run(
                [os.path.join(self.mysqldir, "bin/mysqld"), "--version"],
                capture_output=True,
                text=True,
                check=True,
            )
            if "5.7" in result.stdout:
                pytest.skip("Page Tracking is not supported in MS/PS 5.7")
            print("Running test with page tracking enabled")
            self.backup_params = self.backup_params + " --page-tracking"

        if os.path.exists(self.backup_dir):
            shutil.rmtree(self.backup_dir)
        os.makedirs(self.backup_dir)
        log_date = datetime.now().strftime("%Y%m%d_%H%M%S")

        self.initialize_db()

        if storage_engine == "innodb":
            if self.server_type == "MS":
                load_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --no-encryption --undo-tbs-sql 0 --no-column-compression"
            else:
                load_options = f"--tables {self.num_tables} --records {self.table_size} --threads {self.threads} --seconds {self.seconds} --no-encryption --undo-tbs-sql 0"

        if storage_engine == "rocksdb":
            result = subprocess.run(
                [
                    os.path.join(self.mysqldir, "bin/ps-admin"),
                    "--enable-rocksdb",
                    "-uroot",
                    f"-S{self.socket_path}",
                ],
                capture_output=True,
                text=True,
                check=False,
            )
            if result.returncode != 0:
                pytest.fail(
                    f"ps-admin --enable-rocksdb failed (rc={result.returncode})\n"
                    f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
                )
            subprocess.run(
                [
                    os.path.join(self.mysqldir, "bin/mysql"),
                    "-uroot",
                    f"-S{self.socket_path}",
                    "-e",
                    "CREATE DATABASE IF NOT EXISTS test",
                ],
                check=False,
            )

        if page_tracking:
            subprocess.run(
                [
                    os.path.join(self.mysqldir, "bin/mysql"),
                    "-uroot",
                    f"-S{self.socket_path}",
                    "-e",
                    "INSTALL COMPONENT 'file://component_mysqlbackup';",
                ],
                check=True,
            )

        self._run_crash_flow(load_options, log_date)

    def run_crash_tests_pstress_encrypted(
        self, page_tracking: bool, vault_type: str | None = None
    ) -> None:
        """
        Run crash tests with pstress and encryption (keyring_file or keyring_kmip).
        When vault_type is None, use keyring_file component; otherwise use keyring_kmip
        for the given vault type. Optionally enable page_tracking.
        """
        if self.load_tool != "pstress":
            pytest.skip("Crash tests require load_tool=pstress")

        if not self.server_version or not self.server_version_normalized:
            self.server_version, self.server_version_normalized = self.get_mysql_version()
        if not self.server_type:
            self.get_mysql_type()

        if self.server_version_normalized < 80000:
            pytest.skip("Encrypted crash tests require 8.0+ (component keyring)")

        # Seconds for encrypted crash test (shell uses 50)
        crash_seconds = 50
        load_options_base = (
            f"--tables {self.num_tables} --records {self.table_size} "
            f"--threads {self.threads} --seconds {crash_seconds} --undo-tbs-sql 0"
        )
        if self.server_type == "MS":
            load_options_base += " --no-column-compression --no-temp-tables"
        keyring_config_file: str | None = None

        try:
            if vault_type is None:
                # keyring_file
                print("Testing keyring_file (encrypted crash)...")
                self.create_keyring_manifest("component_keyring_file")
                keyring_config_file = self.create_keyring_config(
                    "keyring_file_component",
                    keyring_path=os.path.join(self.logdir, "keyring"),
                )
                self.backup_params = (
                    f"--xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin "
                    f"{CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
                )
                if page_tracking:
                    self.backup_params += " --page-tracking"
                self.prepare_params = (
                    f"{self.backup_params} --component-keyring-config={keyring_config_file}"
                )
                self.restore_params = self.prepare_params
                if self.server_type == "MS":
                    self.mysqld_options = (
                        "--innodb-undo-log-encrypt --innodb-redo-log-encrypt "
                        "--default-table-encryption=ON --log-slave-updates --gtid-mode=ON "
                        "--enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON "
                        "--binlog_checksum=CRC32 --binlog-rotate-encryption-master-key-at-startup "
                        "--table-encryption-privilege-check=ON --max-connections=5000 --binlog-encryption"
                    )
                else:
                    self.mysqld_options = (
                        "--innodb-undo-log-encrypt --innodb-redo-log-encrypt "
                        "--default-table-encryption=ON --innodb_encrypt_online_alter_logs=ON "
                        "--innodb_temp_tablespace_encrypt=ON --log-slave-updates --gtid-mode=ON "
                        "--enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON "
                        "--binlog_checksum=CRC32 --encrypt-tmp-files "
                        "--table-encryption-privilege-check=ON --max-connections=5000"
                    )
            else:
                # keyring_kmip
                if self.server_type == "MS":
                    pytest.skip(
                        "MS 8.0 does not support keyring kmip for encryption, skipping"
                    )
                if not KMIPHelper:
                    pytest.skip("KMIP helper not available (kmip_helper module)")
                if vault_type not in KMIP_CONFIGS:
                    pytest.skip(
                        f"Unknown vault_type '{vault_type}'. "
                        f"Available: {list(KMIP_CONFIGS.keys())}"
                    )
                if vault_type == "fortanix" and (
                    not os.environ.get("FORTANIX_EMAIL", "").strip()
                    or not os.environ.get("FORTANIX_PASSWORD", "").strip()
                ):
                    pytest.skip(
                        "Fortanix KMIP requires FORTANIX_EMAIL and FORTANIX_PASSWORD"
                    )
                print(f"Testing keyring_kmip with vault {vault_type} (encrypted crash)...")
                if not self.kmip_helper:
                    self.kmip_helper = KMIPHelper(KMIP_CONFIGS, cert_base_dir=TEST_BASE_DIR)
                if not self.kmip_helper.start_kmip_server(vault_type):
                    detail = getattr(self.kmip_helper, "last_error", None) or "unknown"
                    pytest.fail(
                        f"Failed to start KMIP server for vault_type={vault_type}. {detail}"
                    )
                self.create_keyring_manifest("component_keyring_kmip")
                keyring_config_file = self.create_keyring_config(
                    "keyring_kmip_component",
                    cert_dir=self.kmip_helper.kmip_config["cert_dir"],
                )
                self.backup_params = (
                    f"--xtrabackup-plugin-dir={self.xtrabackup_dir}/../lib/plugin "
                    f"{CORE_FILE_OPT} --lock-ddl={self.lock_ddl}"
                )
                if page_tracking:
                    self.backup_params += " --page-tracking"
                self.prepare_params = (
                    f"{self.backup_params} --component-keyring-config={keyring_config_file}"
                )
                self.restore_params = self.prepare_params
                self.mysqld_options = (
                    "--innodb-undo-log-encrypt --innodb-redo-log-encrypt "
                    "--default-table-encryption=ON --innodb_encrypt_online_alter_logs=ON "
                    "--innodb_temp_tablespace_encrypt=ON --log-slave-updates --gtid-mode=ON "
                    "--enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON "
                    "--binlog_checksum=CRC32 --encrypt-tmp-files "
                    "--table-encryption-privilege-check=ON --max-connections=5000"
                )

            if os.path.exists(self.backup_dir):
                shutil.rmtree(self.backup_dir)
            os.makedirs(self.backup_dir)
            log_date = datetime.now().strftime("%Y%m%d_%H%M%S")

            self.initialize_db()

            if page_tracking and self.server_version_normalized >= 80000:
                print("Running test with page tracking enabled")
                subprocess.run(
                    [
                        os.path.join(self.mysqldir, "bin/mysql"),
                        "-uroot",
                        f"-S{self.socket_path}",
                        "-e",
                        "INSTALL COMPONENT 'file://component_mysqlbackup';",
                    ],
                    check=True,
                )

            self._run_crash_flow(load_options_base, log_date)
        finally:
            self.cleanup_keyring_configs()

    def count_rows(self, database: str = "test") -> str:
        """Count rows and checksums of all tables in a database."""
        result = subprocess.run(
            [
                os.path.join(self.mysqldir, "bin/mysql"),
                "-uroot",
                f"-S{self.socket_path}",
                "-Bse",
                f"SHOW TABLES FROM {database};",
            ],
            capture_output=True,
            text=True,
            check=True,
        )
        tables = result.stdout.strip().split("\n")
        output = []

        for table in tables:
            if table:
                # Row count
                result = subprocess.run(
                    [
                        os.path.join(self.mysqldir, "bin/mysql"),
                        "-uroot",
                        f"-S{self.socket_path}",
                        "-Bse",
                        f"select count(*) from {database}.{table}",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                output.append(f"Row count for {database}.{table}: {result.stdout.strip()}")

                # Checksum
                result = subprocess.run(
                    [
                        os.path.join(self.mysqldir, "bin/mysql"),
                        "-uroot",
                        f"-S{self.socket_path}",
                        "-Bse",
                        f"checksum table {database}.{table}",
                    ],
                    capture_output=True,
                    text=True,
                    check=True,
                )
                parts = result.stdout.strip().split()
                if len(parts) >= 2:
                    output.append(f"Checksum of table {database}.{table}: {parts[1]}")

        return "\n".join(output)

    def check_tables(
        self,
        socket_path: str | None = None,
        basedir: str | None = None,
        database: str = "test",
    ):
        """Check table integrity; by default targets the primary.

        When ``socket_path`` is given, the check is dispatched to the matching
        :class:`MySQLServer` (primary or one of the replicas).  ``basedir`` is
        accepted for backward compatibility but is not required: each
        ``MySQLServer`` already knows its own ``basedir``.
        """
        if socket_path is not None:
            for server in (self.primary, *self.replicas):
                if server.socket_path == socket_path:
                    server.check_tables(database=database)
                    return
            # Fallback: unknown socket; build a temporary server-like shim.
            shim = MySQLServer(
                name="adhoc",
                datadir="",
                socket_path=socket_path,
                port=0,
                basedir=basedir or self.mysqldir,
                error_log="",
                logdir=self.logdir,
            )
            shim.check_tables(database=database)
            return
        self.primary.check_tables(database=database)

    def cleanup(self):
        """Cleanup function."""
        print("\n################################## CleanUp #######################################")

        # Destroy replicas first (stop mysqld + remove each datadir).
        replica_datadirs = [replica.datadir for replica in self.replicas]
        for replica in list(self.replicas):
            try:
                replica.destroy()
            except Exception as exc:  # noqa: BLE001
                print(f"  Ignoring error destroying replica '{replica.name}': {exc}")
        self.replicas.clear()

        # Destroy the primary (stop mysqld + remove its datadir).
        try:
            self.primary.destroy()
        except Exception as exc:  # noqa: BLE001
            print(f"  Ignoring error destroying primary: {exc}")

        print("Killing any previously running mysqld process")

        # Kill leftover mysqld processes of this helper only (matched by
        # datadir): other suites' servers on the same host must survive.
        own_datadirs = {f"--datadir={d}" for d in [self.primary.datadir, *replica_datadirs]}
        for proc in psutil.process_iter(["pid", "name", "cmdline"]):
            try:
                if "mysqld" in proc.info["name"].lower():
                    cmdline = proc.info.get("cmdline") or []
                    if own_datadirs.intersection(cmdline):
                        proc.kill()
                        proc.wait()
            except (psutil.NoSuchProcess, psutil.AccessDenied):
                pass

        if self.mysql_pid:
            try:
                os.kill(self.mysql_pid, signal.SIGKILL)
            except (ProcessLookupError, OSError):
                pass

        if os.path.exists(self.datadir):
            print("=>Found previously existing data directory")
            shutil.rmtree(self.datadir)
            print("..Deleted")

        # Clean crash-test save directories (siblings of datadir)
        for name in ("data_crash_save1", "data_crash_save2"):
            crash_save = os.path.join(os.path.dirname(self.datadir), name)
            if os.path.exists(crash_save):
                print(f"=>Removing {crash_save}")
                shutil.rmtree(crash_save)
                print("..Deleted")
        try:
            for entry in os.listdir(os.path.dirname(self.datadir)):
                if entry.startswith("data_orig_"):
                    path = os.path.join(os.path.dirname(self.datadir), entry)
                    if os.path.isdir(path):
                        shutil.rmtree(path)
                        print(f"..Removed {path}")
        except OSError:
            pass

        # The test's backup directory holds the last full/incremental backups
        # and the moved-aside original datadir (data_orig_*), each about the
        # size of the datadir. Left behind by every test, they filled the 30G
        # CI agents mid-suite (ENOSPC). Logs are in logdir and are kept.
        if os.path.isdir(self.backup_dir):
            if KEEP_BACKUPS:
                print(f"=>Keeping backup directory (KEEP_BACKUPS={KEEP_BACKUPS_MODE}): {self.backup_dir}")
            else:
                print(f"=>Removing backup directory: {self.backup_dir}")
                shutil.rmtree(self.backup_dir, ignore_errors=True)

        # Sweep any leftover component-keyring manifest + config files. Covers
        # all four cnf variants (file/vault/kmip/kms), strictly more thorough
        # than the previous file/kms-only inline sweep here.
        self.cleanup_keyring_configs()

        if os.path.exists(os.path.join(self.logdir, "keyfile")):
            print("=>Found older keyring_component keyfile in lib/plugin directory")
            os.remove(os.path.join(self.logdir, "keyfile"))
            print("..Deleted")

        if os.path.exists(os.path.join(self.logdir, "keyring_kms")):
            print("=>Found older keyring_kms file in backuplogs directory")
            os.remove(os.path.join(self.logdir, "keyring_kms"))
            print("..Deleted")

        # Cleanup KMIP containers
        print("Checking for previously started containers...")
        if KMIPHelper:
            if not self.kmip_helper:
                self.kmip_helper = KMIPHelper(KMIP_CONFIGS)
            self.kmip_helper.get_kmip_container_names()
            containers_found = False

            for name in self.kmip_helper.kmip_container_names:
                result = subprocess.run(
                    ["docker", "ps", "-aq", "--filter", f"name={name}"],
                    capture_output=True,
                    text=True,
                    check=False,
                )
                if result.stdout.strip():
                    containers_found = True
                    break

            if containers_found:
                print("Killing previously started containers if any...")
                for name in self.kmip_helper.kmip_container_names:
                    self.kmip_helper.cleanup_existing_container(name)

            # Drop the per-run Fortanix app so unique-named apps don't accumulate.
            try:
                self.kmip_helper.cleanup_fortanix()
            except Exception as exc:  # noqa: BLE001
                print(f"  Ignoring Fortanix app cleanup error: {exc}")

        # Stop vault server and cleanup vault directory.
        # vault_test_setup.sh creates everything under $HOME/vault as the
        # current user (pxbtest), so a plain rmtree is sufficient and avoids
        # hanging on `sudo` when the user has no NOPASSWD entry (notably on
        # Debian where sudo, without `requiretty`, blocks on /dev/tty instead
        # of failing fast like on RHEL).
        self.stop_vault_server()
        vault_dir = os.path.join(HOME, "vault")
        if os.path.exists(vault_dir) and HOME:
            print("Cleaning up vault directory...")
            shutil.rmtree(vault_dir, ignore_errors=True)
