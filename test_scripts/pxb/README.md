# PXB Backup Tests

**Assumption:** Percona Server (PS) or MySQL Server (MS) and Percona XtraBackup (PXB) are already installed (e.g. from tarballs).

## Table of contents

- [Common prerequisites](#common-prerequisites)
- [inc\_backup\_load\_tests.py — Incremental backup load tests](#inc_backup_load_testspy--incremental-backup-load-tests)
  - [Additional environment variables](#additional-environment-variables)
  - [How to run tests](#how-to-run-tests)
    - [Run a single non-parametrized test](#run-a-single-non-parametrized-test)
    - [Run a single parametrized test (one variant)](#run-a-single-parametrized-test-one-variant)
    - [Run two or three tests](#run-two-or-three-tests)
    - [Run a specific test suite](#run-a-specific-test-suite)
    - [Run all tests](#run-all-tests)
  - [Test reference — inc\_backup\_load\_tests.py](#test-reference--inc_backup_load_testspy)
- [innodb\_myrocks\_backup\_tests.py — InnoDB/MyRocks backup tests](#innodb_myrocks_backup_testspy--innodbmyrocks-backup-tests)
  - [Additional environment variables](#additional-environment-variables-1)
  - [How to run tests](#how-to-run-tests-1)
    - [Run a single test](#run-a-single-test)
    - [Run a single parametrized encryption test](#run-a-single-parametrized-encryption-test)
    - [Run multiple tests](#run-multiple-tests)
    - [Run a specific test suite](#run-a-specific-test-suite-1)
    - [Run all tests](#run-all-tests-1)
  - [Test suites — innodb\_myrocks\_backup\_tests.py](#test-suites--innodb_myrocks_backup_testspy)
  - [Test reference — innodb\_myrocks\_backup\_tests.py](#test-reference--innodb_myrocks_backup_testspy)
- [pxb\_option\_tests.py — xtrabackup option tests](#pxb_option_testspy--xtrabackup-option-tests)
  - [How to run tests](#how-to-run-tests-options)
  - [Test reference — pxb\_option\_tests.py](#test-reference--pxb_option_testspy)
- [replication\_backup\_tests.py — Replication + backup tests](#replication_backup_testspy--replication--backup-tests)
  - [Additional prerequisites](#additional-prerequisites)
  - [How to run tests](#how-to-run-tests-2)
    - [Run a single test](#run-a-single-test-1)
    - [Run multiple tests](#run-multiple-tests-1)
    - [Run a specific test suite](#run-a-specific-test-suite-2)
    - [Run all tests](#run-all-tests-2)
  - [Test reference — replication\_backup\_tests.py](#test-reference--replication_backup_testspy)
- [upgrade\_backup\_tests.py — Upgrade backup tests](#upgrade_backup_testspy--upgrade-backup-tests)
  - [Additional prerequisites](#additional-prerequisites-1)
  - [Additional environment variables](#additional-environment-variables-2)
  - [How to run tests](#how-to-run-tests-3)
    - [Run a single test](#run-a-single-test-2)
    - [Run multiple tests](#run-multiple-tests-2)
    - [Run a specific test suite](#run-a-specific-test-suite-3)
    - [Run all tests](#run-all-tests-3)
  - [Test reference — upgrade\_backup\_tests.py](#test-reference--upgrade_backup_testspy)
- [xbstream\_fifo\_tests.py — xbstream FIFO data sink tests](#xbstream_fifo_testspy--xbstream-fifo-data-sink-tests)
  - [Additional prerequisites](#additional-prerequisites-2)
  - [Additional environment variables](#additional-environment-variables-3)
  - [How to run tests](#how-to-run-tests-4)
  - [Test reference — xbstream\_fifo\_tests.py](#test-reference--xbstream_fifo_testspy)

---

## Common prerequisites

1. **Set environment variables** (or rely on script defaults):

   ```bash
   export TEST_BASE_DIR=$HOME/inc_backup_load_tests
   export XTRABACKUP_DIR=$HOME/percona-xtrabackup-8.0.35-34-Linux-x86_64.glibc2.35/bin
   export MYSQLDIR=$HOME/Percona-Server-8.0.44-35-Linux.x86_64.glibc2.35
   export QASCRIPTS=$HOME/server-qa
   ```

   **Optional:** To skip cleanup after each test (e.g. for debugging), set:

   ```bash
   export DISABLE_CLEANUP=1
   ```

   If `DISABLE_CLEANUP` is not set or is not `1`, cleanup runs as usual.

   **xtrabackup logs and hangs:** xtrabackup runs with a log file (prepare, copy-back, normal backups) write their output to that log while they run, so `tail -f` shows how far a slow or stuck prepare got. If one runs longer than `XTRABACKUP_TIMEOUT` seconds (default `3600`; `0` disables it, and it is off with `USE_RR=1`), the test writes two gdb stack traces, 30 s apart, to `<log>_stacks.txt`, kills xtrabackup and fails. No sudo is needed for gdb: xtrabackup is started so that processes of the same user may attach to it (`prctl(PR_SET_PTRACER_ANY)`), which works with the usual `kernel.yama.ptrace_scope=1`. If plain gdb still cannot attach, `sudo -n gdb` is tried (passwordless sudo only, never prompts); without gdb installed the stack file says so.

   ```bash
   export XTRABACKUP_TIMEOUT=1800
   ```

   **Optional:** To raise the number of tablespace files `xtrabackup --prepare` keeps open (`--innodb-open-files`, default 300), set:

   ```bash
   export XTRABACKUP_PREPARE_OPEN_FILES=2048
   ```

   It is added to every prepare of every suite. `xbstream_fifo_tests.py` sets 2048 by default for PXB 9.7 (see there).

   **Optional:** Core dumps from `mysqld` and `xtrabackup` are disabled by default. To enable them (e.g. for debugging crashes), set:

   ```bash
   export ENABLE_CORE_DUMP=1
   ```

   When `ENABLE_CORE_DUMP` is unset or not `1`, the tests omit `--core-file` from all `mysqld` and `xtrabackup` commands. This applies to all Python test suites in this directory (`inc_backup_load_tests.py`, `innodb_myrocks_backup_tests.py`, `replication_backup_tests.py`).

   **Optional:** At the end of each test, cleanup removes the test's backup directory (`dbbackup_<test>_<timestamp>`: the last full/incremental backups and the moved-aside original datadir), so a full suite run does not fill the disk. Logs (`backuplogs_*`) are always kept. To keep the backup directories for debugging, set `KEEP_BACKUPS`:

   ```bash
   export KEEP_BACKUPS=1           # keep the backup directory as it is at the end of the test
   export KEEP_BACKUPS=unprepared  # also keep a copy of the backups from before --prepare
   ```

   `--prepare` changes a backup in place, so the backups kept with `KEEP_BACKUPS=1` are the prepared ones. With `KEEP_BACKUPS=unprepared`, `take_backup()` also copies the full and incremental backups to `<backup dir>/unprepared/full`, `.../inc1`, … before preparing them (one extra copy of each backup), so a failing prepare can be repeated, e.g. for a bug report. The rest of cleanup still runs (server stopped, datadir, keyring configs and KMIP containers removed). To repeat the prepare of a backup encrypted with a keyring component, also set `DISABLE_CLEANUP=1`, which keeps the keyring configuration and the KMIP server too.

2. **Run from the `pxb` directory** so that `test_helper` and `kmip_helper` can be imported:

   ```bash
   cd $QASCRIPTS/test_scripts/pxb
   ```

3. Logs are written under `TEST_BASE_DIR` in test-specific subdirectories.

---

## inc_backup_load_tests.py — Incremental backup load tests

Tests in `inc_backup_load_tests.py` run backup/restore with a load tool (pquery/pstress/sysbench).

### Additional environment variables

```bash
export LOAD_TOOL=pstress
export LOAD_TOOL_DIR=$HOME/lab/pstress/src
```

**For KMS encryption tests** (`test_kms_component_backup`), set:

```bash
export KMS_KEYID=<your-key-id>
export KMS_SECRET_KEY=<your-secret-key>
export KMS_AUTH_KEY=<your-auth-key>
export KMS_REGION=us-east-1
```

If any of these are unset, KMS tests are skipped. PS 8.0+ only; skipped on MS.

**For KMIP tests** (`test_kmip_component_backup`, `test_crash_backup_encrypted_kmip`):

- Vault types come from `KMIP_CONFIGS` in `test_helper.py` (currently `pykmip`, `fortanix`).
- KMIP tests require PS 8.0+ (skipped on 5.7); `keyring_kmip` tests are skipped on MS.
- For **Fortanix** vault variants, export:

```bash
export FORTANIX_EMAIL=<your-fortanix-email>
export FORTANIX_PASSWORD=<your-fortanix-password>
```

If Fortanix vars are not set, Fortanix-only variants are skipped.

### How to run tests

Use **pytest** with the test file. Useful options:

- `-v` — verbose (recommended)
- `-s` — show stdout/stderr (no capture)
- `-k EXPR` — run tests whose name matches the expression

---

#### Run a single non-parametrized test

Use the test function name with `-k` or as a node id:

```bash
pytest inc_backup_load_tests.py -v -s -k test_normal_backup
```

Other non-parametrized tests: `test_memory_estimation_backup`, `test_rocksdb_backup`, `test_page_tracking_backup`.

Example for another test:

```bash
pytest inc_backup_load_tests.py -v -s -k test_rocksdb_backup
```

---

#### Run a single parametrized test (one variant)

Parametrized tests have multiple variants; each variant has a **node id** like `test_name[id1-id2]`. Use the full node id.

**Keyring (page_tracking = no_pt | pt):**

```bash
# Keyring plugin – one variant
pytest inc_backup_load_tests.py -v -s -k "test_keyring_plugin_backup[pt]"

# Keyring component – one variant
pytest inc_backup_load_tests.py -v -s -k "test_keyring_component_backup[no_pt]"
```

**Crash tests (storage_engine + page_tracking):**
Ids: `innodb-no_pt`, `innodb-pt`, `rocksdb-no_pt`, `rocksdb-pt`

```bash
pytest inc_backup_load_tests.py -v -s -k "test_crash_backup[innodb-pt]"
```

**Encrypted crash tests (keyring_file):**
Ids: `no_pt`, `pt`

```bash
pytest inc_backup_load_tests.py -v -s -k "test_crash_backup_encrypted_keyring_file[pt]"
```

**Encrypted crash tests (keyring_kmip):**
Ids: one per `vault_type` x page tracking, e.g. `[pykmip-no_pt]`, `[pykmip-pt]`, `[fortanix-no_pt]`, `[fortanix-pt]`

```bash
pytest inc_backup_load_tests.py -v -s -k "test_crash_backup_encrypted_kmip[pykmip-pt]"
```

For `fortanix` variants, ensure `FORTANIX_EMAIL` and `FORTANIX_PASSWORD` are exported first.

**KMIP (one vault type):**
Vault types come from `KMIP_CONFIGS` (e.g. `pykmip`, `fortanix`). Node id is the vault name:

```bash
pytest inc_backup_load_tests.py -v -s -k "test_kmip_component_backup[pykmip]"
```

For `fortanix` variants, ensure `FORTANIX_EMAIL` and `FORTANIX_PASSWORD` are exported first.

**KMS (page_tracking = no_pt | pt):**
Requires `KMS_KEYID`, `KMS_SECRET_KEY`, `KMS_AUTH_KEY`, `KMS_REGION`. Node ids: `no_pt`, `pt`.

```bash
pytest inc_backup_load_tests.py -v -s -k "test_kms_component_backup[pt]"
```

To see all node ids:

```bash
pytest inc_backup_load_tests.py --collect-only -q
```

---

#### Run two or three tests

Use `-k` with **or** to match several tests (or parametrized variants):

```bash
# Two non-parametrized tests
pytest inc_backup_load_tests.py -v -s -k "test_normal_backup or test_rocksdb_backup"

# Three tests (mix of non-parametrized and parametrized)
pytest inc_backup_load_tests.py -v -s -k "test_normal_backup or test_page_tracking_backup or test_keyring_plugin_backup[no_pt]"

# Two parametrized variants
pytest inc_backup_load_tests.py -v -s -k "test_keyring_plugin_backup[no_pt] or test_keyring_plugin_backup[pt]"
```

---

#### Run a specific test suite

The script defines logical **suites** and maps them to test names. You can run a suite either with the script's CLI or by passing the same `-k` expression to pytest.

**Option A — script's built-in suites (run from `pxb`):**

```bash
python inc_backup_load_tests.py Normal_and_Encryption_tests
python inc_backup_load_tests.py Kmip_Encryption_tests
python inc_backup_load_tests.py Kms_Encryption_tests
python inc_backup_load_tests.py Rocksdb_tests
python inc_backup_load_tests.py Page_Tracking_tests
python inc_backup_load_tests.py Crash_tests
```

Verbose (no capture):

```bash
python inc_backup_load_tests.py -v Normal_and_Encryption_tests
```

**Option B — equivalent pytest `-k` for each suite:**

| Suite                         | Pytest -k equivalent |
|------------------------------|----------------------|
| Normal_and_Encryption_tests  | `test_normal_backup or test_keyring_plugin_backup or test_keyring_component_backup or test_memory_estimation_backup or test_crash_backup[innodb-no_pt] or test_crash_backup_encrypted_keyring_file` |
| Kmip_Encryption_tests        | `test_kmip_component_backup` |
| Kms_Encryption_tests         | `test_kms_component_backup` |
| Rocksdb_tests                | `test_rocksdb_backup or test_crash_backup[rocksdb-no_pt] or test_crash_backup[rocksdb-pt]` |
| Page_Tracking_tests          | `test_page_tracking_backup or test_crash_backup[innodb-pt] or test_crash_backup[rocksdb-pt] or test_crash_backup_encrypted_keyring_file[pt]` |
| Crash_tests                  | `test_crash_backup or test_crash_backup_encrypted_keyring_file or test_crash_backup_encrypted_kmip` |

Example:

```bash
pytest inc_backup_load_tests.py -v -s -k "test_rocksdb_backup or test_crash_backup[rocksdb-no_pt] or test_crash_backup[rocksdb-pt]"
```

---

#### Run all tests

Run the whole file with pytest:

```bash
pytest inc_backup_load_tests.py -v -s
```

To list all tests without running them:

```bash
pytest inc_backup_load_tests.py --collect-only -q
```

---

### Test reference — inc_backup_load_tests.py

| Test                         | Type          | Notes |
|-----------------------------|---------------|--------|
| `test_normal_backup`        | Non-param     | Normal incremental backup/restore with load |
| `test_memory_estimation_backup` | Non-param | Memory estimation (sysbench only); skipped on 5.7 |
| `test_keyring_plugin_backup`    | Param `[no_pt]`, `[pt]` | keyring_file plugin |
| `test_keyring_component_backup` | Param `[no_pt]`, `[pt]` | keyring_file component |
| `test_rocksdb_backup`       | Non-param     | RocksDB; skipped on 5.7 and MS |
| `test_page_tracking_backup`| Non-param     | Page tracking; skipped on 5.7 |
| `test_crash_backup`         | Param         | `[innodb-no_pt]`, `[innodb-pt]`, `[rocksdb-no_pt]`, `[rocksdb-pt]` |
| `test_crash_backup_encrypted_keyring_file` | Param `[no_pt]`, `[pt]` | Encrypted crash flow using keyring_file component |
| `test_crash_backup_encrypted_kmip` | Param | One id per `vault_type` x page tracking, e.g. `[pykmip-no_pt]`, `[pykmip-pt]`; Fortanix variants require `FORTANIX_EMAIL`, `FORTANIX_PASSWORD` |
| `test_kmip_component_backup`| Param         | One id per vault in `KMIP_CONFIGS` (e.g. `[pykmip]`, `[fortanix]`); Fortanix variants require `FORTANIX_EMAIL`, `FORTANIX_PASSWORD` |
| `test_kms_component_backup` | Param `[no_pt]`, `[pt]` | keyring_kms component; requires `KMS_KEYID`, `KMS_SECRET_KEY`, `KMS_AUTH_KEY`, `KMS_REGION`; skipped on 5.7 and MS |

---

## innodb_myrocks_backup_tests.py — InnoDB/MyRocks backup tests

Tests in `innodb_myrocks_backup_tests.py` run backup/restore during various DDL operations, with encryption (plugin and component keyrings), streaming, compression, cloud storage, SSL, and InnoDB parameter changes. Supports both InnoDB and MyRocks engines.

This is a Python rewrite of `innodb_myrocks_backup_tests.sh`.

### Additional environment variables

In addition to the [common prerequisites](#common-prerequisites), set:

```bash
export LOAD_TOOL=sysbench        # default for this script: sysbench (the DDL tests need the sysbench tables)
export ROCKSDB=enabled          # or "disabled" (default: enabled; always disabled on MS)
# Cloud (S3) backup test variables (required for test_cloud_inc_backup):
export S3_BUCKET=<your-bucket>
export S3_ACCESS_KEY=<your-access-key-id>
export S3_SECRET_KEY=<your-secret-access-key>
export S3_REGION=us-west-2
export S3_ENDPOINT=https://s3.us-west-2.amazonaws.com
export INSTALL_TYPE=tarball     # or "package" (default: tarball)
```

**For cloud backup tests** (`test_cloud_inc_backup`), set the `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`, and `S3_ENDPOINT` environment variables. The test passes them to `xbcloud` as `--s3-*` options together with fixed defaults (`--storage=s3 --s3-bucket-lookup=auto --s3-api-version=4 --parallel=10 --verbose`). If any of these env vars is unset, the test fails immediately with a message listing the missing variables.

**For `test_cloud_backup_md5_delete_prefix_scope`** (PXB-3609), additionally provision an S3 user that may list `S3_BUCKET` but write/delete only under `<S3_SCOPED_PREFIX>/`, and export it. The test is skipped when these are unset:

```bash
export S3_SCOPED_ACCESS_KEY=<scoped-user-key>
export S3_SCOPED_SECRET_KEY=<scoped-user-secret>
export S3_SCOPED_PREFIX=scoped          # backup name; the user must have no rights on scoped.md5
```

SeaweedFS: add an identity to the `s3.json` passed with `-s3.config` (and restart). The bucket-level `Read` is needed because xbcloud's startup probe is a `HEAD` on the bucket, which SeaweedFS authorizes as `Read`:

```json
{"name": "scoped", "credentials": [{"accessKey": "<scoped-user-key>", "secretKey": "<scoped-user-secret>"}],
 "actions": ["List:<bucket>", "Read:<bucket>", "Write:<bucket>/scoped/*"]}
```

MinIO / AWS: a policy allowing `s3:ListBucket` on the bucket and `s3:PutObject`, `s3:GetObject`, `s3:DeleteObject` on `arn:aws:s3:::<bucket>/scoped/*`.

**For encryption tests**, the following are needed depending on the keyring type:

- **Vault** (`keyring_vault_plugin`, `keyring_vault_component`): requires a running Vault server; the test calls `vault_test_setup.sh` automatically.
- **KMIP** (`keyring_kmip_component`): requires KMIP server access; uses `kmip_helper.py` and `fortanix_kmip_setup.py`. For Fortanix variants, export `FORTANIX_EMAIL` and `FORTANIX_PASSWORD`.
- **KMS** (`keyring_kms_component`): requires AWS KMS credentials:

```bash
export KMS_KEYID=<your-key-id>
export KMS_SECRET_KEY=<your-secret-key>
export KMS_AUTH_KEY=<your-auth-key>
export KMS_REGION=us-east-1
```

### How to run tests

Use **pytest** with the test file. Useful options:

- `-v` — verbose (recommended)
- `-s` — show stdout/stderr (no capture)
- `-k EXPR` — run tests whose name matches the expression

---

#### Run a single test

```bash
pytest innodb_myrocks_backup_tests.py -v -s -k test_inc_backup
```

```bash
pytest innodb_myrocks_backup_tests.py -v -s -k test_streaming_backup
```

```bash
pytest innodb_myrocks_backup_tests.py -v -s -k test_ssl_backup
```

---

#### Run a single parametrized encryption test

Encryption tests are parametrized by keyring type. Node ids use the keyring name in brackets:

```bash
# 8.0+ keyring_file plugin
pytest innodb_myrocks_backup_tests.py -v -s -k "test_encryption_8_0[keyring_file_plugin]"

# 8.0+ keyring_vault component
pytest innodb_myrocks_backup_tests.py -v -s -k "test_encryption_8_0[keyring_vault_component]"

# 8.0+ keyring_kmip component
pytest innodb_myrocks_backup_tests.py -v -s -k "test_encryption_8_0[keyring_kmip_component]"

# 8.0+ keyring_kms component
pytest innodb_myrocks_backup_tests.py -v -s -k "test_encryption_8_0[keyring_kms_component]"

# 5.7 / PXB 2.4 keyring_file plugin
pytest innodb_myrocks_backup_tests.py -v -s -k "test_encryption_2_4[keyring_file_plugin]"

# 5.7 / PXB 2.4 keyring_vault plugin
pytest innodb_myrocks_backup_tests.py -v -s -k "test_encryption_2_4[keyring_vault_plugin]"
```

To see all node ids:

```bash
pytest innodb_myrocks_backup_tests.py --collect-only -q
```

---

#### Run multiple tests

Use `-k` with **or**:

```bash
pytest innodb_myrocks_backup_tests.py -v -s -k "test_add_drop_index or test_rename_index or test_change_compression"
```

---

#### Run a specific test suite

The script defines logical **suites** mapped to groups of tests. You can run a suite either with the script's CLI or by passing `-k` expressions to pytest.

**Option A — script's built-in suites (run from `pxb`):**

```bash
python innodb_myrocks_backup_tests.py Various_ddl_tests
python innodb_myrocks_backup_tests.py File_encrypt_compress_stream_tests
python innodb_myrocks_backup_tests.py Encryption_PXB8_0_PS8_0_tests
python innodb_myrocks_backup_tests.py Encryption_PXB9_0_PS9_0_tests
python innodb_myrocks_backup_tests.py Encryption_PXB8_0_PS8_0_KMIP_tests
python innodb_myrocks_backup_tests.py Encryption_PXB8_0_PS8_0_KMS_tests
python innodb_myrocks_backup_tests.py Encryption_PXB8_0_MS8_0_tests
python innodb_myrocks_backup_tests.py Encryption_PXB9_0_MS9_0_tests
python innodb_myrocks_backup_tests.py Encryption_PXB2_4_PS5_7_tests
python innodb_myrocks_backup_tests.py Encryption_PXB2_4_MS5_7_tests
python innodb_myrocks_backup_tests.py Cloud_backup_tests
python innodb_myrocks_backup_tests.py Innodb_params_redo_archive_tests
python innodb_myrocks_backup_tests.py SSL_tests
python innodb_myrocks_backup_tests.py Parallel_processing_order_tests
python innodb_myrocks_backup_tests.py Vector_index_tests
```

Verbose (no capture):

```bash
python innodb_myrocks_backup_tests.py -v Various_ddl_tests
```

Multiple suites at once:

```bash
python innodb_myrocks_backup_tests.py SSL_tests Cloud_backup_tests
```

**Option B — equivalent pytest `-k` for each suite:**

| Suite | Tests included |
|-------|---------------|
| `Various_ddl_tests` | `test_inc_backup`, `test_add_drop_index`, `test_rename_index`, `test_add_drop_full_text_index`, `test_change_index_type`, `test_spatial_data_index`, `test_add_drop_tablespace`, `test_change_compression`, `test_change_row_format`, `test_copy_data_across_engine`, `test_add_data_across_engine`, `test_update_truncate_table`, `test_create_drop_database`, `test_partitioned_tables`, `test_compressed_column`, `test_compression_dictionary`, `test_invisible_column`, `test_blob_column`, `test_add_drop_column_instant`, `test_add_drop_column_algorithms`, `test_run_all_statements` |
| `File_encrypt_compress_stream_tests` | `test_streaming_backup`, `test_compress_stream_backup`, `test_encrypt_compress_stream_backup`, `test_compress_backup` |
| `Encryption_PXB8_0_PS8_0_tests` | `test_encryption_8_0[keyring_file_plugin]`, `test_encryption_8_0[keyring_vault_plugin]`, `test_encryption_8_0[keyring_vault_component]`, `test_encryption_8_0[keyring_file_component]` |
| `Encryption_PXB9_0_PS9_0_tests` | `test_encryption_8_0[keyring_file_component]`, `test_encryption_8_0[keyring_vault_component]` |
| `Encryption_PXB8_0_PS8_0_KMIP_tests` | `test_encryption_8_0[keyring_kmip_component]` |
| `Encryption_PXB8_0_PS8_0_KMS_tests` | `test_encryption_8_0[keyring_kms_component]` |
| `Encryption_PXB8_0_MS8_0_tests` | `test_encryption_8_0[keyring_file_plugin]`, `test_encryption_8_0[keyring_file_component]` |
| `Encryption_PXB9_0_MS9_0_tests` | `test_encryption_8_0[keyring_file_component]` |
| `Encryption_PXB2_4_PS5_7_tests` | `test_encryption_2_4[keyring_file_plugin]`, `test_encryption_2_4[keyring_vault_plugin]` |
| `Encryption_PXB2_4_MS5_7_tests` | `test_encryption_2_4[keyring_file_plugin]` |
| `Cloud_backup_tests` | `test_cloud_inc_backup`, `test_cloud_backup_md5_delete`, `test_cloud_backup_md5_delete_prefix_scope` |
| `Innodb_params_redo_archive_tests` | `test_inc_backup_innodb_params`, `test_inc_backup_archive_log` |
| `SSL_tests` | `test_ssl_backup` |
| `Parallel_processing_order_tests` | `test_decompress_largest_file_first`, `test_copy_back_largest_file_first`, `test_backup_largest_file_first`, `test_incremental_prepare_largest_delta_first` |
| `Vector_index_tests` | `test_vector_full_backup_restore`, `test_vector_index_built_between_backups[no_pt]`, `test_vector_index_built_between_backups[pt]`, `test_vector_backup_under_workload[pt]`, `test_vector_backup_under_workload[reduced_lock]` |

Example:

```bash
pytest innodb_myrocks_backup_tests.py -v -s -k "test_streaming_backup or test_compress_stream_backup or test_encrypt_compress_stream_backup or test_compress_backup"
```

---

#### Run all tests

Run the whole file with pytest:

```bash
pytest innodb_myrocks_backup_tests.py -v -s
```

To list all tests without running them:

```bash
pytest innodb_myrocks_backup_tests.py --collect-only -q
```

---

### Test suites — innodb_myrocks_backup_tests.py

| Suite | Description |
|-------|-------------|
| `Various_ddl_tests` | Backup/restore during DDL operations (index, tablespace, compression, row format, partitions, etc.) with concurrent background DDL |
| `File_encrypt_compress_stream_tests` | Streaming (xbstream, tar), lz4/zstd compression, and AES256 file-level encryption |
| `Encryption_PXB8_0_PS8_0_tests` | PXB 8.0 + PS 8.0 encryption with keyring_file (plugin/component) and keyring_vault (plugin/component) |
| `Encryption_PXB9_0_PS9_0_tests` | PXB 9.0 + PS 9.0 encryption with keyring_file and keyring_vault components |
| `Encryption_PXB8_0_PS8_0_KMIP_tests` | PXB 8.0 + PS 8.0 encryption with keyring_kmip component |
| `Encryption_PXB8_0_PS8_0_KMS_tests` | PXB 8.0 + PS 8.0 encryption with keyring_kms component (requires AWS KMS credentials) |
| `Encryption_PXB8_0_MS8_0_tests` | PXB 8.0 + MS 8.0 encryption with keyring_file (plugin/component) |
| `Encryption_PXB9_0_MS9_0_tests` | PXB 9.0 + MS 9.0 encryption with keyring_file component |
| `Encryption_PXB2_4_PS5_7_tests` | PXB 2.4 + PS 5.7 encryption with keyring_file and keyring_vault plugins |
| `Encryption_PXB2_4_MS5_7_tests` | PXB 2.4 + MS 5.7 encryption with keyring_file plugin |
| `Cloud_backup_tests` | Cloud incremental backup using xbcloud (requires `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`, `S3_ENDPOINT`). `test_cloud_backup_md5_delete` is skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `Innodb_params_redo_archive_tests` | Backup with custom InnoDB parameters and redo log archiving |
| `SSL_tests` | Backup with SSL certificates, `--ssl-mode`, `--ssl-cipher`, and FIPS mode |
| `Parallel_processing_order_tests` | PXB-3502 regression: parallel `--decompress`/`--copy-back`/`--backup`/`--prepare` must dispatch largest files first. Skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `Vector_index_tests` | PXB-3915/PXB-3932: VECTOR columns and HNSW vector indexes through full, incremental (with/without `--page-tracking`) and `--lock-ddl=reduced` backups, including vector index builds between and during backups. Self-contained: no load tool (pstress/sysbench not needed) and no debug server. After restore the server must answer exactly like the source: rows and vector values, `VECTOR_DIM`/`DISTANCE` results, ANN queries through the vector index (`EXPLAIN` type `vector_ann`, same ids, full top-k, recall >= 0.9), `AUTO_INCREMENT`, `SHOW CREATE TABLE`, HNSW aux tablespaces, `CHECK TABLE`. Skipped unless PXB >= 9.7.2-3 and the server supports HNSW vector indexes (PS 9.7+); always skipped on upstream MySQL Community (MS) builds, which have no vector index/functions (expected). The PXB-3932 tests run as xfail (non-strict) on servers without PS-12024 (PS < 9.7.4-4) |

---

### Test reference — innodb_myrocks_backup_tests.py

| Test | Type | Notes |
|------|------|-------|
| `test_inc_backup` | Non-param | Basic incremental backup/restore |
| `test_add_drop_index` | Non-param | Backup during concurrent add/drop index |
| `test_rename_index` | Non-param | Backup during concurrent rename index |
| `test_add_drop_full_text_index` | Non-param | Backup during concurrent add/drop full-text index |
| `test_change_index_type` | Non-param | Backup during concurrent index type change |
| `test_spatial_data_index` | Non-param | Backup during concurrent add/drop spatial index |
| `test_add_drop_tablespace` | Non-param | Backup during concurrent add/drop tablespace |
| `test_change_compression` | Non-param | Backup during concurrent compression changes |
| `test_change_row_format` | Non-param | Backup during concurrent row format changes |
| `test_copy_data_across_engine` | Non-param | Cross-engine table copy (InnoDB to RocksDB); skipped if `ROCKSDB=disabled` or on MS |
| `test_add_data_across_engine` | Non-param | Concurrent data insert into InnoDB and RocksDB tables; skipped if `ROCKSDB=disabled` or on MS |
| `test_update_truncate_table` | Non-param | Backup during concurrent update/truncate |
| `test_create_drop_database` | Non-param | Backup during concurrent create/drop database |
| `test_partitioned_tables` | Non-param | Backup during concurrent partition operations |
| `test_compressed_column` | Non-param | Backup during concurrent column compression |
| `test_compression_dictionary` | Non-param | Backup during concurrent compression dictionary operations |
| `test_invisible_column` | Non-param | Backup during concurrent add/drop invisible columns |
| `test_blob_column` | Non-param | Backup during concurrent add/drop BLOB columns |
| `test_add_drop_column_instant` | Non-param | Backup during concurrent instant column add/drop |
| `test_add_drop_column_algorithms` | Non-param | Backup during concurrent column add/drop with various algorithms |
| `test_run_all_statements` | Non-param | Runs all DDL operations concurrently during backup |
| `test_streaming_backup` | Non-param | Streaming backup (xbstream); includes tar format on 5.7 |
| `test_compress_stream_backup` | Non-param | lz4/zstd compression with streaming; skipped on 5.7 |
| `test_encrypt_compress_stream_backup` | Non-param | AES256 encryption + lz4/zstd compression + streaming; skipped on 5.7 |
| `test_compress_backup` | Non-param | lz4/zstd compression without streaming; skipped on 5.7 |
| `test_encryption_8_0` | Param | `[keyring_file_plugin]`, `[keyring_vault_plugin]`, `[keyring_vault_component]`, `[keyring_file_component]`, `[keyring_kmip_component]`, `[keyring_kms_component]` — each runs multiple sub-tests (basic, all-options, transition-key, generate-transition-key, lz4/zstd streaming, DDL) |
| `test_encryption_2_4` | Param | `[keyring_file_plugin]`, `[keyring_vault_plugin]` — PXB 2.4 / PS 5.7 encryption tests |
| `test_cloud_inc_backup` | Non-param | Cloud incremental backup via xbcloud; requires `S3_BUCKET`, `S3_ACCESS_KEY`, `S3_SECRET_KEY`, `S3_REGION`, `S3_ENDPOINT` |
| `test_cloud_backup_md5_delete` | Non-param | `xbcloud delete` must also remove the `.md5` sidecar from `put --md5`; skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `test_cloud_backup_md5_delete_prefix_scope` | Non-param | PXB-3609: `xbcloud delete` by a user scoped to the backup's prefix succeeds quietly and leaves `<name>.md5` (which it cannot delete); needs `S3_SCOPED_*`, skipped otherwise; skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `test_inc_backup_innodb_params` | Non-param | Backup with custom InnoDB parameters |
| `test_inc_backup_archive_log` | Non-param | Backup with redo log archiving; skipped on 5.7 |
| `test_ssl_backup` | Non-param | Backup with SSL certificates, ssl-mode, ssl-cipher, and FIPS mode |
| `test_decompress_largest_file_first` | Non-param | PXB-3502: `--decompress --parallel=N` must dispatch the 4 largest compressed files (mixed in among 30 small tables in one schema) before any small one; skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `test_copy_back_largest_file_first` | Non-param | PXB-3502: `--copy-back --parallel=N` must dispatch the largest data file first; always checks InnoDB `.ibd` files, and additionally checks MyRocks' shared `.rocksdb` checkpoint files when `ROCKSDB=enabled`; skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `test_backup_largest_file_first` | Non-param | PXB-3502: `--backup --parallel=1` must copy InnoDB `.ibd` files, and RocksDB `.sst` files when `ROCKSDB=enabled`, in non-increasing size order; skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `test_incremental_prepare_largest_delta_first` | Non-param | PXB-3502: `--prepare --parallel=1` of an incremental must apply `.delta` files in non-increasing size order; skipped unless PXB >= 8.4.0-7 (8.4 line) / >= 9.7.2-2 (9.7 line) |
| `test_vector_full_backup_restore` | Non-param | PXB-3915: 3 vector tables (2 with HNSW indexes, euclidean and cosine) restore from a full backup with the same rows, vector function results and ANN answers through the index |
| `test_vector_index_built_between_backups` | Param | `[no_pt]`, `[pt]` — PXB-3932: vector DML, a first `ADD VECTOR KEY`, a `DROP`+`ADD` index replacement and `OPTIMIZE TABLE` between the full backup and incremental 1, more DML before incremental 2; the prepared chain must restore completely. xfail without PS-12024 |
| `test_vector_backup_under_workload` | Param | `[pt]`, `[reduced_lock]` — PXB-3932: a Python workload (vector DML plus vector index add/drop/replace/rebuild through the `mysql` client) runs while page-tracking incrementals, or a `--lock-ddl=reduced` full backup, are taken; a final incremental after the workload stops must restore to exactly the end state. On PS 9.7.2 (no PS-12024) `[pt]` reproduces the PXB-3932 prepare crash (`log0recv.cc:2226`); xfail without PS-12024 |

---

## pxb_option_tests.py — xtrabackup option tests

Tests for renamed and deprecated xtrabackup options, for `--history` written to another server and for `--prepare --use-free-memory-pct` buffer pool sizing, ported from the PXB dev suite (`storage/innobase/xtrabackup/test`). Each test is skipped unless the PXB build has the fix: PXB >= 8.4.0-8 on the 8.4 line; on the 9.7 line >= 9.7.2-2, except `test_use_free_memory_pct_sizing` (PXB-3889), which needs >= 9.7.2-3. The common prerequisites above apply; no load tool, cloud or keyring setup is needed.

<a id="how-to-run-tests-options"></a>
### How to run tests

```bash
cd $QASCRIPTS/test_scripts/pxb
pytest pxb_option_tests.py -v                                  # all tests
pytest pxb_option_tests.py -k test_history_on_other_server -v  # one test
python pxb_option_tests.py Option_alias_tests                  # suite via __main__
python pxb_option_tests.py History_tests
python pxb_option_tests.py Free_memory_pct_tests
```

The `__main__` path uses `sys.exit(pytest.main(...))` so the process exit code matches the test result (needed when CI runs `python pxb_option_tests.py <suite>`). `xbstream_fifo_tests.py` does the same; the other PXB suites still call `pytest.main()` without propagating the code.

`test_incremental_option_aliases`, `test_history_on_other_server` and `test_use_free_memory_pct_sizing` (debug builds) start a second server on `MYSQL_PORT + 51` / `MYSQL_PORT + 50` (`MYSQL_PORT` defaults to 21000).

### Test reference — pxb_option_tests.py

| Test | Ticket | Description |
|------|--------|-------------|
| `test_apply_redo_only_alias` | PXB-3758 | `--apply-redo-only` stops after redo apply with no warning; `--apply-log-only` still works and warns once; both together are rejected without touching the backup; `--help` marks the old name deprecated |
| `test_incremental_option_aliases` | PXB-3840 | A full + 2 incremental chain using `--backup-incremental-base` / `--prepare-incremental-from-dir` and the old `--incremental-basedir` / `--incremental-dir` restores every row; only old names warn, once each; an old name with its new one is rejected on `--backup` and `--prepare` |
| `test_deprecated_options_warn` | PXB-3788 | `--log`, `--innodb`, `--create-ib-logfile`, `--rebuild_threads` (and `--no-version-check` where built) are accepted and warn once each, saying why; `--rsync` (when `rsync` is installed) warns it is going away, not that it has no effect; a run without them stays quiet |
| `test_history_on_other_server` | PXB-2559 | `--history-host/port/user/password` writes the record to a second server, not the one backed up; an incremental reads its base LSN from there; bad history credentials stop the backup before it starts; `--check-privileges` reports a missing INSERT on the history server; `--history-ssl-mode` applies to the history connection |
| `test_use_free_memory_pct_sizing` | PXB-3889 | `--prepare --use-free-memory-pct` on a backup taken with `--estimate-memory=ON` reads the real free and total memory of the host as non-zero and sizes the buffer pool above 0, within the estimate and 10% of free memory (before the fix, builds linked to libproc2 — distro packages, source builds — read 0, set -128M and crashed). Debug builds also simulate bad reads with `--debug=d,xb_simulate_free_memory`: free or total memory of 0, below one chunk, or not below total memory fall back to `--use-memory` with a warning; 300M at 100% rounds down to 256M; enough memory gives the estimate; the fallback prepare restores every row. Release builds run only the real read |

---

## replication_backup_tests.py — Replication + backup tests

Tests in `replication_backup_tests.py` verify backup-based replication bootstrap using Percona XtraBackup. Each test initialises a primary server with a given `mysqld_options` configuration (GTID / no-GTID, multi / single-threaded replica, encryption) and then runs **two sub-scenarios**:

1. Create **`replica1`** from a backup taken on the primary.
2. Create **`replica2`** from a backup taken on `replica1` (using `--slave-info`).

After each replica starts, replication is configured, IO/SQL threads are asserted to be running, `CHECK TABLE` is run on the replica, and `pt-table-checksum` is run against the primary.

This is a Python rewrite of `replication_backup_tests.sh`. Unlike the bash script, primary and replicas share `MYSQLDIR` as their mysqld `--basedir`; only `--datadir` / `--socket` / `--port` / `--server-id` differ per instance, so no tarball copying is required.

Primary socket/datadir and the replica instances are managed by the `MySQLServer` class in `test_helper.py`; the helper exposes `helper.primary` and `helper.replicas: list[MySQLServer]` for lifecycle control.

### Additional prerequisites

In addition to the [common prerequisites](#common-prerequisites):

- **sysbench** must be installed (used for load generation on the primary).
- **percona-toolkit** must be installed (`pt-table-checksum` verifies primary/replica consistency).

If either dependency is missing, the entire module is skipped at collection time.

These tests always load data with sysbench, whatever `LOAD_TOOL` is set to, so pstress is not needed for them.

Recommended `TEST_BASE_DIR` override (keeps replication artefacts separate from other suites):

```bash
export TEST_BASE_DIR=$HOME/replication_backup_tests
```

The fixture creates per-test subdirectories under `TEST_BASE_DIR` for the primary datadir, each replica datadir, backups and logs.

### How to run tests

Use **pytest** with the test file. Useful options:

- `-v` — verbose (recommended)
- `-s` — show stdout/stderr (no capture)
- `-k EXPR` — run tests whose name matches the expression

---

#### Run a single test

All six tests are non-parametrized; run them by name with `-k`:

```bash
pytest replication_backup_tests.py -v -s -k test_replication_gtid_multithreaded
```

```bash
pytest replication_backup_tests.py -v -s -k test_replication_nogtid_singlethreaded
```

```bash
pytest replication_backup_tests.py -v -s -k test_replication_gtid_encryption
```

To see all collected tests without running them:

```bash
pytest replication_backup_tests.py --collect-only -q
```

---

#### Run multiple tests

Use `-k` with **or** to match several tests:

```bash
# Both GTID variants
pytest replication_backup_tests.py -v -s -k "test_replication_gtid_multithreaded or test_replication_gtid_singlethreaded"

# Both encryption variants
pytest replication_backup_tests.py -v -s -k "test_replication_gtid_encryption or test_replication_nogtid_encryption"
```

---

#### Run a specific test suite

The script defines logical **suites** and maps them to test names. You can run a suite either with the script's CLI or by passing the equivalent `-k` expression to pytest.

**Option A — script's built-in suites (run from `pxb`):**

```bash
python replication_backup_tests.py Gtid_tests
python replication_backup_tests.py NoGtid_tests
python replication_backup_tests.py Encryption_tests
python replication_backup_tests.py All
```

Verbose (no capture):

```bash
python replication_backup_tests.py -v Gtid_tests
```

Multiple suites at once:

```bash
python replication_backup_tests.py Gtid_tests Encryption_tests
```

**Option B — equivalent pytest `-k` for each suite:**

| Suite              | Pytest -k equivalent |
|--------------------|----------------------|
| `Gtid_tests`       | `test_replication_gtid_multithreaded or test_replication_gtid_singlethreaded` |
| `NoGtid_tests`     | `test_replication_nogtid_multithreaded or test_replication_nogtid_singlethreaded` |
| `Encryption_tests` | `test_replication_gtid_encryption or test_replication_nogtid_encryption` |
| `All`              | *(omit `-k` — run all tests in the file)* |

Example:

```bash
pytest replication_backup_tests.py -v -s -k "test_replication_gtid_multithreaded or test_replication_gtid_singlethreaded"
```

---

#### Run all tests

Run the whole file with pytest:

```bash
pytest replication_backup_tests.py -v -s
```

Or via the script CLI:

```bash
python replication_backup_tests.py All
```

---

### Test reference — replication_backup_tests.py

| Test | `mysqld_options` | Notes |
|------|-------------------|-------|
| `test_replication_gtid_multithreaded` | `GTID_OPTIONS --slave-parallel-workers=4` | GTID replication, multi-threaded applier |
| `test_replication_gtid_singlethreaded` | `GTID_OPTIONS --slave-parallel-workers={1 on 8.0+ else 0}` | GTID replication, single-threaded applier |
| `test_replication_nogtid_multithreaded` | `NO_GTID_OPTIONS --slave-parallel-workers=4` | Binlog file/pos replication, multi-threaded applier |
| `test_replication_nogtid_singlethreaded` | `NO_GTID_OPTIONS --slave-parallel-workers=0` | Binlog file/pos replication, single-threaded applier |
| `test_replication_gtid_encryption` | `GTID_OPTIONS` + keyring_file encryption | Uses `--keyring_file_data=<TEST_BASE_DIR>/.../keyring` and `--xtrabackup-plugin-dir`; 8.0+ uses `ENCRYPT_OPTIONS_8`, 5.7 uses `ENCRYPT_OPTIONS_57` |
| `test_replication_nogtid_encryption` | `NO_GTID_OPTIONS` + keyring_file encryption | Same as above but without GTID |

---

## upgrade_backup_tests.py — Upgrade backup tests

Tests in `upgrade_backup_tests.py` verify backup/prepare/restore compatibility between two PXB versions: a *previous* xtrabackup build and a *current* xtrabackup build. Each test runs the following sub-flows from `upgrade_backup_tests.sh`:

1. Take a full (or full + incremental) backup with one PXB version.
2. Prepare and restore with the other PXB version.
3. Restart the server, optionally apply binlog from the original datadir, run `CHECK TABLE`, and compare row counts before / after restore.

This is a Python rewrite of `upgrade_backup_tests.sh`. It re-uses `BackupTestHelper` from `test_helper.py` (`initialize_db`, `take_full_backup`, `take_incremental_backup`, `prepare_full_backup`, `restore_backup_to`, `count_rows`, `check_tables`, `check_dependencies`).

### Additional prerequisites

In addition to the [common prerequisites](#common-prerequisites):

- **sysbench** must be installed (used for the background load).
- **percona-toolkit** must be installed (`pt-table-checksum` is invoked by `check_pt_checksum`).
- Two PXB tarballs must be installed locally — one *previous* version and one *current* version.

### Additional environment variables

```bash
export TEST_BASE_DIR=$HOME/upgrade_backup_tests
export XTRABACKUP_DIR=$HOME/percona-xtrabackup-current/bin
export PREVIOUS_XTRABACKUP_DIR=$HOME/percona-xtrabackup-previous/bin
export MYSQLDIR=$HOME/Percona-Server-8.0.x-Linux.x86_64.glibc2.35
export QASCRIPTS=$HOME/server-qa
```

Optional:

```bash
export ROCKSDB=enabled    # default: enabled. When enabled, also creates and loads the
                          # test_rocksdb database (only valid on PS 8.0+)
```

`PREVIOUS_XTRABACKUP_DIR` is only consumed by this suite — it points at the older PXB `bin` directory used to take the source backups before they are prepared/restored with the current PXB pointed to by `XTRABACKUP_DIR`.

### How to run tests

Use **pytest** with the test file. Useful options:

- `-v` — verbose (recommended)
- `-s` — show stdout/stderr (no capture)
- `-k EXPR` — run tests whose name matches the expression

---

#### Run a single test

All three tests are non-parametrized; run them by name with `-k`:

```bash
pytest upgrade_backup_tests.py -v -s -k test_upgrade_full_backup
```

```bash
pytest upgrade_backup_tests.py -v -s -k test_upgrade_inc_backup
```

```bash
pytest upgrade_backup_tests.py -v -s -k test_upgrade_backup_encrypt
```

To see all collected tests without running them:

```bash
pytest upgrade_backup_tests.py --collect-only -q
```

---

#### Run multiple tests

Use `-k` with **or** to match several tests:

```bash
pytest upgrade_backup_tests.py -v -s -k "test_upgrade_full_backup or test_upgrade_inc_backup"
```

---

#### Run a specific test suite

The script defines logical **suites** mapped to individual tests. You can run a suite either with the script's CLI or by passing the equivalent `-k` expression to pytest.

**Option A — script's built-in suites (run from `pxb`):**

```bash
python upgrade_backup_tests.py Full_backup
python upgrade_backup_tests.py Inc_backup
python upgrade_backup_tests.py Encryption
python upgrade_backup_tests.py All
```

Verbose (no capture):

```bash
python upgrade_backup_tests.py -v Full_backup
```

Multiple suites at once:

```bash
python upgrade_backup_tests.py Full_backup Inc_backup
```

**Option B — equivalent pytest `-k` for each suite:**

| Suite          | Pytest -k equivalent             |
|----------------|----------------------------------|
| `Full_backup`  | `test_upgrade_full_backup`       |
| `Inc_backup`   | `test_upgrade_inc_backup`        |
| `Encryption`   | `test_upgrade_backup_encrypt`    |
| `All`          | *(omit `-k` — run all tests)*    |

Example:

```bash
pytest upgrade_backup_tests.py -v -s -k "test_upgrade_full_backup or test_upgrade_inc_backup"
```

---

#### Run all tests

Run the whole file with pytest:

```bash
pytest upgrade_backup_tests.py -v -s
```

Or via the script CLI:

```bash
python upgrade_backup_tests.py All
```

---

### Test reference — upgrade_backup_tests.py

| Test | Sub-scenarios run sequentially | Notes |
|------|--------------------------------|-------|
| `test_upgrade_full_backup` | 1. full backup with previous PXB → prepare/restore with current PXB | Plain `--log-bin=binlog` server options; sysbench load runs in background |
| `test_upgrade_inc_backup`  | 1. full + inc with previous PXB → prepare/restore with current PXB; 2. full with previous PXB + inc with current PXB → prepare/restore with current PXB | Two scenarios run sequentially against the same primary; sysbench load on each |
| `test_upgrade_backup_encrypt` | 1. full prev → prepare/restore current; 2. full + inc prev → prepare/restore current; 3. full prev + inc current → prepare/restore current | Auto-detects server type (PS / MS / 5.7) and applies matching keyring + encryption options; uses `--keyring_file_data=<MYSQLDIR>/keyring` and per-binary `--xtrabackup-plugin-dir` for both PXB binaries |

---

## xbstream_fifo_tests.py — xbstream FIFO data sink tests

Tests in `xbstream_fifo_tests.py` take backups under load and stream them to S3 storage through the xbstream **FIFO data sink** (PXB >= 8.0.33-28): `xtrabackup --backup --stream=xbstream` writes to `FIFO_STREAMS` named pipes that `xbcloud put` reads in parallel, and `xbcloud get` writes named pipes that `xbstream -x` reads. Each test then decrypts/decompresses if needed, prepares (full + incremental chain), restores over the primary and checks every table. The sysbench tests (1–3) also replay the binlog written after the backup and compare every table (`COUNT(*)`, `CHECKSUM TABLE`, no missing `id`) with the server before the restore.

This is a Python rewrite of `xbstream_fifo_test.sh` (now in `old/`). The FIFO steps are `take_backup(backup_type="fifo", cloud_params=...)` in `test_helper.py` (`_fifo_upload` / `_fifo_download`); `full_only=True` takes and restores a full backup without incrementals. The PXB version handling of `pxb_helper.sh` (`--check-tables` on prepare from PXB 8.4.0-6) is already in `test_helper.py`. The S3 server is a local **SeaweedFS** container, started by the module like the bash script did (credentials `admin`/`password`, bucket `my-bucket`), and stopped after the last test if the module started it.

### Additional prerequisites

In addition to the [common prerequisites](#common-prerequisites):

- PXB 8.0.33-28 or later (the whole module is skipped when `xtrabackup --help` has no `--fifo-streams`).
- **Docker**, usable without `sudo`, for the SeaweedFS container (and the `pykmip` KMIP container).
- **sysbench** and **pstress** (`pstress-ps`, or `pstress-ms` for MySQL, in `LOAD_TOOL_DIR`). The load is the bash script's, whatever `LOAD_TOOL` is set to:
  - tests 1–3: sysbench `oltp_insert prepare` of 500 tables x 1000 rows, then `oltp_read_write` with 10 threads for 60 s;
  - test 4: pstress `--tables 150 --records 1000 --seconds 120 --threads 10 --no-encryption --only-partition-tables`;
  - tests 5–7: pstress `--tables 500 --records 1000 --seconds 120 --threads 10` on a server with a keyring (encrypted tables).

  pstress creates tables without a primary key at random, and row events on those do not always replay (`ERROR 1032 Can't find record`). So the pstress tests (4–7) set `replay_binlog=False`: the restored server is checked with `CHECK TABLE` on every table, but its data is not compared with the source.

### Additional environment variables

```bash
export TEST_BASE_DIR=$HOME/xbstream_fifo_tests
export LOAD_TOOL_DIR=$HOME/lab/pstress/src   # pstress for tests 4-7
```

Optional:

```bash
export FIFO_STREAMS=30          # named pipes per backup/download (default 30, as in the bash script)
export FIFO_PARALLEL=64         # xtrabackup --parallel and xbstream -x --parallel (default 64)
export FIFO_WAIT_TIMEOUT=600    # seconds to wait for xtrabackup/xbstream after xbcloud exits
export FIFO_TRANSFER_TIMEOUT=3600  # max seconds for one whole FIFO upload or download (default: XTRABACKUP_TIMEOUT);
                                 # on expiry: stack traces next to the logs, both processes killed, test fails
export SEAWEEDFS_PORT=9000      # host port of the SeaweedFS S3 gateway
export SEAWEEDFS_DIR=$HOME/seaweedfs      # data dir and s3.json of a newly created container
export SEAWEEDFS_IMAGE=chrislusf/seaweedfs:latest
export FIFO_S3_BUCKET=my-bucket
export KEEP_SEAWEEDFS=1         # leave the container running after the tests
```

The S3 copy of a backup is deleted only after its download succeeded, so a test that fails after an upload leaves its backups in the bucket. They have timestamped names and nothing reads them later. Between runs the container is only stopped, not removed, so its data directory keeps growing. It is safe to wipe whenever no test is running:

```bash
docker rm -f seaweedfs && rm -rf ~/seaweedfs/data   # use sudo for rm if the container left root-owned files
```

The next run then creates a new container with an empty data directory.

**PXB 9.7 prepare workaround (TODO, [PXB-4003](https://perconadev.atlassian.net/browse/PXB-4003)):** with PXB 9.7, the suite prepares with `--innodb-open-files=2048` unless `XTRABACKUP_PREPARE_OPEN_FILES` is set. With the default 300, the prepare of an incremental backup with more tablespaces than that (504 with the 500 sysbench tables) deadlocks in redo apply and logs `Trying to open a file for N seconds. Configuration only allows for 300 open files` forever; PXB 8.4.0-8 prepares the same backup fine. Remove the workaround (`PXB97_PREPARE_OPEN_FILES` in the script) once PXB-4003 is fixed; to reproduce the bug meanwhile, run with `XTRABACKUP_PREPARE_OPEN_FILES=300`.

For the KMIP tests, the vault types come from `KMIP_CONFIGS` in `test_helper.py` (currently `pykmip`, `fortanix`); Fortanix variants need `FORTANIX_EMAIL` and `FORTANIX_PASSWORD`, as in `inc_backup_load_tests.py`. The bash script also ran a `hashicorp` variant; it is not enabled yet because `kmip_helper.py` cannot start HashiCorp Vault KMIP correctly yet (it runs the Python setup script with `bash` and passes no license).

<a id="how-to-run-tests-4"></a>
### How to run tests

```bash
cd $QASCRIPTS/test_scripts/pxb
pytest xbstream_fifo_tests.py -v -s                                    # all tests
pytest xbstream_fifo_tests.py -v -s -k test_fifo_incremental_backup    # one test
pytest xbstream_fifo_tests.py -v -s -k "test_fifo_kmip_backup[pykmip]" # one KMIP vault type
pytest xbstream_fifo_tests.py --collect-only -q                        # list node ids
```

Suites via the script CLI (exit code follows the result):

```bash
python xbstream_fifo_tests.py Full_backup_tests
python xbstream_fifo_tests.py Incremental_backup_tests
python xbstream_fifo_tests.py Keyring_encryption_tests
python xbstream_fifo_tests.py All
python xbstream_fifo_tests.py -v Full_backup_tests Incremental_backup_tests   # verbose, several suites
```

| Suite | Tests |
|-------|-------|
| `Full_backup_tests` | `test_fifo_full_backup`, `test_fifo_compressed_backup`, `test_fifo_encrypted_backup` |
| `Incremental_backup_tests` | `test_fifo_incremental_backup`, `test_fifo_partitioned_tables_backup` |
| `Keyring_encryption_tests` | `test_fifo_keyring_file_backup`, `test_fifo_kmip_backup` |
| `All` | *(all tests)* |

### Test reference — xbstream_fifo_tests.py

| Test | Bash test | Notes |
|------|-----------|-------|
| `test_fifo_full_backup` | 1 | Full backup only (`--parallel=64`), sysbench read/write load |
| `test_fifo_incremental_backup` | 2 | Full + incremental backups while the sysbench load runs (each one uploaded, downloaded and deleted through FIFO streams) |
| `test_fifo_compressed_backup` | 3 | Full backup with `--compress=zstd --compress-zstd-level=19 --compress-threads=10`, sysbench load |
| `test_fifo_partitioned_tables_backup` | 4 | Full + incremental backups under pstress `--only-partition-tables` load; no data comparison |
| `test_fifo_keyring_file_backup` | 5 | Encrypted server with the `keyring_file` component (`run_keyring_component_backup`), pstress load; skipped on 5.7; no data comparison |
| `test_fifo_kmip_backup` | 6, 6.5 | Param: one id per vault in `KMIP_CONFIGS` (e.g. `[pykmip]`, `[fortanix]`), `keyring_kmip` component (`run_kmip_component_backup`), pstress load; skipped on 5.7 and MS; Fortanix needs `FORTANIX_EMAIL`, `FORTANIX_PASSWORD`; no data comparison |
| `test_fifo_encrypted_backup` | 7 | Full backup with `--encrypt=AES256` (key: `ENCRYPT_KEY`) of a `keyring_file` server, pstress started 60 s before the backup; decrypted after download; skipped on 5.7; no data comparison |

Differences from the bash script: every test starts its own server and data instead of reusing the previous test's restored datadir (so tests 2 and 3 prepare their own 500 sysbench tables); restores are checked (the bash script only checked that the server started), with a full data comparison for the sysbench tests; sysbench `oltp_read_write` gets `--table-size=1000` so it updates and re-inserts the prepared rows (the bash script left sysbench's default of 10000); the number of incremental backups follows the load duration, as in the other suites, instead of a fixed three; and test 7 uses its own `keyring_file` server instead of the keyring left by the previous test.
