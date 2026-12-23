# 감시 폴더(watchfiles)·SQLite BEGIN IMMEDIATE 만료형 리스(worker_lease)·영속 작업 큐(jobs)·VACUUM INTO 온라인 스냅샷 백업 (docs/design.md §6, §8.4)
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import time
import uuid

from gonlith import entries
from gonlith.ingest import sha256_hex
from gonlith.mirror import is_inside_mirror
from gonlith.service import ServiceError
from gonlith.store import Store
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


class WatchError(ValueError):
    pass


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
    files = sorted(backups_dir.glob("gonlith-*.db"), reverse=True)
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
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    target = backups_dir / f"gonlith-{stamp}.db"
    connection.execute("VACUUM INTO ?", (str(target),))
    verify_store = Store(target, settings["storage"]["busy_timeout_seconds"], False)
    try:
        state = replay(verify_store)
    finally:
        verify_store.close()
    if not state.ok:
        target.unlink(missing_ok=True)
        raise WatchError("backup verification failed")
    keep = max(1, int(settings["storage"]["backup_keep_count"]))
    all_backups = sorted(backups_dir.glob("gonlith-*.db"), reverse=True)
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
    matched = []
    for dirpath, dirnames, filenames in os.walk(root):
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
    return sorted(matched)


class WatchManager:
    def __init__(self, service):
        self.service = service
        self.connection = service.store.connection
        self.connection.executescript(SCHEMA)
        self.lease = WorkerLease(self.connection)
        self.jobs = JobQueue(self.connection)

    def preview_folder(self, path, *, include_extensions=None, exclude_patterns=None):
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_dir():
            raise WatchError(f"watch folder does not exist: {resolved}")
        watch_cfg = self.service.settings["watch"]
        inc = list(include_extensions if include_extensions is not None else watch_cfg["include_extensions"])
        exc = list(exclude_patterns if exclude_patterns is not None else watch_cfg["exclude_patterns"])
        files = _matching_files(resolved, inc, exc)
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
            existing = cursor.execute("SELECT id FROM watch_folders WHERE path = ?", (str(resolved),)).fetchone()
            if existing is not None:
                folder_id = existing[0]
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

    def sync_folder(self, folder_id):
        folder = self._folder_row(folder_id)
        if not folder["path"].is_dir():
            raise WatchError(f"watch folder missing on disk: {folder['path']}")
        current_files = _matching_files(folder["path"], folder["include_extensions"], folder["exclude_patterns"])
        current_map = {str(p): p for p in current_files}
        tracked_rows = self.connection.execute(
            "SELECT file_path, raw_hash, doc_position, mtime_ns FROM watched_files WHERE folder_id = ?",
            (folder_id,),
        ).fetchall()
        tracked = {r[0]: {"raw_hash": r[1], "doc_position": r[2], "mtime_ns": r[3]} for r in tracked_rows}

        added = updated = deleted = unchanged = 0
        errors = []

        for file_str, path in current_map.items():
            try:
                stat_res = path.stat()
                raw_bytes = path.read_bytes()
                digest = sha256_hex(raw_bytes)
            except OSError as error:
                errors.append({"file": file_str, "error": str(error)})
                continue
            prev = tracked.get(file_str)
            if prev is not None and prev["raw_hash"] == digest:
                unchanged += 1
                continue
            if prev is not None:
                try:
                    if prev["doc_position"] in self.service.state.documents and self.service.state.documents[prev["doc_position"]]["status"] == "active":
                        self.service.forget(prev["doc_position"], client="watcher", writer="human", reason="watch:updated")
                except ServiceError:
                    pass
            try:
                outcome = self.service.ingest_bytes(
                    path.name,
                    raw_bytes,
                    source_kind="file",
                    source_uri=file_str,
                    space=folder["space"],
                    client="watcher",
                    writer="human",
                    copy_blob=False,
                )
            except ServiceError as error:
                errors.append({"file": file_str, "error": str(error)})
                continue
            cursor = self.connection.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                cursor.execute(
                    "INSERT INTO watched_files(folder_id, file_path, raw_hash, doc_position, mtime_ns) VALUES (?, ?, ?, ?, ?) "
                    "ON CONFLICT(file_path) DO UPDATE SET folder_id = excluded.folder_id, raw_hash = excluded.raw_hash, "
                    "doc_position = excluded.doc_position, mtime_ns = excluded.mtime_ns",
                    (folder_id, file_str, digest, outcome["id"], stat_res.st_mtime_ns),
                )
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
            if prev is None:
                added += 1
            else:
                updated += 1

        for file_str, prev in tracked.items():
            if file_str in current_map:
                continue
            try:
                if prev["doc_position"] in self.service.state.documents and self.service.state.documents[prev["doc_position"]]["status"] == "active":
                    self.service.forget(prev["doc_position"], client="watcher", writer="human", reason="watch:deleted")
            except ServiceError as error:
                errors.append({"file": file_str, "error": str(error)})
            cursor = self.connection.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                cursor.execute("DELETE FROM watched_files WHERE file_path = ?", (file_str,))
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
            deleted += 1

        return {"folder_id": folder_id, "added": added, "updated": updated, "deleted": deleted, "unchanged": unchanged, "errors": errors}

    def sync_all(self):
        return [self.sync_folder(folder["id"]) for folder in self.list_folders()]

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

    def run_once(self, owner_id=None, *, now=None):
        owner = owner_id or uuid.uuid4().hex
        ttl = float(self.service.settings["watch"]["lease_ttl_seconds"])
        acquired, taken_over = self.lease.acquire("watcher", owner, ttl, now=now)
        if not acquired:
            return {"acquired": False, "owner_id": owner, "taken_over": False, "jobs": [], "folders": []}
        requeued = self.jobs.requeue_stale_running() if taken_over else 0
        jobs_done = self.process_jobs(owner)
        folders_done = self.sync_all()
        return {
            "acquired": True,
            "owner_id": owner,
            "taken_over": taken_over,
            "requeued_stale_jobs": requeued,
            "jobs": jobs_done,
            "folders": folders_done,
        }

    def watch_live(self, owner_id=None, *, stop_event=None):
        from watchfiles import watch

        owner = owner_id or uuid.uuid4().hex
        ttl = float(self.service.settings["watch"]["lease_ttl_seconds"])
        debounce_ms = int(self.service.settings["watch"]["debounce_ms"])
        acquired, taken_over = self.lease.acquire("watcher", owner, ttl)
        if not acquired:
            raise WatchError("another background watcher currently holds the lease")
        if taken_over:
            self.jobs.requeue_stale_running()
        try:
            self.process_jobs(owner)
            self.sync_all()
            folders = self.list_folders()
            if not folders:
                return
            paths = [folder["path"] for folder in folders]
            for _changes in watch(*paths, debounce=debounce_ms, stop_event=stop_event):
                still_held, _ = self.lease.acquire("watcher", owner, ttl)
                if not still_held:
                    break
                self.process_jobs(owner)
                self.sync_all()
        finally:
            self.lease.release("watcher", owner)
