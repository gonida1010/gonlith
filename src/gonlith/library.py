# 다른 파이썬 프로그램이 검색만 가져다 쓰는 공개 함수: 넣기, 찾기, 지우기 (docs/design.md §9.1)
import sqlite3

from gonlith.chunking import chunk_markdown, chunker_name
from gonlith.config import default_settings
from gonlith.index import SCHEMA_VERSION, SearchIndex

APPLICATION_ID = int.from_bytes(b"GNLI")
ERASING_SQLITE = (3, 42, 0)
SPACE = "library"


class TextIndex:
    """A searchable set of texts in one file, separate from the user's memories."""

    def __init__(self, path):
        if sqlite3.sqlite_version_info < ERASING_SQLITE:
            raise RuntimeError(f"TextIndex needs SQLite 3.42 or newer to erase deleted text; this Python has {sqlite3.sqlite_version}")
        self._settings = default_settings()
        self._connection = sqlite3.connect(
            path, timeout=self._settings["storage"]["busy_timeout_seconds"], isolation_level=None
        )
        try:
            self._connection.execute("PRAGMA secure_delete = ON")
            if not self._is_claimed():
                self._transaction(self._claim_file)
            search = self._settings["search"]
            self._index = SearchIndex(
                self._connection, search["tokenizer"], search["bm25_weights"], chunker=chunker_name(self._settings)
            )
            self._rules = f"{SCHEMA_VERSION}:{search['tokenizer']}:{chunker_name(self._settings)}"
            if not self._is_current():
                self._transaction(self._rebuild)
        except BaseException:
            self._connection.close()
            raise

    def __enter__(self):
        return self

    def __exit__(self, *_error):
        self.close()

    def close(self):
        self._connection.close()

    def put(self, key, text, *, title=None):
        """Add a text under a key, or replace the text that has this key."""
        title = key if title is None else title
        if not all(isinstance(value, str) and value.strip() for value in (key, text, title)):
            raise ValueError("key, text and title must be non-empty strings")
        chunks = self._chunks(title, text)

        def work(cursor):
            cursor.execute(
                "INSERT INTO texts(key, title, text) VALUES (?, ?, ?) "
                "ON CONFLICT(key) DO UPDATE SET title = excluded.title, text = excluded.text",
                (key, title, text),
            )
            (number,) = cursor.execute("SELECT id FROM texts WHERE key = ?", (key,)).fetchone()
            self._index.delete_chunks(cursor, number)
            self._index.insert_chunks(cursor, number, SPACE, chunks)

        self._transaction(work)

    def search(self, query, *, limit=None):
        """Return the best matching passages, best first. One text can appear more than once."""
        search = self._settings["search"]
        limit = search["default_limit"] if limit is None else limit
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= search["max_limit"]:
            raise ValueError(f"limit must be an integer between 1 and {search['max_limit']}")

        def work(cursor):
            results = []
            for hit in self._index.chunk_candidates(query, [SPACE], limit):
                key, title = cursor.execute("SELECT key, title FROM texts WHERE id = ?", (hit["doc_position"],)).fetchone()
                passage = hit["text"].removeprefix(f"[{hit['heading_path']}]\n")
                results.append({"key": key, "title": title, "heading": hit["heading_path"], "text": passage, "score": hit["score"]})
            return results

        return self._transaction(work, "BEGIN")

    def delete(self, key):
        """Erase a text and its search entries from the file. Returns False if the key is not there."""

        def work(cursor):
            row = cursor.execute("SELECT id FROM texts WHERE key = ?", (key,)).fetchone()
            if row is None:
                return False
            self._index.delete_chunks(cursor, row[0])
            cursor.execute("DELETE FROM texts WHERE id = ?", row)
            return True

        return self._transaction(work)

    def _chunks(self, title, text):
        ingest = self._settings["ingest"]
        return chunk_markdown(title, text, max_chars=ingest["chunk_max_chars"], contextual_headers=ingest["contextual_headers"])

    def _transaction(self, work, begin="BEGIN IMMEDIATE"):
        cursor = self._connection.cursor()
        cursor.execute(begin)
        try:
            result = work(cursor)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
        return result

    def _is_claimed(self):
        return self._connection.execute("PRAGMA application_id").fetchone()[0] == APPLICATION_ID

    def _claim_file(self, cursor):
        if self._is_claimed():
            return
        if cursor.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone():
            raise ValueError("this file is already used by another program; choose a new file for TextIndex")
        cursor.execute(f"PRAGMA application_id = {APPLICATION_ID}")
        cursor.execute("CREATE TABLE texts (id INTEGER PRIMARY KEY, key TEXT NOT NULL UNIQUE, title TEXT NOT NULL, text TEXT NOT NULL)")

    def _is_current(self):
        return self._connection.execute("SELECT value FROM index_meta WHERE key = 'rules'").fetchone() == (self._rules,)

    def _rebuild(self, cursor):
        if self._is_current():
            return
        cursor.execute("INSERT INTO chunk_fts(chunk_fts, rank) VALUES ('secure-delete', 1)")
        cursor.execute("DELETE FROM chunk_fts")
        cursor.execute("DELETE FROM doc_chunks")
        for number, title, text in cursor.execute("SELECT id, title, text FROM texts").fetchall():
            self._index.insert_chunks(cursor, number, SPACE, self._chunks(title, text))
        cursor.execute("INSERT OR REPLACE INTO index_meta(key, value) VALUES ('rules', ?)", (self._rules,))
