# 감시 폴더(watchfiles)·SQLite BEGIN IMMEDIATE 만료형 리스(worker_lease)·영속 작업 큐(jobs)·VACUUM INTO 온라인 스냅샷 백업·백그라운드 담당 (docs/design.md §6, §8.4)
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import threading
import time
import uuid

from gonlith import entries
from gonlith.config import semantic_installed, semantic_removal_marker
from gonlith.ingest import sha256_hex
from gonlith.mirror import is_inside_mirror
from gonlith.service import MemoryService, ServiceError
from gonlith.store import Store, StoreError
from gonlith.tidy import exact_duplicate_groups
from gonlith.verify import replay

SCHEMA = """
CREATE TABLE IF NOT EXISTS worker_lease (
    role TEXT PRIMARY KEY,
    owner_id TEXT NOT NULL,
    pid INTEGER NOT NULL,
    acquired_at REAL NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    status TEXT NOT NULL,
    owner_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0,
    error TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_status_id ON jobs (status, id);
CREATE TABLE IF NOT EXISTS watch_folders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    path TEXT UNIQUE NOT NULL,
    space TEXT NOT NULL,
    include_extensions TEXT NOT NULL,
    exclude_patterns TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS watched_files (
    folder_id INTEGER NOT NULL,
    file_path TEXT PRIMARY KEY,
    raw_hash TEXT NOT NULL,
    doc_position INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS watched_files_folder ON watched_files (folder_id);
"""


LOGGER = logging.getLogger("gonlith.watch")
WATCHER_ROLE = "watcher"
WATCH_CLIENT = "watcher"
BACKUP_GLOB = "gonlith-*.db"
BACKUP_STAMP_FORMAT = "gonlith-%Y%m%dT%H%M%S%fZ"
PARTIAL_SUFFIX = ".partial"
RENEWALS_PER_TTL = 3


class WatchError(ValueError):
    pass


class SyncInterrupted(RuntimeError):
    pass


def lease_keeper(lease, role, owner_id, ttl_seconds, *, stop_event=None):
    interval = float(ttl_seconds) / RENEWALS_PER_TTL
    due = [time.monotonic() + interval]

    def keep_alive():
        if stop_event is not None and stop_event.is_set():
            raise SyncInterrupted("worker is stopping")
        if time.monotonic() < due[0]:
            return
        if not lease.acquire(role, owner_id, ttl_seconds)[0]:
            raise SyncInterrupted(f"lease {role} was taken over")
        due[0] = time.monotonic() + interval

    return keep_alive


class WorkerLease:
    def __init__(self, connection):
        self.connection = connection
        self.connection.executescript(SCHEMA)

    def acquire(self, role, owner_id, ttl_seconds, *, now=None):
        ts = time.time() if now is None else float(now)
        expires = ts + float(ttl_seconds)
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                "SELECT owner_id, expires_at FROM worker_lease WHERE role = ?",
                (role,),
            ).fetchone()
            if row is not None and row[0] != owner_id and float(row[1]) > ts:
                cursor.execute("COMMIT")
                return False, False
            taken_over = row is not None and row[0] != owner_id
            cursor.execute(
                "INSERT INTO worker_lease(role, owner_id, pid, acquired_at, expires_at) VALUES (?, ?, ?, ?, ?) "
                "ON CONFLICT(role) DO UPDATE SET owner_id = excluded.owner_id, pid = excluded.pid, "
                "acquired_at = excluded.acquired_at, expires_at = excluded.expires_at",
                (role, owner_id, os.getpid(), ts, expires),
            )
            cursor.execute("COMMIT")
            return True, taken_over
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def release(self, role, owner_id):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM worker_lease WHERE role = ? AND owner_id = ?", (role, owner_id))
            released = cursor.rowcount > 0
            cursor.execute("COMMIT")
            return released
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def holder(self, role):
        row = self.connection.execute(
            "SELECT role, owner_id, pid, acquired_at, expires_at FROM worker_lease WHERE role = ?",
            (role,),
        ).fetchone()
        if row is None:
            return None
        return {
            "role": row[0],
            "owner_id": row[1],
            "pid": row[2],
            "acquired_at": row[3],
            "expires_at": row[4],
        }


class JobQueue:
    def __init__(self, connection):
        self.connection = connection
        self.connection.executescript(SCHEMA)

    def enqueue(self, kind, payload):
        now = entries.now_timestamp()
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "INSERT INTO jobs(kind, payload_json, status, owner_id, attempts, error, created_at, updated_at) "
                "VALUES (?, ?, 'pending', NULL, 0, NULL, ?, ?)",
                (kind, json.dumps(payload, ensure_ascii=False), now, now),
            )
            job_id = cursor.lastrowid
            cursor.execute("COMMIT")
            return job_id
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def claim_next(self, owner_id):
        now = entries.now_timestamp()
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            row = cursor.execute(
                "SELECT id, kind, payload_json, attempts FROM jobs WHERE status = 'pending' ORDER BY id LIMIT 1"
            ).fetchone()
            if row is None:
                cursor.execute("COMMIT")
                return None
            cursor.execute(
                "UPDATE jobs SET status = 'running', owner_id = ?, attempts = attempts + 1, updated_at = ? WHERE id = ?",
                (owner_id, now, row[0]),
            )
            cursor.execute("COMMIT")
            return {
                "id": row[0],
                "kind": row[1],
                "payload": json.loads(row[2]),
                "attempts": row[3] + 1,
            }
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def complete(self, job_id):
        now = entries.now_timestamp()
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("UPDATE jobs SET status = 'completed', error = NULL, updated_at = ? WHERE id = ?", (now, job_id))
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def fail(self, job_id, error_text):
        now = entries.now_timestamp()
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("UPDATE jobs SET status = 'failed', error = ?, updated_at = ? WHERE id = ?", (error_text, now, job_id))
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def requeue_stale_running(self):
        now = entries.now_timestamp()
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("UPDATE jobs SET status = 'pending', owner_id = NULL, updated_at = ? WHERE status = 'running'", (now,))
            count = cursor.rowcount
            cursor.execute("COMMIT")
            return count
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def list_jobs(self, *, status=None, limit=50):
        if status:
            rows = self.connection.execute(
                "SELECT id, kind, payload_json, status, owner_id, attempts, error, created_at, updated_at "
                "FROM jobs WHERE status = ? ORDER BY id DESC LIMIT ?",
                (status, limit),
            ).fetchall()
        else:
            rows = self.connection.execute(
                "SELECT id, kind, payload_json, status, owner_id, attempts, error, created_at, updated_at "
                "FROM jobs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": r[0],
                "kind": r[1],
                "payload": json.loads(r[2]),
                "status": r[3],
                "owner_id": r[4],
                "attempts": r[5],
                "error": r[6],
                "created_at": r[7],
                "updated_at": r[8],
            }
            for r in rows
        ]


def list_backups(home, settings):
    backups_dir = Path(home) / settings["storage"]["backups_dir"]
    if not backups_dir.is_dir():
        return []
    files = sorted(backups_dir.glob(BACKUP_GLOB), reverse=True)
    return [
        {
            "name": p.name,
            "path": str(p),
            "size_bytes": p.stat().st_size,
        }
        for p in files
    ]


def create_backup(home, connection, settings):
    backups_dir = Path(home) / settings["storage"]["backups_dir"]
    backups_dir.mkdir(parents=True, exist_ok=True)
    target = backups_dir / f"{datetime.now(timezone.utc).strftime(BACKUP_STAMP_FORMAT)}.db"
    partial = target.with_name(target.name + PARTIAL_SUFFIX)
    try:
        connection.execute("VACUUM INTO ?", (str(partial),))
        verify_store = Store(partial, settings["storage"]["busy_timeout_seconds"], False)
        try:
            state = replay(verify_store)
        finally:
            verify_store.close()
        if not state.ok:
            raise WatchError("backup verification failed")
        os.replace(partial, target)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise
    keep = max(1, int(settings["storage"]["backup_keep_count"]))
    all_backups = sorted(backups_dir.glob(BACKUP_GLOB), reverse=True)
    pruned = []
    for old in all_backups[keep:]:
        old.unlink(missing_ok=True)
        pruned.append(old.name)
    return {
        "path": str(target),
        "name": target.name,
        "size_bytes": target.stat().st_size,
        "entries": state.size,
        "verified_ok": True,
        "pruned": pruned,
        "kept_backups": len(all_backups[:keep]),
    }


def _last_position(connection):
    return connection.execute("SELECT MAX(position) FROM log").fetchone()[0]


def _backup_last_position(path):
    connection = sqlite3.connect(f"{Path(path).resolve().as_uri()}?immutable=1", uri=True)
    try:
        return _last_position(connection)
    except sqlite3.DatabaseError:
        return None
    finally:
        connection.close()


def backup_due(home, connection, settings, *, now=None):
    interval_seconds = float(settings["storage"]["backup_interval_hours"]) * 3600
    last_position = _last_position(connection)
    if interval_seconds <= 0 or not last_position:
        return False
    backups = list_backups(home, settings)
    if not backups:
        return True
    newest = Path(backups[0]["path"])
    taken_at = datetime.strptime(newest.stem, BACKUP_STAMP_FORMAT).replace(tzinfo=timezone.utc)
    age_seconds = ((now or datetime.now(timezone.utc)) - taken_at).total_seconds()
    return age_seconds >= interval_seconds and _backup_last_position(newest) != last_position


def _should_exclude(path, root, exclude_patterns):
    try:
        rel_parts = path.relative_to(root).parts
    except ValueError:
        return True
    for part in rel_parts:
        if part in exclude_patterns:
            return True
    return False


def _matching_files(folder_path, include_extensions, exclude_patterns):
    root = Path(folder_path).expanduser().resolve()
    ext_set = {ext.lower() if ext.startswith(".") else f".{ext.lower()}" for ext in include_extensions}
    excl_set = set(exclude_patterns)
    matched, unreadable = [], []
    for dirpath, dirnames, filenames in os.walk(root, onerror=lambda error: unreadable.append(Path(error.filename))):
        dirnames[:] = [d for d in dirnames if d not in excl_set]
        base = Path(dirpath)
        for fname in sorted(filenames):
            if fname in excl_set:
                continue
            full = base / fname
            if full.suffix.lower() not in ext_set:
                continue
            if not _should_exclude(full, root, excl_set):
                matched.append(full)
    if root in unreadable:
        raise WatchError(f"watch folder cannot be read: {root}")
    return sorted(matched), unreadable


class WatchManager:
    def __init__(self, service):
        self.service = service
        self.connection = service.store.connection
        self.connection.executescript(SCHEMA)
        self.lease = WorkerLease(self.connection)
        self.jobs = JobQueue(self.connection)
        self._failed_mtimes = {}

    def preview_folder(self, path, *, include_extensions=None, exclude_patterns=None):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise WatchError(f"watch folder does not exist: {resolved}")
        watch_cfg = self.service.settings["watch"]
        inc = list(include_extensions if include_extensions is not None else watch_cfg["include_extensions"])
        exc = list(exclude_patterns if exclude_patterns is not None else watch_cfg["exclude_patterns"])
        files, _ = _matching_files(resolved, inc, exc)
        est_ms = len(files) * int(watch_cfg["estimate_ms_per_file"])
        return {
            "path": str(resolved),
            "file_count": len(files),
            "estimated_ms": est_ms,
            "include_extensions": inc,
            "exclude_patterns": exc,
        }

    def add_folder(self, path, *, space=None, include_extensions=None, exclude_patterns=None):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise WatchError(f"watch folder does not exist: {resolved}")
        if is_inside_mirror(resolved, self.service.mirror.mirror_dir):
            raise WatchError("cannot watch a folder that overlaps with the Gonlith mirror folder")
        preview = self.preview_folder(resolved, include_extensions=include_extensions, exclude_patterns=exclude_patterns)
        target_space = space or self.service.default_space
        now = entries.now_timestamp()
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            existing = cursor.execute("SELECT id, space FROM watch_folders WHERE path = ?", (str(resolved),)).fetchone()
            if existing is not None:
                folder_id, target_space = existing
            else:
                cursor.execute(
                    "INSERT INTO watch_folders(path, space, include_extensions, exclude_patterns, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (
                        str(resolved),
                        target_space,
                        json.dumps(preview["include_extensions"]),
                        json.dumps(preview["exclude_patterns"]),
                        now,
                    ),
                )
                folder_id = cursor.lastrowid
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        return {"id": folder_id, "space": target_space, **preview}

    def list_folders(self):
        rows = self.connection.execute(
            "SELECT id, path, space, include_extensions, exclude_patterns, created_at FROM watch_folders ORDER BY id"
        ).fetchall()
        out = []
        for row in rows:
            tracked = self.connection.execute(
                "SELECT COUNT(*) FROM watched_files WHERE folder_id = ?", (row[0],)
            ).fetchone()[0]
            out.append(
                {
                    "id": row[0],
                    "path": row[1],
                    "space": row[2],
                    "include_extensions": json.loads(row[3]),
                    "exclude_patterns": json.loads(row[4]),
                    "created_at": row[5],
                    "tracked_files": tracked,
                }
            )
        return out

    def remove_folder(self, folder_id):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM watched_files WHERE folder_id = ?", (folder_id,))
            cursor.execute("DELETE FROM watch_folders WHERE id = ?", (folder_id,))
            removed = cursor.rowcount > 0
            cursor.execute("COMMIT")
            return removed
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def _folder_row(self, folder_id):
        row = self.connection.execute(
            "SELECT id, path, space, include_extensions, exclude_patterns FROM watch_folders WHERE id = ?",
            (folder_id,),
        ).fetchone()
        if row is None:
            raise WatchError(f"watch folder {folder_id} not found")
        return {
            "id": row[0],
            "path": Path(row[1]),
            "space": row[2],
            "include_extensions": json.loads(row[3]),
            "exclude_patterns": json.loads(row[4]),
        }

    def _write(self, statement, parameters):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(statement, parameters)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def _retire_document(self, position, file_path, reason):
        document = self.service.state.documents.get(position)
        if document is None or document["status"] != "active" or document["client"] != WATCH_CLIENT:
            return
        still_used = self.connection.execute(
            "SELECT 1 FROM watched_files WHERE doc_position = ? AND file_path <> ? LIMIT 1", (position, file_path)
        ).fetchone()
        if still_used is None:
            self.service.forget(position, client=WATCH_CLIENT, writer="human", reason=reason)

    def sync_folder(self, folder_id, *, full=True, keep_alive=None):
        folder = self._folder_row(folder_id)
        result = {
            "folder_id": folder_id,
            "added": 0,
            "updated": 0,
            "deleted": 0,
            "unchanged": 0,
            "errors": [],
            "in_progress": False,
        }
        role, owner = f"sync:{folder_id}", uuid.uuid4().hex
        ttl = float(self.service.settings["watch"]["lease_ttl_seconds"])
        if not self.lease.acquire(role, owner, ttl)[0]:
            return {**result, "in_progress": True}
        keep_sync_lease = lease_keeper(self.lease, role, owner, ttl)

        def keep_all_alive():
            keep_sync_lease()
            if keep_alive is not None:
                keep_alive()

        try:
            self._sync_locked(folder, result, full, keep_all_alive)
        finally:
            self.lease.release(role, owner)
        return result

    def _sync_locked(self, folder, result, full, keep_alive):
        if not folder["path"].is_dir():
            raise WatchError(f"watch folder missing on disk: {folder['path']}")
        current_files, unreadable = _matching_files(
            folder["path"], folder["include_extensions"], folder["exclude_patterns"]
        )
        result["errors"].extend({"file": str(path), "error": "folder cannot be read"} for path in unreadable)
        tracked = {
            row[0]: {"raw_hash": row[1], "doc_position": row[2], "mtime_ns": row[3]}
            for row in self.connection.execute(
                "SELECT file_path, raw_hash, doc_position, mtime_ns FROM watched_files WHERE folder_id = ?",
                (folder["id"],),
            )
        }
        for path in current_files:
            keep_alive()
            self._sync_file(folder, path, tracked.get(str(path)), result, full)

        present = {str(path) for path in current_files}
        for file_str, prev in tracked.items():
            if file_str in present or any(Path(file_str).is_relative_to(path) for path in unreadable):
                continue
            keep_alive()
            if not folder["path"].is_dir():
                raise WatchError(f"watch folder missing on disk: {folder['path']}")
            try:
                self._retire_document(prev["doc_position"], file_str, "watch:deleted")
            except ServiceError as error:
                result["errors"].append({"file": file_str, "error": str(error)})
                continue
            self._write("DELETE FROM watched_files WHERE file_path = ?", (file_str,))
            self.service.problems_store.clear(file_str)
            result["deleted"] += 1

    def _sync_file(self, folder, path, prev, result, full):
        file_str = str(path)
        try:
            mtime_ns = path.stat().st_mtime_ns
            if not full and self._failed_mtimes.get(file_str) == mtime_ns:
                return
            if not full and prev is not None and prev["mtime_ns"] == mtime_ns:
                result["unchanged"] += 1
                return
            raw_bytes = path.read_bytes()
        except OSError as error:
            result["errors"].append({"file": file_str, "error": str(error)})
            return
        digest = sha256_hex(raw_bytes)
        if prev is not None and prev["raw_hash"] == digest:
            if prev["mtime_ns"] != mtime_ns:
                self._write("UPDATE watched_files SET mtime_ns = ? WHERE file_path = ?", (mtime_ns, file_str))
            result["unchanged"] += 1
            return
        self.service.problems_store.clear(file_str)
        try:
            outcome = self.service.ingest_bytes(
                path.name,
                raw_bytes,
                source_kind="file",
                source_uri=file_str,
                space=folder["space"],
                client=WATCH_CLIENT,
                writer="human",
                copy_blob=False,
            )
            if prev is not None and prev["doc_position"] != outcome["id"]:
                self._retire_document(prev["doc_position"], file_str, "watch:updated")
        except ServiceError as error:
            if not isinstance(error.__cause__, StoreError):
                self._failed_mtimes[file_str] = mtime_ns
            result["errors"].append({"file": file_str, "error": str(error)})
            return
        self._failed_mtimes.pop(file_str, None)
        self._write(
            "INSERT INTO watched_files(folder_id, file_path, raw_hash, doc_position, mtime_ns) VALUES (?, ?, ?, ?, ?) "
            "ON CONFLICT(file_path) DO UPDATE SET folder_id = excluded.folder_id, raw_hash = excluded.raw_hash, "
            "doc_position = excluded.doc_position, mtime_ns = excluded.mtime_ns",
            (folder["id"], file_str, digest, outcome["id"], mtime_ns),
        )
        result["added" if prev is None else "updated"] += 1

    def sync_all(self, *, full=True, keep_alive=None):
        results = []
        for folder in self.list_folders():
            try:
                results.append(self.sync_folder(folder["id"], full=full, keep_alive=keep_alive))
            except WatchError as error:
                results.append({"folder_id": folder["id"], "error": str(error)})
        return results

    def process_jobs(self, owner_id):
        processed = []
        while True:
            job = self.jobs.claim_next(owner_id)
            if job is None:
                break
            try:
                if job["kind"] == "sync_folder":
                    self.sync_folder(int(job["payload"]["folder_id"]))
                elif job["kind"] == "backup":
                    create_backup(self.service.home, self.connection, self.service.settings)
                else:
                    raise WatchError(f"unknown job kind {job['kind']!r}")
                self.jobs.complete(job["id"])
                processed.append({"id": job["id"], "kind": job["kind"], "status": "completed"})
            except Exception as error:
                self.jobs.fail(job["id"], str(error))
                processed.append({"id": job["id"], "kind": job["kind"], "status": "failed", "error": str(error)})
        return processed


class BackgroundWorker:
    def __init__(self, home, settings, *, default_space=None, owner_id=None):
        self.home = Path(home)
        self.settings = settings
        self.default_space = default_space
        self.owner_id = owner_id or uuid.uuid4().hex
        self.ttl_seconds = float(settings["watch"]["lease_ttl_seconds"])
        self.tick_seconds = self.ttl_seconds / RENEWALS_PER_TTL
        self.stop_event = threading.Event()
        self._thread = None
        self._backup_retry_at = 0.0
        self._tidied_root = None

    def start(self):
        self._thread = threading.Thread(target=self.run, name="gonlith-background", daemon=True)
        self._thread.start()

    def stop(self):
        self.stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=self.settings["watch"]["stop_wait_seconds"])

    def run(self):
        store = Store.open(self.home, self.settings)
        lease = WorkerLease(store.connection)
        try:
            while not self.stop_event.is_set():
                try:
                    acquired, taken_over = lease.acquire(WATCHER_ROLE, self.owner_id, self.ttl_seconds)
                    if acquired:
                        self._hold(store, lease, taken_over)
                except SyncInterrupted:
                    continue
                except Exception:
                    LOGGER.exception("background worker failed; retrying")
                self.stop_event.wait(self.tick_seconds)
        finally:
            lease.release(WATCHER_ROLE, self.owner_id)
            store.close()

    def _hold(self, store, lease, taken_over):
        if taken_over:
            JobQueue(store.connection).requeue_stale_running()
        keep_alive = lease_keeper(lease, WATCHER_ROLE, self.owner_id, self.ttl_seconds, stop_event=self.stop_event)
        while not self.stop_event.is_set():
            keep_alive()
            self._backup_if_due(store.connection)
            if self._has_work(store.connection):
                service = MemoryService(
                    self.home, self.settings, session=self.owner_id, default_space=self.default_space
                )
                try:
                    self._tidy(service)
                    self._embed(service, keep_alive)
                    self._serve_folders(WatchManager(service), keep_alive)
                finally:
                    service.close()
            else:
                self.stop_event.wait(self.tick_seconds)

    def _available_paths(self, connection):
        return [row[0] for row in connection.execute("SELECT path FROM watch_folders ORDER BY id") if Path(row[0]).is_dir()]

    def _has_work(self, connection):
        pending = connection.execute("SELECT 1 FROM jobs WHERE status = 'pending' LIMIT 1").fetchone()
        return pending is not None or bool(self._available_paths(connection)) or self._semantic_backlog(connection) or self._duplicates_waiting(connection)

    def _duplicates_waiting(self, connection):
        if not self.settings["tidy"]["auto_exact_duplicates"]:
            return False
        row = connection.execute("SELECT value FROM index_meta WHERE key = 'root'").fetchone()
        return row is not None and row[0] != self._tidied_root and bool(exact_duplicate_groups(connection))

    def _tidy(self, service):
        if self._duplicates_waiting(service.store.connection):
            service.tidy_exact_duplicates()
            self._tidied_root = service.store.connection.execute("SELECT value FROM index_meta WHERE key = 'root'").fetchone()[0]

    def _semantic_backlog(self, connection):
        if not semantic_installed(self.home, self.settings):
            if semantic_removal_marker(self.home, self.settings).exists():
                from gonlith.semantic import remove_model

                remove_model(self.home, self.settings)
            return False
        from gonlith.semantic import backlog

        row = connection.execute("SELECT value FROM index_meta WHERE key = 'root'").fetchone()
        return row is not None and backlog(self.home, self.settings, row[0])

    def _embed(self, service, keep_alive):
        if self._semantic_backlog(service.store.connection):
            service.embed_pending(keep_alive=keep_alive)

    def _backup_if_due(self, connection):
        if time.monotonic() < self._backup_retry_at or not backup_due(self.home, connection, self.settings):
            return
        try:
            create_backup(self.home, connection, self.settings)
        except (WatchError, sqlite3.Error, OSError):
            self._backup_retry_at = time.monotonic() + float(self.settings["storage"]["backup_interval_hours"]) * 3600
            LOGGER.exception("automatic backup failed")

    def _serve_folders(self, manager, keep_alive):
        from watchfiles import watch

        manager.process_jobs(self.owner_id)
        for result in manager.sync_all(keep_alive=keep_alive):
            if "error" in result:
                LOGGER.warning("%s", result["error"])
        self._backup_if_due(manager.connection)
        paths = self._available_paths(manager.connection)
        if not paths:
            return
        catch_up = True
        for changes in watch(
            *paths,
            debounce=int(self.settings["watch"]["debounce_ms"]),
            rust_timeout=int(self.tick_seconds * 1000),
            yield_on_timeout=True,
            stop_event=self.stop_event,
        ):
            keep_alive()
            manager.process_jobs(self.owner_id)
            if changes or catch_up:
                manager.sync_all(full=False, keep_alive=keep_alive)
            catch_up = catch_up and bool(changes)
            self._tidy(manager.service)
            self._embed(manager.service, keep_alive)
            self._backup_if_due(manager.connection)
            if self._available_paths(manager.connection) != paths:
                return
