#!/usr/bin/env python3
"""
This script tests backups streamed to S3 storage through the xbstream FIFO data
sink (``--fifo-streams``/``--fifo-dir`` of xtrabackup, xbcloud and xbstream,
PXB >= 8.0.33-28), with a local SeaweedFS container as the S3 server.
Rewrite of xbstream_fifo_test.sh (now in old/).
Assumption: PS and PXB are already installed as tarballs and Docker is available.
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
    NUM_TABLES,
    SYSBENCH_NUM_TABLES,
    SYSBENCH_TABLE_SIZE,
    TABLE_SIZE,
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
    """Return "running", "stopped", or None when there is no SeaweedFS container."""
    names = _docker("ps", "-a", "--filter", f"name=^{SEAWEEDFS_CONTAINER}$", "--format", "{{.Names}} {{.State}}")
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
    state = _seaweedfs_state()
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
    pytest.fail(f"ERR: SeaweedFS failed to become ready in {SEAWEEDFS_READY_TIMEOUT}s.\n"
                f"{logs.stdout}{logs.stderr}")
    return started


def stop_seaweedfs() -> None:
    if _seaweedfs_state() == "running":
        print("Stopping SeaweedFS container...")
        _docker("stop", SEAWEEDFS_CONTAINER)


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
# Fixtures
# ============================================================================

@pytest.fixture(scope="module")
def fifo_supported():
    """Skip the module unless this xtrabackup has the FIFO data sink (PXB >= 8.0.33-28)."""
    xtrabackup = os.path.join(XTRABACKUP_DIR, "xtrabackup")
    try:
        result = subprocess.run([xtrabackup, "--help"], capture_output=True, text=True, check=False)
    except OSError as exc:
        pytest.fail(f"ERR: Cannot run {xtrabackup}: {exc}")
    if "--fifo-streams" not in (result.stdout or "") + (result.stderr or ""):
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
    if started and os.environ.get("KEEP_SEAWEEDFS") != "1":
        stop_seaweedfs()


@pytest.fixture(scope="function")
def test_helper(request, cloud_params):
    """Create a test helper instance for each test."""
    test_name = request.node.name if hasattr(request, "node") else None
    with banner_for_test(test_name):
        helper = BackupTestHelper(test_name=test_name)
        # With sysbench, use the same table count/size as the other sysbench
        # suites; keep the pstress values (NUM_TABLES/TABLE_SIZE) otherwise.
        if helper.load_tool == "sysbench":
            helper.num_tables, helper.table_size = SYSBENCH_NUM_TABLES, SYSBENCH_TABLE_SIZE
        helper.server_version, helper.server_version_normalized = helper.get_mysql_version()
        helper.xtrabackup_version, helper.xtrabackup_version_normalized = helper.get_xtrabackup_version()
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


def _backup_params(test_helper, extra: str = "") -> str:
    params = f"--parallel={BACKUP_PARALLEL} {CORE_FILE_OPT} --lock-ddl={test_helper.lock_ddl}"
    return f"{extra} {params}" if extra else params


def _pstress_tool_options(test_helper, extra: str = "") -> str:
    """pstress options (ignored by run_load() when the load tool is sysbench)."""
    tool_options = (
        f"--tables {test_helper.num_tables} --records {test_helper.table_size} "
        f"--threads {test_helper.threads} --seconds {test_helper.seconds} --no-encryption --undo-tbs-sql 0"
    )
    if test_helper.server_type == "MS":
        tool_options += " --no-column-compression --no-temp-tables"
    if extra:
        tool_options += f" {extra}"
    return tool_options


def _init_and_load(test_helper, backup_params: str, tool_options: str | None = None) -> None:
    """Start a server without keyring, load data and start the background load."""
    test_helper.mysqld_options = _default_mysqld_options()
    test_helper.backup_params = backup_params
    test_helper.prepare_params = CORE_FILE_OPT
    test_helper.restore_params = ""
    test_helper.initialize_db()
    test_helper.run_load(tool_options if tool_options is not None else _pstress_tool_options(test_helper))


# ============================================================================
# Tests (numbers are the bash script's test numbers)
# ============================================================================

def test_fifo_full_backup(test_helper, cloud_params):
    """1. Full backup through FIFO streams under load: upload, download, prepare, restore."""
    _init_and_load(test_helper, _backup_params(test_helper))
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params, full_only=True)


def test_fifo_incremental_backup(test_helper, cloud_params):
    """2. Full and incremental backups through FIFO streams while the load runs."""
    _init_and_load(test_helper, _backup_params(test_helper))
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params)


def test_fifo_compressed_backup(test_helper, cloud_params):
    """3. zstd-compressed full backup through FIFO streams; decompressed after download."""
    _init_and_load(
        test_helper,
        _backup_params(test_helper, "--compress=zstd --compress-zstd-level=19 --compress-threads=10"),
    )
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params, full_only=True)


def test_fifo_partitioned_tables_backup(test_helper, cloud_params):
    """4. Incremental backups through FIFO streams of partitioned tables (pstress --only-partition-tables).

    Always uses pstress, whatever LOAD_TOOL is set to: sysbench has no partitioned tables.
    """
    if test_helper.load_tool != "pstress":
        print(f"LOAD_TOOL={test_helper.load_tool}: this test always uses pstress")
        test_helper.load_tool = "pstress"
        test_helper.num_tables, test_helper.table_size = NUM_TABLES, TABLE_SIZE
    _init_and_load(test_helper, _backup_params(test_helper), _pstress_tool_options(test_helper, "--only-partition-tables"))
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params)


def test_fifo_keyring_file_backup(test_helper, cloud_params):
    """5. Encrypted tables with the keyring_file component: incremental backups through FIFO streams."""
    test_helper.run_keyring_component_backup(backup_type="fifo", cloud_params=cloud_params)


@pytest.mark.parametrize("vault_type", VAULT_TYPES)
def test_fifo_kmip_backup(test_helper, cloud_params, vault_type):
    """6. Encrypted tables with the keyring_kmip component, one test per KMIP vault type."""
    test_helper.run_kmip_component_backup(vault_type, backup_type="fifo", cloud_params=cloud_params)


def test_fifo_encrypted_backup(test_helper, cloud_params):
    """7. AES256-encrypted full backup (--encrypt) through FIFO streams; decrypted after download."""
    _init_and_load(
        test_helper,
        _backup_params(test_helper, f"--encrypt=AES256 --encrypt-key={test_helper.encrypt_key} --encrypt-threads=10"),
    )
    test_helper.take_backup(backup_type="fifo", cloud_params=cloud_params, full_only=True)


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
        print("1. Compile pstress with mysql (or set LOAD_TOOL=sysbench; test 4 always uses pstress)")
        print("2. Set environment variables (or use defaults):")
        print("   export TEST_BASE_DIR=$HOME/xbstream_fifo_tests")
        print("   export XTRABACKUP_DIR=$HOME/percona-xtrabackup-8.4.0-5-Linux-x86_64.glibc2.35/bin")
        print("   export MYSQLDIR=$HOME/Percona-Server-8.4.7-7-Linux.x86_64.glibc2.35")
        print("   export QASCRIPTS=$HOME/server-qa")
        print("   export LOAD_TOOL=pstress")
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
