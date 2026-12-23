# Gonlith SQLite 저장소: genesis 생성, 추가 전용 로그, 로그와 분리된 내용 저장 (docs/format.md §6)
import os
import sqlite3
from pathlib import Path

from gonlith import entries

SCHEMA = """
CREATE TABLE IF NOT EXISTS log (position INTEGER PRIMARY KEY, entry BLOB NOT NULL);
CREATE TABLE IF NOT EXISTS contents (position INTEGER PRIMARY KEY, salt BLOB NOT NULL, content BLOB NOT NULL);
CREATE TRIGGER IF NOT EXISTS log_no_update BEFORE UPDATE ON log BEGIN SELECT RAISE(ABORT, 'append-only'); END;
CREATE TRIGGER IF NOT EXISTS log_no_delete BEFORE DELETE ON log BEGIN SELECT RAISE(ABORT, 'append-only'); END;
"""


ARCHIVE_KIND_MARKER = b'"kind":"archive"'
RESTORE_KIND_MARKER = b'"kind":"restore"'


class StoreError(RuntimeError):
    pass


def _has_table(cursor, name):
    return cursor.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def _current_status(cursor, target):
    target_marker = f'"target":{target},'.encode("ascii")
    rows = cursor.execute(
        "SELECT entry FROM log WHERE position > ? AND instr(entry, ?) > 0 "
        "AND (instr(entry, ?) > 0 OR instr(entry, ?) > 0) ORDER BY position",
        (target, target_marker, ARCHIVE_KIND_MARKER, RESTORE_KIND_MARKER),
    )
    status = "active"
    for (entry,) in rows:
        try:
            body = entries.unwrap(entry)
        except entries.EntryError:
            continue
        if body.get("target") != target:
            continue
        if body.get("kind") == "archive":
            status = "archived"
        elif body.get("kind") == "restore":
            status = "active"
    return status


def sync_folder_warning(home, markers):
    parts = set(Path(home).expanduser().resolve().parts)
    matched = [marker for marker in markers if marker in parts]
    if not matched:
        return None
    return f"data folder appears to be inside a cloud-synced directory ({matched[0]}); SQLite WAL may be damaged by sync tools"


class Store:
    def __init__(self, path, busy_timeout_seconds, fullfsync, wal_autocheckpoint_pages=1000):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.connection = sqlite3.connect(path, timeout=busy_timeout_seconds, isolation_level=None)
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA secure_delete=ON")
        self.connection.execute(f"PRAGMA fullfsync={'ON' if fullfsync else 'OFF'}")
        self.connection.execute(f"PRAGMA checkpoint_fullfsync={'ON' if fullfsync else 'OFF'}")
        self.connection.execute(f"PRAGMA wal_autocheckpoint={int(wal_autocheckpoint_pages)}")
        self.connection.executescript(SCHEMA)

    @classmethod
    def open(cls, home, settings):
        storage = settings["storage"]
        return cls(
            Path(home) / storage["database_file"],
            storage["busy_timeout_seconds"],
            storage["fullfsync"],
            storage["wal_autocheckpoint_pages"],
        )

    def close(self):
        self.connection.close()

    def _transaction(self, work):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            result = work(cursor)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        return result

    def initialize(self):
        origin = entries.ORIGIN_PREFIX + os.urandom(entries.ORIGIN_RANDOM_BYTES).hex()
        body = entries.genesis_body(origin, entries.now_timestamp())
        entries.validate(body, 0)

        def work(cursor):
            if cursor.execute("SELECT 1 FROM log LIMIT 1").fetchone():
                raise StoreError("log is already initialized")
            cursor.execute("INSERT INTO log(position, entry) VALUES (0, ?)", (entries.wrap(body),))

        self._transaction(work)
        return origin

    def append_memory(
        self,
        content,
        *,
        space,
        category,
        valid_from,
        valid_to,
        writer,
        client,
        session,
        source,
        derived_from,
        tags,
        search_words=(),
        check_dedup_hash=None,
    ):
        if not isinstance(content, str) or content == "":
            raise StoreError("content must be a non-empty string")
        try:
            content_bytes = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise StoreError(f"content is not valid Unicode: {error}") from error
        salt = os.urandom(entries.SALT_BYTES)
        body = entries.memory_body(
            space=space,
            category=category,
            digest=entries.content_hash(salt, content_bytes),
            valid_from=valid_from,
            valid_to=valid_to,
            recorded_at=entries.now_timestamp(),
            writer=writer,
            client=client,
            session=session,
            source=source,
            derived_from=derived_from,
            tags=tags,
            search_words=search_words,
        )

        def work(cursor):
            position = cursor.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM log").fetchone()[0]
            if position == 0:
                raise StoreError("log is not initialized")
            if check_dedup_hash is not None and _has_table(cursor, "dedup"):
                rows = cursor.execute(
                    "SELECT position FROM dedup WHERE space = ? AND norm_hash = ? ORDER BY position",
                    (space, check_dedup_hash),
                ).fetchall()
                for (candidate,) in rows:
                    if _current_status(cursor, candidate) == "active":
                        return candidate, True
            entries.validate(body, position)
            for target in body["derived_from"]:
                row = cursor.execute("SELECT entry FROM log WHERE position = ?", (target,)).fetchone()
                if row is None or entries.unwrap(row[0]).get("kind") not in ("memory", "document"):
                    raise StoreError(f"derived_from {target} is not a memory or document")
            cursor.execute("INSERT INTO log(position, entry) VALUES (?, ?)", (position, entries.wrap(body)))
            cursor.execute(
                "INSERT INTO contents(position, salt, content) VALUES (?, ?, ?)", (position, salt, content_bytes)
            )
            if check_dedup_hash is not None and _has_table(cursor, "dedup"):
                cursor.execute(
                    "INSERT OR REPLACE INTO dedup(space, norm_hash, position) VALUES (?, ?, ?)",
                    (space, check_dedup_hash, position),
                )
            return position, False

        result = self._transaction(work)
        return result if check_dedup_hash is not None else result[0]

    def append_archive(self, target, *, writer, client, session, reason):
        body = entries.archive_body(
            target=target,
            recorded_at=entries.now_timestamp(),
            writer=writer,
            client=client,
            session=session,
            reason=reason,
        )

        def work(cursor):
            position = cursor.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM log").fetchone()[0]
            entries.validate(body, position)
            row = cursor.execute("SELECT entry FROM log WHERE position = ?", (target,)).fetchone()
            if row is None or entries.unwrap(row[0]).get("kind") not in ("memory", "document"):
                raise StoreError(f"{target} is not a memory or document")
            if _current_status(cursor, target) != "active":
                raise StoreError(f"{target} is already archived")
            cursor.execute("INSERT INTO log(position, entry) VALUES (?, ?)", (position, entries.wrap(body)))
            if _has_table(cursor, "dedup"):
                cursor.execute("DELETE FROM dedup WHERE position = ?", (target,))
            return position

        return self._transaction(work)

    def append_revise(
        self,
        target,
        content,
        *,
        space,
        category,
        valid_from,
        valid_to,
        tags,
        pinned,
        writer,
        client,
        session,
        reason,
        search_words=(),
        dedup_norm_hash=None,
    ):
        if not isinstance(content, str) or content == "":
            raise StoreError("content must be a non-empty string")
        try:
            content_bytes = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise StoreError(f"content is not valid Unicode: {error}") from error
        salt = os.urandom(entries.SALT_BYTES)
        body = entries.revise_body(
            target=target,
            space=space,
            category=category,
            digest=entries.content_hash(salt, content_bytes),
            valid_from=valid_from,
            valid_to=valid_to,
            tags=tags,
            pinned=pinned,
            recorded_at=entries.now_timestamp(),
            writer=writer,
            client=client,
            session=session,
            reason=reason,
            search_words=search_words,
        )

        def work(cursor):
            position = cursor.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM log").fetchone()[0]
            entries.validate(body, position)
            row = cursor.execute("SELECT entry FROM log WHERE position = ?", (target,)).fetchone()
            if row is None or entries.unwrap(row[0]).get("kind") != "memory":
                raise StoreError(f"{target} is not a memory")
            if _current_status(cursor, target) != "active":
                raise StoreError(f"{target} is not an active memory")
            cursor.execute("INSERT INTO log(position, entry) VALUES (?, ?)", (position, entries.wrap(body)))
            cursor.execute(
                "INSERT INTO contents(position, salt, content) VALUES (?, ?, ?)", (position, salt, content_bytes)
            )
            if dedup_norm_hash is not None and _has_table(cursor, "dedup"):
                cursor.execute(
                    "INSERT OR REPLACE INTO dedup(space, norm_hash, position) VALUES (?, ?, ?)",
                    (space, dedup_norm_hash, target),
                )
            return position

        return self._transaction(work)

    def append_restore(self, target, *, writer, client, session, reason, dedup_space=None, dedup_norm_hash=None):
        body = entries.restore_body(
            target=target,
            recorded_at=entries.now_timestamp(),
            writer=writer,
            client=client,
            session=session,
            reason=reason,
        )

        def work(cursor):
            position = cursor.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM log").fetchone()[0]
            entries.validate(body, position)
            row = cursor.execute("SELECT entry FROM log WHERE position = ?", (target,)).fetchone()
            if row is None or entries.unwrap(row[0]).get("kind") not in ("memory", "document"):
                raise StoreError(f"{target} is not a memory or document")
            if _current_status(cursor, target) != "archived":
                raise StoreError(f"{target} is not archived")
            cursor.execute("INSERT INTO log(position, entry) VALUES (?, ?)", (position, entries.wrap(body)))
            if dedup_space is not None and dedup_norm_hash is not None and _has_table(cursor, "dedup"):
                cursor.execute(
                    "INSERT OR REPLACE INTO dedup(space, norm_hash, position) VALUES (?, ?, ?)",
                    (dedup_space, dedup_norm_hash, target),
                )
            return position

        return self._transaction(work)

    def append_document(
        self,
        content,
        *,
        space,
        title,
        source_kind,
        source_uri,
        media_type,
        raw_hash,
        converter,
        tags,
        writer,
        client,
        session,
    ):
        if not isinstance(content, str) or content == "":
            raise StoreError("document content must be a non-empty string")
        try:
            content_bytes = content.encode("utf-8")
        except UnicodeEncodeError as error:
            raise StoreError(f"content is not valid Unicode: {error}") from error
        salt = os.urandom(entries.SALT_BYTES)
        body = entries.document_body(
            space=space,
            title=title,
            source_kind=source_kind,
            source_uri=source_uri,
            media_type=media_type,
            raw_hash=raw_hash,
            digest=entries.content_hash(salt, content_bytes),
            converter=converter,
            tags=tags,
            recorded_at=entries.now_timestamp(),
            writer=writer,
            client=client,
            session=session,
        )

        def work(cursor):
            position = cursor.execute("SELECT COALESCE(MAX(position) + 1, 0) FROM log").fetchone()[0]
            if position == 0:
                raise StoreError("log is not initialized")
            entries.validate(body, position)
            cursor.execute("INSERT INTO log(position, entry) VALUES (?, ?)", (position, entries.wrap(body)))
            cursor.execute(
                "INSERT INTO contents(position, salt, content) VALUES (?, ?, ?)", (position, salt, content_bytes)
            )
            return position

        return self._transaction(work)

    def entries_from(self, start):
        return self.connection.execute("SELECT position, entry FROM log WHERE position >= ? ORDER BY position", (start,))

    def entry_at(self, position):
        row = self.connection.execute("SELECT entry FROM log WHERE position = ?", (position,)).fetchone()
        return row[0] if row else None

    def content_at(self, position):
        return self.connection.execute("SELECT salt, content FROM contents WHERE position = ?", (position,)).fetchone()

    def data_version(self):
        return self.connection.execute("PRAGMA data_version").fetchone()[0]
