# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "cramjam==2.11.0",
#     "ccl_chromium_reader @ git+https://github.com/cclgroupltd/ccl_chromium_reader@ba41fda2cb9332bf4d94fd96294b3e4b34f2d9ec",
# ]
# ///
"""Prints, every few seconds, the active agents on the other machines the T3 Code desktop app shows.

The app keeps each machine's thread list in its IndexedDB, so no access to those machines is needed.
The cache is private to T3 Code: an unknown layout fails instead of reporting a wrong count.

This stays running because starting Python and reading the whole database costs far more than
rereading what changed.
"""

import json
import os
import sys
import time
from pathlib import Path

import cramjam
import ccl_simplesnappy
from ccl_simplesnappy import ccl_simplesnappy as simplesnappy_module
from ccl_chromium_reader import ccl_chromium_indexeddb
from ccl_chromium_reader.storage_formats import ccl_leveldb

APP_DIR = Path.home() / ".config/t3code-v2"
LEVELDB_DIR = APP_DIR / "IndexedDB/t3code_app_0.indexeddb.leveldb"
BLOB_DIR = APP_DIR / "IndexedDB/t3code_app_0.indexeddb.blob"
LOCAL_ENVIRONMENT_ID_PATH = Path.home() / ".t3/userdata/environment-id"
CACHE_DATABASE = "t3code:connection-runtime"
SUPPORTED_SHELL_SCHEMA_VERSIONS = {3, 4}
ACTIVE_STATUSES = {"preparing", "starting", "running", "waiting"}
REFRESH_INTERVAL_SECONDS = 3
# The app compacts its database while we read it, so a single failed read is not reported.
FAILED_READS_BEFORE_REPORTING = 2

# LevelDB's object store data and external object entries, in Chromium's IndexedDB layout.
OBJECT_STORE_DATA_INDEX = 1
BLOB_ENTRY_INDEX = 3


def decompress_natively(stream):
    return bytes(cramjam.snappy.decompress_raw(stream.read()))


class UnreadManifest:
    """The manifest only says which level each file is on, which reading records never needs."""

    MANIFEST_FILENAME_PATTERN = ccl_leveldb.ManifestFile.MANIFEST_FILENAME_PATTERN

    def __init__(self, path):
        pass

    def close(self):
        pass


class TableRecordCache:
    """LevelDB never rewrites a table file, so each one is parsed once."""

    def __init__(self, parse_table):
        self._parse_table = parse_table
        self._records_by_path = {}
        self._unread_data_prefixes = ()

    def records(self, table):
        if table.path not in self._records_by_path:
            self._records_by_path[table.path] = [
                record
                for record in self._parse_table(table)
                if not record.user_key.startswith(self._unread_data_prefixes)
            ]
        return self._records_by_path[table.path]

    # Most of the database is chat histories, far more than the two stores the pill reads.
    def skip_data(self, prefixes):
        if prefixes != self._unread_data_prefixes:
            self._unread_data_prefixes = prefixes
            self._records_by_path.clear()

    def forget_deleted(self):
        for path in [path for path in self._records_by_path if not path.exists()]:
            del self._records_by_path[path]


def speed_up_decoder():
    """The decoder is written for one-off forensics. Returns the table cache it now reads through."""
    ccl_simplesnappy.decompress = simplesnappy_module.decompress = decompress_natively
    ccl_leveldb.ManifestFile = UnreadManifest
    cache = TableRecordCache(ccl_leveldb.LdbFile.__iter__)
    ccl_leveldb.LdbFile.__iter__ = lambda table: iter(cache.records(table))
    return cache


class AppCache:
    """The newest server configs and thread lists, decoding only the values that changed."""

    def __init__(self, tables):
        self._tables = tables
        self._decoded = {}

    def read(self, skipped_environment_id):
        index = ccl_chromium_indexeddb.WrappedIndexDB(str(LEVELDB_DIR), str(BLOB_DIR))
        try:
            database_id = next(found for found in index.database_ids if found.name == CACHE_DATABASE)
            database = index[database_id.dbid_no]
            skipped_key = skipped_environment_id.encode("utf-16-be")
            self._tables.skip_data(self._unread_data_prefixes(database))
            return (
                self._latest_values(database, "server-config", skipped_key),
                self._latest_values(database, "shell", skipped_key),
            )
        finally:
            index.close()

    def _unread_data_prefixes(self, database):
        return tuple(
            database._raw_db.make_prefix(
                database.db_number, database[name].object_store_id, OBJECT_STORE_DATA_INDEX
            )
            for name in database.object_store_names
            if name not in ("server-config", "shell")
        )

    # The decoder can only iterate every saved version of every value, so it is handed just the
    # ones to decode.
    def _latest_values(self, database, store_name, skipped_key):
        store = database[store_name]
        raw = database._raw_db
        all_records = raw._fetched_records
        data_prefix = raw.make_prefix(database.db_number, store.object_store_id, OBJECT_STORE_DATA_INDEX)
        blob_prefix = raw.make_prefix(database.db_number, store.object_store_id, BLOB_ENTRY_INDEX)

        newest = {}
        for record in all_records:
            key = record.user_key
            if key.startswith(data_prefix) and skipped_key not in key:
                if key not in newest or record.seq > newest[key].seq:
                    newest[key] = record

        values = []
        for key, record in newest.items():
            if record.state != ccl_leveldb.KeyState.Live:
                continue
            decoded_seq, value = self._decoded.get(key, (None, None))
            if decoded_seq != record.seq:
                raw._fetched_records = [record] + [r for r in all_records if r.user_key.startswith(blob_prefix)]
                fresh = self._decode(store)
                raw._fetched_records = all_records
                if fresh is not None:
                    value = fresh
                    self._decoded[key] = (record.seq, fresh)
            if value is not None:
                values.append(value)
        return values

    def _decode(self, store):
        # The app may replace a large value's file while it is being read.
        for record in store.iterate_records(bad_deserializer_data_handler=lambda key, data: None):
            if isinstance(record.value, str):
                return json.loads(record.value)
        return None


def is_app_running():
    # Chromium's lock links to "<host>-<pid>". A closed app leaves its cache saying what was running.
    try:
        owner_pid = os.readlink(APP_DIR / "SingletonLock").rsplit("-", 1)[1]
    except OSError:
        return False
    return os.path.exists(f"/proc/{owner_pid}")


def database_signature():
    return sorted((entry.name, entry.stat().st_size, entry.stat().st_mtime_ns) for entry in os.scandir(LEVELDB_DIR))


def open_request_kind(thread):
    request = thread.get("pendingRuntimeRequest")
    if not request or request.get("blocking") is False or request["kind"] == "auth_refresh":
        return None
    return request["kind"]


def is_active(thread):
    return thread["status"] in ACTIVE_STATUSES or bool(thread.get("pendingBackgroundTasks"))


def is_listed(thread):
    lineage = thread.get("lineage") or {}
    return not (
        thread.get("deletedAt")
        or thread.get("archivedAt")
        or lineage.get("relationshipToParent") == "subagent"
        or lineage.get("sideChat")
        or lineage.get("workflowStep")
    )


def roots_with_subagent_approval(threads):
    return {
        thread["lineage"]["rootThreadId"]
        for thread in threads
        if (thread.get("lineage") or {}).get("relationshipToParent") == "subagent"
        and thread.get("creationSource") != "provider"
        and thread["status"] in ACTIVE_STATUSES
        and open_request_kind(thread) not in (None, "user_input")
    }


def phase_of(thread, approval_roots):
    kind = open_request_kind(thread)
    if kind == "user_input":
        return "input"
    if kind or thread["id"] in approval_roots:
        return "approval"
    return "working" if is_active(thread) else None


def active_agents(shell, label):
    if shell["schemaVersion"] not in SUPPORTED_SHELL_SCHEMA_VERSIONS:
        raise ValueError(f"T3 Code cache schema {shell['schemaVersion']} is not supported")
    threads = shell["snapshot"]["threads"]
    approval_roots = roots_with_subagent_approval(threads)
    for thread in filter(is_listed, threads):
        phase = phase_of(thread, approval_roots)
        if phase:
            yield {"title": f"{thread['title']} · {label}", "phase": phase}


def remote_agents(cache):
    local_id = LOCAL_ENVIRONMENT_ID_PATH.read_text().strip()
    configs, shells = cache.read(skipped_environment_id=local_id)
    labels = {config["environmentId"]: config["config"]["environment"]["label"] for config in configs}
    return [
        agent
        for shell in shells
        for agent in active_agents(shell, labels.get(shell["environmentId"], "Remote"))
    ]


def watch(tables):
    cache = AppCache(tables)
    report = {"agents": []}
    read_signature = None
    failed_reads = 0
    while True:
        try:
            if not is_app_running():
                report, read_signature = {"agents": []}, None
            elif (signature := database_signature()) != read_signature:
                report, read_signature = {"agents": remote_agents(cache)}, signature
                tables.forget_deleted()
            failed_reads = 0
        except Exception as error:
            failed_reads += 1
            if failed_reads >= FAILED_READS_BEFORE_REPORTING:
                report = {"error": f"{type(error).__name__}: {error}"}
        # Printed even when unchanged: the pill takes silence to mean this process died.
        print(json.dumps(report), flush=True)
        time.sleep(REFRESH_INTERVAL_SECONDS)


if __name__ == "__main__":
    try:
        watch(speed_up_decoder())
    except BrokenPipeError:
        sys.exit(0)
