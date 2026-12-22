# /// script
# requires-python = ">=3.11"
# dependencies = [
#     "ccl_chromium_reader @ git+https://github.com/cclgroupltd/ccl_chromium_reader@ba41fda2cb9332bf4d94fd96294b3e4b34f2d9ec",
# ]
# ///
"""Prints the active agents on the other machines the T3 Code desktop app is connected to.

The app keeps each machine's thread list in its IndexedDB, so no access to those machines is needed.
The cache is private to T3 Code: an unknown layout fails instead of reporting a wrong count.
"""

import json
import os
import sys
from pathlib import Path

from ccl_chromium_reader import ccl_chromium_indexeddb

APP_DIR = Path.home() / ".config/t3code-v2"
INDEXED_DB_PREFIX = str(APP_DIR / "IndexedDB/t3code_app_0.indexeddb.")
LOCAL_ENVIRONMENT_ID_PATH = Path.home() / ".t3/userdata/environment-id"
CACHE_DATABASE = "t3code:connection-runtime"
SHELL_SCHEMA_VERSION = 3
ACTIVE_STATUSES = {"preparing", "starting", "running", "waiting"}
READ_ATTEMPTS = 2


def is_app_running():
    # Chromium's lock links to "<host>-<pid>". A closed app leaves its cache saying what was running.
    try:
        owner_pid = os.readlink(APP_DIR / "SingletonLock").rsplit("-", 1)[1]
    except OSError:
        return False
    return os.path.exists(f"/proc/{owner_pid}")


def latest_values(database, store_name):
    latest = {}
    records = database[store_name].iterate_records(
        live_only=True,
        # The app may replace a large value's file while it is being read.
        bad_deserializer_data_handler=lambda key, data: None,
    )
    for record in records:
        key = str(record.key)
        if key not in latest or record.ldb_seq_no > latest[key].ldb_seq_no:
            latest[key] = record
    return [json.loads(record.value) for record in latest.values() if isinstance(record.value, str)]


def read_cache():
    index = ccl_chromium_indexeddb.WrappedIndexDB(INDEXED_DB_PREFIX + "leveldb", INDEXED_DB_PREFIX + "blob")
    database_id = next(found for found in index.database_ids if found.name == CACHE_DATABASE)
    database = index[database_id.dbid_no]
    labels = {
        entry["environmentId"]: entry["config"]["environment"]["label"]
        for entry in latest_values(database, "server-config")
    }
    return latest_values(database, "shell"), labels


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
    if shell["schemaVersion"] != SHELL_SCHEMA_VERSION:
        raise ValueError(f"T3 Code cache schema {shell['schemaVersion']} is not supported")
    threads = shell["snapshot"]["threads"]
    approval_roots = roots_with_subagent_approval(threads)
    for thread in filter(is_listed, threads):
        phase = phase_of(thread, approval_roots)
        if phase:
            yield {"title": f"{thread['title']} · {label}", "phase": phase}


def remote_agents():
    if not is_app_running():
        return []
    local_id = LOCAL_ENVIRONMENT_ID_PATH.read_text().strip()
    shells, labels = read_cache()
    return [
        agent
        for shell in shells
        if shell["environmentId"] != local_id
        for agent in active_agents(shell, labels.get(shell["environmentId"], "Remote"))
    ]


def main():
    for attempts_left in reversed(range(READ_ATTEMPTS)):
        try:
            print(json.dumps(remote_agents()))
            return
        except Exception as error:
            # The app compacts its database while we read it, so one failure is worth a second try.
            if not attempts_left:
                sys.exit(f"{type(error).__name__}: {error}")


if __name__ == "__main__":
    main()
