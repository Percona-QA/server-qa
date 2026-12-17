#!/usr/bin/env python3
"""
This script tests backups streamed to S3 storage through the xbstream FIFO data
sink (``--fifo-streams``/``--fifo-dir`` of xtrabackup, xbcloud and xbstream,
PXB >= 8.0.33-28), with a local SeaweedFS container as the S3 server.
Rewrite of xbstream_fifo_test.sh (now in old/).
The load is the bash script's: sysbench oltp_read_write for tests 1-3 and
pstress for tests 4-7 (LOAD_TOOL is ignored).
Assumption: PS and PXB are already installed as tarballs, sysbench and pstress
are installed and Docker is available.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

import pytest

from test_helper import (
    CORE_FILE_OPT,
    FIFO_PARALLEL,
    FIFO_STREAMS,
    KMIP_CONFIGS,
    TEST_BASE_DIR,
    XTRABACKUP_DIR,
    BackupTestHelper,
    banner_for_test,
)

# Local SeaweedFS S3 server, as started by the bash script. The S3 gateway
# listens on 8333 in the container and is published on SEAWEEDFS_PORT.
SEAWEEDFS_CONTAINER = os.environ.get("SEAWEEDFS_CONTAINER", "seaweedfs")
SEAWEEDFS_IMAGE = os.environ.get("SEAWEEDFS_IMAGE", "chrislusf/seaweedfs:latest")
SEAWEEDFS_PORT = int(os.environ.get("SEAWEEDFS_PORT", "9000"))
SEAWEEDFS_DIR = os.environ.get("SEAWEEDFS_DIR", os.path.join(os.path.expanduser("~"), "seaweedfs"))
SEAWEEDFS_READY_TIMEOUT = int(os.environ.get("SEAWEEDFS_READY_TIMEOUT", "20"))
SEAWEEDFS_S3_PORT = 8333
S3_ACCESS_KEY = "admin"
S3_SECRET_KEY = "password"
S3_BUCKET = os.environ.get("FIFO_S3_BUCKET", "my-bucket")
# --parallel for xbcloud put/get and for xtrabackup --backup (the bash script used 64).
XBCLOUD_PARALLEL = 64
BACKUP_PARALLEL = FIFO_PARALLEL

# One test per vault type in KMIP_CONFIGS, as in inc_backup_load_tests.py.
VAULT_TYPES = list(KMIP_CONFIGS.keys())


# ============================================================================
# SeaweedFS
# ============================================================================

def _docker(*args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(["docker", *args], capture_output=True, text=True, check=check)


def _seaweedfs_state() -> str | None:
    """Return "running", "stopped", or None when there is no SeaweedFS container.

    Raises RuntimeError when ``docker ps`` fails (daemon down, no access to
    the Docker socket, ...): its empty output must not be taken for "no
    container", or start_seaweedfs() would wipe SEAWEEDFS_DIR/data that an
    existing container may be using.
    """
    names = _docker("ps", "-a", "--filter", f"name=^{SEAWEEDFS_CONTAINER}$", "--format", "{{.Names}} {{.State}}")
    if names.returncode != 0:
        raise RuntimeError(
            f"docker ps failed (exit code {names.returncode}): {(names.stderr or names.stdout).strip()}"
        )
    for line in names.stdout.splitlines():
        name, _, state = line.partition(" ")
        if name == SEAWEEDFS_CONTAINER:
            return "running" if state == "running" else "stopped"
    return None


def _seaweedfs_ready() -> bool:
    """Whether the S3 gateway answers HTTP. SeaweedFS has no health endpoint,
    so any HTTP response (an error status included) counts as ready."""
    try:
        urllib.request.urlopen(f"http://localhost:{SEAWEEDFS_PORT}/", timeout=1)
        return True
    except urllib.error.HTTPError:
        return True
    except (urllib.error.URLError, OSError):
        return False


def start_seaweedfs() -> bool:
    """Start the SeaweedFS S3 server like the bash script's start_seaweedfs().

    Reuses a running container, starts a stopped one, or creates a new one
    with an empty data directory and the admin/password S3 identity.
    Returns True when this call started the container (so the caller stops it).
    """
    try:
        state = _seaweedfs_state()
    except RuntimeError as exc:
        pytest.fail(f"ERR: Cannot check for an existing SeaweedFS container: {exc}")
    started = state != "running"
    if state == "running":
        print("SeaweedFS is already running.")
    elif state == "stopped":
        print("Found stopped SeaweedFS container. Starting it...")
        result = _docker("start", SEAWEEDFS_CONTAINER)
        if result.returncode != 0:
            pytest.fail(f"ERR: docker start {SEAWEEDFS_CONTAINER} failed: {result.stderr.strip()}")
    else:
        data_dir = os.path.join(SEAWEEDFS_DIR, "data")
        shutil.rmtree(data_dir, ignore_errors=True)
        os.makedirs(data_dir, exist_ok=True)
        s3_config = os.path.join(SEAWEEDFS_DIR, "s3.json")
        with open(s3_config, "w", encoding="utf-8") as f:
            json.dump({"identities": [{
                "name": "admin",
                "credentials": [{"accessKey": S3_ACCESS_KEY, "secretKey": S3_SECRET_KEY}],
                "actions": ["Admin", "Read", "Write"],
            }]}, f, indent=2)
        print("No SeaweedFS container found. Creating and starting one...")
        result = _docker(
            "run", "-d", "-p", f"{SEAWEEDFS_PORT}:{SEAWEEDFS_S3_PORT}", "--name", SEAWEEDFS_CONTAINER,
            "-v", f"{data_dir}:/data", "-v", f"{s3_config}:/etc/seaweedfs/s3.json",
            SEAWEEDFS_IMAGE, "server", "-s3", f"-s3.port={SEAWEEDFS_S3_PORT}",
            "-s3.config=/etc/seaweedfs/s3.json", "-dir=/data",
        )
        if result.returncode != 0:
            pytest.fail(f"ERR: Could not start the SeaweedFS container: {result.stderr.strip()}")

    print("Waiting for SeaweedFS to become ready", end="", flush=True)
    for _ in range(SEAWEEDFS_READY_TIMEOUT):
        if _seaweedfs_ready():
            print("\n..SeaweedFS is ready!")
            return started
        print(".", end="", flush=True)
        time.sleep(1)
    logs = _docker("logs", SEAWEEDFS_CONTAINER)
    # This fails the cloud_params fixture before its yield, so its teardown
    # does not run: stop a container started here now, or it keeps the port.
    release_seaweedfs(started)
    pytest.fail(f"ERR: SeaweedFS failed to become ready in {SEAWEEDFS_READY_TIMEOUT}s.\n"
                f"{logs.stdout}{logs.stderr}")
    return started


def stop_seaweedfs() -> None:
    try:
        running = _seaweedfs_state() == "running"
    except RuntimeError as exc:
        print(f"Warning: cannot check the SeaweedFS container, not stopping it: {exc}")
        return
    if running:
        print("Stopping SeaweedFS container...")
        _docker("stop", SEAWEEDFS_CONTAINER)


def release_seaweedfs(started: bool) -> None:
    """Stop the container if ``started`` (this module started it), unless KEEP_SEAWEEDFS=1."""
    if started and os.environ.get("KEEP_SEAWEEDFS") != "1":
        stop_seaweedfs()


def seaweedfs_cloud_params() -> str:
    """xbcloud options for the local SeaweedFS bucket (the same as the bash script).

    take_backup(backup_type="fifo") adds --fifo-streams/--fifo-dir itself.
    """
    return (
        f"--storage=s3 --s3-endpoint=http://localhost:{SEAWEEDFS_PORT} "
        f"--s3-access-key={S3_ACCESS_KEY} --s3-secret-key={S3_SECRET_KEY} "
        f"--s3-bucket={S3_BUCKET} --parallel={XBCLOUD_PARALLEL}"
    )


# ============================================================================
# Load, as in xbstream_fifo_test.sh: sysbench for tests 1-3, pstress for 4-7
# ============================================================================

# Tests 1-3: "oltp_insert prepare" of 500 tables x 1000 rows, then
# "oltp_read_write" with 10 threads for 60 seconds in the background.
SYSBENCH_TABLES = 500
SYSBENCH_ROWS = 1000
SYSBENCH_THREADS = 10
SYSBENCH_SECONDS = 60
# Test 4: partitioned tables only, no encryption.
PSTRESS_PARTITION_OPTIONS = "--tables 150 --records 1000 --seconds 120 --threads 10 --no-encryption --only-partition-tables"
# Tests 5-7: server with a keyring, pstress creates encrypted tables.
PSTRESS_ENCRYPTED_OPTIONS = "--tables 500 --records 1000 --seconds 120 --threads 10"
# Test 7 let pstress run this long before the backup.
ENCRYPTED_BACKUP_DELAY = 60
# --innodb-open-files for --prepare with PXB 9.7, unless XTRABACKUP_PREPARE_OPEN_FILES
# is set: more than the 500 sysbench tables plus the system tablespaces.
# TODO(PXB-4003): remove once PXB 9.7 is fixed (https://perconadev.atlassian.net/browse/PXB-4003).
# With the default 300, prepare of an incremental backup with more tablespaces
# (504 here) deadlocks in redo apply: Fil_shard::open_file() waits in
# wait_while_ios_in_progress() for page reads whose completion
# (recv_recover_page) waits for the recovery mutex open_file()'s caller holds
# ("Trying to open a file for N seconds. Configuration only allows for 300
# open files"). PXB 8.4.0-8 prepares the same backup fine.
PXB97_PREPARE_OPEN_FILES = 2048


# ============================================================================
# Fixtures
# ============================================================================

@pytest.fixture(scope="module")
def fifo_supported():
    """Skip the module unless this xtrabackup has the FIFO data sink (PXB >= 8.0.33-28).

    Skips only after a successful probe: if ``xtrabackup --help`` fails
    (missing shared library, crash) without listing ``--fifo-streams``, the
    test fails with its output instead of silently skipping the whole suite.
    The option in the output is enough, whatever the exit code of --help.
    """
    xtrabackup = os.path.join(XTRABACKUP_DIR, "xtrabackup")
    try:
        result = subprocess.run([xtrabackup, "--help"], capture_output=True, text=True, check=False)
    except OSError as exc:
        pytest.fail(f"ERR: Cannot run {xtrabackup}: {exc}")
    output = (result.stdout or "") + (result.stderr or "")
    if "--fifo-streams" in output:
        return
    if result.returncode != 0:
        pytest.fail(f"ERR: {xtrabackup} --help failed (exit code {result.returncode}):\n{output}")
    pytest.skip(f"{xtrabackup} has no --fifo-streams option (xbstream FIFO data sink needs PXB >= 8.0.33-28)")


@pytest.fixture(scope="module")
def cloud_params(fifo_supported):
    """Start SeaweedFS once for the module and return the xbcloud options for it.

    The container is stopped after the last test if this module started it
    (set KEEP_SEAWEEDFS=1 to leave it running).
    """
    if not shutil.which("docker"):
        pytest.skip("docker is required to run the SeaweedFS S3 server")
    started = start_seaweedfs()
    yield seaweedfs_cloud_params()
    release_seaweedfs(started)


@pytest.fixture(scope="function")
def test_helper(request, cloud_params):
    """Create a test helper instance for each test (sysbench; the pstress tests switch with _use_pstress())."""
    test_name = request.node.name if hasattr(request, "node") else None
    with banner_for_test(test_name):
        if os.environ.get("LOAD_TOOL"):
            print(f"LOAD_TOOL={os.environ['LOAD_TOOL']} ignored: like the bash script, "
                  "tests 1-3 use sysbench and tests 4-7 use pstress")
        helper = BackupTestHelper(
            test_name=test_name, load_tool="sysbench",
            num_tables=SYSBENCH_TABLES, table_size=SYSBENCH_ROWS, seconds=SYSBENCH_SECONDS,
        )
        helper.server_version, helper.server_version_normalized = helper.get_mysql_version()
        helper.xtrabackup_version, helper.xtrabackup_version_normalized = helper.get_xtrabackup_version()
        # TODO(PXB-4003): workaround for the PXB 9.7 prepare deadlock, see PXB97_PREPARE_OPEN_FILES.
        if (helper.prepare_open_files is None
                and helper.xtrabackup_version_normalized >= helper.normalize_xtrabackup_version("9.7.0")):
            helper.prepare_open_files = PXB97_PREPARE_OPEN_FILES
            print(f"PXB {helper.xtrabackup_version}: --prepare with --innodb-open-files={PXB97_PREPARE_OPEN_FILES} "
                  "(workaround for PXB-4003, the PXB 9.7 prepare deadlock above 300 tablespaces; "
                  "XTRABACKUP_PREPARE_OPEN_FILES overrides it)")
        # Verify every restore with per-table CHECK TABLE, COUNT(*) and
        # CHECKSUM TABLE (no pt-table-checksum needed).
        helper.detailed_verify = True
        print(f"xbstream FIFO streams: {helper.fifo_streams}, S3 server: SeaweedFS on port {SEAWEEDFS_PORT}")
        yield helper
        if os.environ.get("DISABLE_CLEANUP") != "1":
            helper.cleanup()


@pytest.fixture(scope="function", autouse=True)
def setup_logdir(test_helper):
    """Setup log directory."""
    os.makedirs(test_helper.logdir, exist_ok=True)
    pstress_logdir = os.path.join(test_helper.logdir, "pstress")
    if os.path.exists(pstress_logdir):
        shutil.rmtree(pstress_logdir)
    os.makedirs(pstress_logdir)


# ============================================================================
# Helpers
# ============================================================================

def _default_mysqld_options() -> str:
    return "--log-bin=binlog --log-slave-updates --gtid-mode=ON --enforce-gtid-consistency --binlog-format=row --master_verify_checksum=ON --binlog_checksum=CRC32 --max-connections=5000"


def _backup_params(test_helper, extra: str = "", parallel: bool = True) -> str:
    """xtrabackup --backup options. The bash script used --parallel=64 for its full backups only."""
    params = f"{CORE_FILE_OPT} --lock-ddl={test_helper.lock_ddl}"
    if parallel:
        params = f"--parallel={BACKUP_PARALLEL} {params}"
    return f"{extra} {params}" if extra else params


def _require_sysbench() -> None:
    if not shutil.which("sysbench"):
        pytest.fail("ERROR: sysbench is not installed (tests 1-3 load data with sysbench)")


def _sysbench_read_write(test_helper) -> subprocess.Popen:
    """Start sysbench oltp_read_write in the background, as the bash script did.

    --table-size keeps the updated/deleted/re-inserted ids within the prepared
    rows (the bash script left it at sysbench's default of 10000). Returns the
    process, for _check_sysbench() once the backups are done.
    """
    print(f"=>Run sysbench oltp_read_write ({SYSBENCH_THREADS} threads, {SYSBENCH_SECONDS}s)")
    cmd = [
        "sysbench", "/usr/share/sysbench/oltp_read_write.lua",
        "--mysql-db=test", "--mysql-user=root", "--db-driver=mysql",
        f"--mysql-socket={test_helper.socket_path}",
        f"--threads={SYSBENCH_THREADS}", f"--tables={test_helper.num_tables}",
        f"--table-size={test_helper.table_size}", f"--time={SYSBENCH_SECONDS}",
        "--report-interval=1", "--events=1870000000", "--db-ps-mode=disable", "run",
    ]
    return test_helper.run_command(cmd, check=False, background=True,
                                   log_file=os.path.join(test_helper.logdir, "sysbench_run.log"))


def _check_sysbench(test_helper, proc: subprocess.Popen) -> None:
    """Fail if the background sysbench load did not run to its end.

    Without this, a sysbench that aborted early (lost connection, SQL error)
    would go unnoticed and the test would pass having backed up idle tables.
    take_backup() waits for the load to finish before its restore, so sysbench
    has normally exited by now; it gets SYSBENCH_SECONDS more at most.
    """
    log = os.path.join(test_helper.logdir, "sysbench_run.log")
    try:
        rc = proc.wait(timeout=SYSBENCH_SECONDS)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
        pytest.fail(f"ERR: sysbench oltp_read_write still running long after the backups (killed). Log: {log}")
    if rc != 0:
        try:
            with open(log, encoding="utf-8", errors="replace") as f:
                tail = "".join(f.readlines()[-15:])
        except OSError:
            tail = ""
        pytest.fail(f"ERR: sysbench oltp_read_write exited with code {rc}, so the backups did not run "
                    f"under the intended load. Log: {log}\n{tail}")
    print("..sysbench oltp_read_write load completed successfully")


def _init_sysbench(test_helper, backup_params: str) -> subprocess.Popen:
    """Tests 1-3: server without keyring, sysbench prepare, then the read/write load (returned)."""
    _require_sysbench()
    test_helper.mysqld_options = _default_mysqld_options()
    test_helper.backup_params = backup_params
    test_helper.prepare_params = CORE_FILE_OPT
    test_helper.restore_params = ""
    test_helper.initialize_db()
    return _sysbench_read_write(test_helper)


def _use_pstress(test_helper) -> None:
    """Switch a test to pstress (tests 4-7).

    pstress creates tables without a primary key at random, and their row
    events do not always replay (ERROR 1032), so these tests do not replay
    the binlog: the restore is checked with CHECK TABLE on every table (the
    bash script only checked that the server started).
    """
    test_helper.load_tool = "pstress"
    test_helper.replay_binlog = False


def _pstress_options(test_helper, options: str) -> str:
    if test_helper.server_type == "MS":
        options += " --no-column-compression"
    return options


def _restored_query(test_helper, sql: str) -> list[str]:
    """Rows (tab-separated lines, no header) of ``sql`` on the restored server; fail the test on an error."""
    result = subprocess.run(
        [os.path.join(test_helper.mysqldir, "bin/mysql"), "-uroot", f"-S{test_helper.socket_path}", "-BNe", sql],
        capture_output=True, text=True, check=False,
    )
    if result.returncode != 0:
        pytest.fail(f"ERR: Query on the restored server failed: {sql}\n{(result.stderr or result.stdout).strip()}")
    return [line for line in result.stdout.splitlines() if line.strip()]


def _check_restored_pstress_data(test_helper, partitioned: bool = False, encrypted: bool = False) -> None:
    """Fail unless the restored server has the pstress data the test is about (tests 4-7).

    The pstress tests do not replay the binlog, so the restore is otherwise
    only checked with CHECK TABLE, which passes on an empty database: a
    pstress that exited before creating tables would go unnoticed. Requires
    at least one table in ``test`` and at least one of them with rows, plus,
    if asked, a partitioned table (``partitioned``) or an encrypted one
    (``encrypted``). "At least one" because pstress drops and recreates
    tables while it runs. Checked on the restored server, after the restore:
    the full backup may start before pstress has loaded much, and what counts
    is that the backup chain brought the data in.
    """
    pstress_log = os.path.join(test_helper.logdir, "pstress", "pstress.log")
    tables = _restored_query(
        test_helper,
        "SELECT TABLE_NAME FROM information_schema.TABLES "
        "WHERE TABLE_SCHEMA = 'test' AND TABLE_TYPE = 'BASE TABLE' ORDER BY TABLE_NAME",
    )
    problems = []
    non_empty = None
    for table in tables:
        if _restored_query(test_helper, f"SELECT COUNT(*) FROM `test`.`{table}`") != ["0"]:
            non_empty = table
            break
    if not tables:
        problems.append("no tables in database test")
    elif non_empty is None:
        problems.append(f"all {len(tables)} tables in database test are empty")
    summary = [f"{len(tables)} tables in test", f"rows in test.{non_empty}" if non_empty else "no rows"]
    if partitioned:
        count = _restored_query(
            test_helper,
            "SELECT COUNT(DISTINCT TABLE_NAME) FROM information_schema.PARTITIONS "
            "WHERE TABLE_SCHEMA = 'test' AND PARTITION_NAME IS NOT NULL",
        )[0]
        summary.append(f"{count} partitioned")
        if count == "0":
            problems.append("no partitioned table in database test")
    if encrypted:
        count = _restored_query(
            test_helper,
            "SELECT COUNT(*) FROM information_schema.INNODB_TABLESPACES "
            "WHERE NAME LIKE 'test/%' AND ENCRYPTION = 'Y'",
        )[0]
        summary.append(f"{count} encrypted tablespaces")
        if count == "0":
            problems.append("no encrypted table in database test")
    if problems:
        pytest.fail(
            "ERR: The restored server lacks the pstress data this test is about ("
            + "; ".join(problems) + f"). Did pstress run? See {pstress_log}"
        )
    print(f"..Restored data checked: {', '.join(summary)}")


# ============================================================================
# Tests (numbers are the bash script's test numbers)
# ============================================================================

def test_fifo_full_backup(test_helper, cloud_params):
    """1. Full backup through FIFO streams under sysbench read/write load: upload, download, prepare, restore."""
    load = _init_sysbench(test_helper, _backup_params(test_helper))
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params, full_only=True)
    _check_sysbench(test_helper, load)


def test_fifo_incremental_backup(test_helper, cloud_params):
    """2. Full and incremental backups through FIFO streams while the sysbench load runs."""
    load = _init_sysbench(test_helper, _backup_params(test_helper, parallel=False))
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params)
    _check_sysbench(test_helper, load)


def test_fifo_compressed_backup(test_helper, cloud_params):
    """3. zstd-compressed full backup through FIFO streams under sysbench load; decompressed after download."""
    load = _init_sysbench(
        test_helper,
        _backup_params(test_helper, "--compress=zstd --compress-zstd-level=19 --compress-threads=10"),
    )
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params, full_only=True)
    _check_sysbench(test_helper, load)


def test_fifo_partitioned_tables_backup(test_helper, cloud_params):
    """4. Incremental backups through FIFO streams under pstress --only-partition-tables load."""
    _use_pstress(test_helper)
    test_helper.mysqld_options = _default_mysqld_options()
    test_helper.backup_params = _backup_params(test_helper, parallel=False)
    test_helper.prepare_params = CORE_FILE_OPT
    test_helper.restore_params = ""
    test_helper.initialize_db()
    test_helper.run_load(_pstress_options(test_helper, PSTRESS_PARTITION_OPTIONS))
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params)
    _check_restored_pstress_data(test_helper, partitioned=True)


def test_fifo_keyring_file_backup(test_helper, cloud_params):
    """5. Encrypted tables with the keyring_file component, pstress load: incremental backups through FIFO streams."""
    _use_pstress(test_helper)
    test_helper.run_keyring_component_backup(
        backup_type="fifo", cloud_params=cloud_params,
        load_options=_pstress_options(test_helper, PSTRESS_ENCRYPTED_OPTIONS),
    )
    _check_restored_pstress_data(test_helper, encrypted=True)


@pytest.mark.parametrize("vault_type", VAULT_TYPES)
def test_fifo_kmip_backup(test_helper, cloud_params, vault_type):
    """6. Encrypted tables with the keyring_kmip component, pstress load, one test per KMIP vault type."""
    _use_pstress(test_helper)
    test_helper.run_kmip_component_backup(
        vault_type, backup_type="fifo", cloud_params=cloud_params,
        load_options=_pstress_options(test_helper, PSTRESS_ENCRYPTED_OPTIONS),
    )
    _check_restored_pstress_data(test_helper, encrypted=True)


def test_fifo_encrypted_backup(test_helper, cloud_params):
    """7. AES256-encrypted full backup (--encrypt) through FIFO streams of a keyring_file server under pstress load.

    As in the bash script, the server has a keyring (pstress creates
    encrypted tables) and pstress runs for a minute before the backup.
    """
    if test_helper.server_version_normalized < 80000:
        pytest.skip("Component keyring is not supported in 5.7")
    _use_pstress(test_helper)
    test_helper.create_keyring_manifest("component_keyring_file")
    keyring_config = test_helper.create_keyring_config(
        "keyring_file_component", keyring_path=os.path.join(test_helper.logdir, "keyring"),
    )
    plugin_dir = f"--xtrabackup-plugin-dir={test_helper.xtrabackup_dir}/../lib/plugin"
    test_helper.mysqld_options = _default_mysqld_options()
    test_helper.backup_params = _backup_params(
        test_helper, f"{plugin_dir} --encrypt=AES256 --encrypt-key={test_helper.encrypt_key}",
    )
    test_helper.prepare_params = f"{plugin_dir} {CORE_FILE_OPT} --component-keyring-config={keyring_config}"
    test_helper.restore_params = test_helper.prepare_params
    test_helper.initialize_db()
    test_helper.run_load(_pstress_options(test_helper, PSTRESS_ENCRYPTED_OPTIONS))
    print(f"=>Letting pstress run {ENCRYPTED_BACKUP_DELAY}s before the backup")
    time.sleep(ENCRYPTED_BACKUP_DELAY)
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params, full_only=True)
    _check_restored_pstress_data(test_helper, encrypted=True)


if __name__ == "__main__":
    # Allow running as a script for easier debugging
    import argparse

    test_mapping = {
        "Full_backup_tests": [
            "test_fifo_full_backup",
            "test_fifo_compressed_backup",
            "test_fifo_encrypted_backup",
        ],
        "Incremental_backup_tests": [
            "test_fifo_incremental_backup",
            "test_fifo_partitioned_tables_backup",
        ],
        "Keyring_encryption_tests": [
            "test_fifo_keyring_file_backup",
            "test_fifo_kmip_backup",
        ],
        "All": [],
    }

    parser = argparse.ArgumentParser(description="PXB xbstream FIFO data sink tests")
    # No choices= here: with nargs="*", Python >= 3.12 rejects an empty list against choices.
    parser.add_argument("test_suites", nargs="*", help=f"Test suites to run: {', '.join(test_mapping)}")
    parser.add_argument("-v", "--verbose", action="store_true", help="Verbose output")
    args = parser.parse_args()
    unknown = [suite for suite in args.test_suites if suite not in test_mapping]
    if unknown:
        parser.error(f"unknown test suite(s): {', '.join(unknown)} (choose from {', '.join(test_mapping)})")

    if not args.test_suites:
        print("This script tests backups streamed to S3 through the xbstream FIFO data sink")
        print("(xtrabackup/xbcloud/xbstream --fifo-streams), with a local SeaweedFS S3 server.")
        print("Assumption: PS and PXB (>= 8.0.33-28) are already installed as tarballs, Docker is available")
        print("Usage: ")
        print("1. Install sysbench and compile pstress with mysql (tests 1-3 use sysbench, 4-7 pstress)")
        print("2. Set environment variables (or use defaults):")
        print("   export TEST_BASE_DIR=$HOME/xbstream_fifo_tests")
        print("   export XTRABACKUP_DIR=$HOME/percona-xtrabackup-8.4.0-5-Linux-x86_64.glibc2.35/bin")
        print("   export MYSQLDIR=$HOME/Percona-Server-8.4.7-7-Linux.x86_64.glibc2.35")
        print("   export QASCRIPTS=$HOME/server-qa")
        print("   export LOAD_TOOL_DIR=$HOME/lab/pstress/src")
        print(f"   export FIFO_STREAMS={FIFO_STREAMS}      # optional, number of FIFO streams")
        print(f"   export SEAWEEDFS_PORT={SEAWEEDFS_PORT}  # optional, S3 port of the SeaweedFS container")
        print("   (If not set, defaults will be used from the script)")
        print("3. Run the script as: pytest xbstream_fifo_tests.py -k <test_name> -s -v")
        print("   Or: python xbstream_fifo_tests.py <Test Suites>")
        print("   Test Suites: ")
        for suite in test_mapping:
            print(f"   {suite}")
        print(" ")
        print("4. Logs are available at:", TEST_BASE_DIR, "(test-specific directories)")
        sys.exit(1)

    pytest_args = [__file__, "-v"]
    if args.verbose:
        pytest_args.append("-s")

    if "All" not in args.test_suites:
        selected_tests = []
        for suite in args.test_suites:
            selected_tests.extend(test_mapping[suite])
        pytest_args.extend(["-k", " or ".join(selected_tests)])

    # Propagate the result, so CI running "python xbstream_fifo_tests.py <suite>" sees failures.
    sys.exit(pytest.main(pytest_args))
