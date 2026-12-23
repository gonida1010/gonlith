# 검증된 상태에서 만드는 파생 검색 색인(SQLite FTS5, BM25)과 완전 중복 확인용 정규화 해시 표 (docs/design.md §7.3, §9)
import hashlib
import json
import re

from gonlith.tokens import normalize, tokenizer

SCHEMA_VERSION = "3"
BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dedup (space TEXT NOT NULL, norm_hash TEXT NOT NULL, position INTEGER PRIMARY KEY);
CREATE INDEX IF NOT EXISTS dedup_lookup ON dedup (space, norm_hash);
CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS doc_chunks (
    chunk_id INTEGER PRIMARY KEY AUTOINCREMENT,
    doc_position INTEGER NOT NULL,
    chunk_index INTEGER NOT NULL,
    space TEXT NOT NULL,
    heading_path TEXT NOT NULL,
    text TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS doc_chunks_pos ON doc_chunks (doc_position);
"""
SEARCH_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    content_tokens,
    tags_tokens,
    category_tokens,
    space UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
)
"""
CHUNK_FTS_DDL = """
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
    content_tokens,
    heading_tokens,
    tags_tokens,
    space UNINDEXED,
    doc_position UNINDEXED,
    chunk_index UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
)
"""
WHITESPACE = re.compile(r"\s+")


def dedup_hash(content):
    return hashlib.sha256(WHITESPACE.sub(" ", normalize(content)).strip().encode("utf-8")).hexdigest()


def _match_expression(tokens):
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in dict.fromkeys(tokens))


class SearchIndex:
    def __init__(self, connection, tokenizer_name, bm25_weights=(1.0, 1.5, 0.5), chunker=""):
        self.connection = connection
        self.chunker = chunker
        self.tokenizer_name = tokenizer_name
        self.bm25_weights = tuple(float(weight) for weight in bm25_weights)
        if len(self.bm25_weights) != 3:
            raise ValueError("bm25_weights must have 3 weights for content, tags, and category")
        self.tokenize = tokenizer(tokenizer_name)
        self.connection.executescript(BASE_SCHEMA)
        self._ensure_fts_schema()

    def _ensure_fts_schema(self):
        existing = self.connection.execute(
            "SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'search_fts'"
        ).fetchone()
        if existing is not None and "content_tokens" not in (existing[0] or ""):
            cursor = self.connection.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                cursor.execute("DROP TABLE IF EXISTS search_fts")
                cursor.execute("DROP TABLE IF EXISTS chunk_fts")
                cursor.execute("DELETE FROM index_meta WHERE key IN ('root', 'log_size', 'schema_version')")
                cursor.execute(SEARCH_FTS_DDL)
                cursor.execute(CHUNK_FTS_DDL)
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
        else:
            self.connection.execute(SEARCH_FTS_DDL)
            self.connection.execute(CHUNK_FTS_DDL)

    def _meta(self, key):
        row = self.connection.execute("SELECT value FROM index_meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set_meta(self, cursor, key, value):
        cursor.execute(
            "INSERT INTO index_meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def _update_root_monotonic(self, cursor, root_hex, log_size):
        row = cursor.execute("SELECT value FROM index_meta WHERE key = 'log_size'").fetchone()
        current_size = int(row[0]) if row and row[0].isdigit() else -1
        if log_size >= current_size:
            self._set_meta(cursor, "log_size", str(log_size))
            self._set_meta(cursor, "root", root_hex)

    def is_current(self, root_hex):
        return (
            self._meta("tokenizer") == self.tokenizer_name
            and self._meta("schema_version") == SCHEMA_VERSION
            and self._meta("root") == root_hex
        )

    def chunks_current(self):
        return self._meta("chunker") == self.chunker

    def rebuild(self, memories, read_content, root_hex, log_size=0):
        rows = [(position, read_content(position)) for position in sorted(memories)]
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM search_fts")
            cursor.execute("DELETE FROM dedup")
            for position, content in rows:
                if content is not None:
                    memory = memories[position]
                    self._insert(
                        cursor,
                        position,
                        memory["space"],
                        content,
                        tags=[*memory.get("tags", ()), *memory.get("search_words", ())],
                        category=memory.get("category", ""),
                    )
            self._set_meta(cursor, "tokenizer", self.tokenizer_name)
            self._set_meta(cursor, "schema_version", SCHEMA_VERSION)
            self._set_meta(cursor, "log_size", str(log_size))
            self._set_meta(cursor, "root", root_hex)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def add(self, position, space, content, root_hex, *, tags=(), category="", log_size=0):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM search_fts WHERE rowid = ?", (position,))
            cursor.execute("DELETE FROM dedup WHERE position = ?", (position,))
            self._insert(cursor, position, space, content, tags=tags, category=category)
            self._update_root_monotonic(cursor, root_hex, log_size)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def _insert(self, cursor, position, space, content, *, tags=(), category=""):
        content_tokens = " ".join(self.tokenize(content))
        tags_tokens = " ".join(self.tokenize(" ".join(tags))) if tags else ""
        category_tokens = " ".join(self.tokenize(category)) if category else ""
        cursor.execute(
            "INSERT INTO search_fts(rowid, content_tokens, tags_tokens, category_tokens, space) VALUES (?, ?, ?, ?, ?)",
            (position, content_tokens, tags_tokens, category_tokens, space),
        )
        cursor.execute(
            "INSERT OR REPLACE INTO dedup(space, norm_hash, position) VALUES (?, ?, ?)",
            (space, dedup_hash(content), position),
        )

    def remove(self, position, root_hex, *, log_size=0):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM search_fts WHERE rowid = ?", (position,))
            cursor.execute("DELETE FROM dedup WHERE position = ?", (position,))
            self._update_root_monotonic(cursor, root_hex, log_size)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def duplicates(self, space, content):
        rows = self.connection.execute(
            "SELECT position FROM dedup WHERE space = ? AND norm_hash = ? ORDER BY position",
            (space, dedup_hash(content)),
        )
        return [row[0] for row in rows]

    def candidates(self, query, spaces, limit, positions=()):
        tokens = self.tokenize(query)
        if not tokens or not (spaces or positions) or limit <= 0:
            return []
        marks = ", ".join("?" for _ in spaces)
        rows = self.connection.execute(
            f"SELECT rowid, bm25(search_fts, ?, ?, ?, 0.0) FROM search_fts WHERE search_fts MATCH ? "
            f"AND (space IN ({marks}) OR rowid IN (SELECT value FROM json_each(?))) "
            "ORDER BY bm25(search_fts, ?, ?, ?, 0.0) LIMIT ?",
            (*self.bm25_weights, _match_expression(tokens), *spaces, json.dumps(sorted(positions)), *self.bm25_weights, limit),
        )
        return [(position, -score) for position, score in rows]

    def indexed_positions(self):
        return {row[0] for row in self.connection.execute("SELECT rowid FROM search_fts")}

    def indexed_document_positions(self):
        return {row[0] for row in self.connection.execute("SELECT DISTINCT doc_position FROM doc_chunks")}

    def set_document_chunks(self, doc_position, space, chunks, tags, root_hex, *, log_size=0):
        tags_tokens = " ".join(self.tokenize(" ".join(tags))) if tags else ""
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            old_ids = [r[0] for r in cursor.execute("SELECT chunk_id FROM doc_chunks WHERE doc_position = ?", (doc_position,)).fetchall()]
            for cid in old_ids:
                cursor.execute("DELETE FROM chunk_fts WHERE rowid = ?", (cid,))
            cursor.execute("DELETE FROM doc_chunks WHERE doc_position = ?", (doc_position,))
            for chunk in chunks:
                cursor.execute(
                    "INSERT INTO doc_chunks(doc_position, chunk_index, space, heading_path, text) VALUES (?, ?, ?, ?, ?)",
                    (doc_position, chunk["chunk_index"], space, chunk["heading_path"], chunk["text"]),
                )
                cid = cursor.lastrowid
                cursor.execute(
                    "INSERT INTO chunk_fts(rowid, content_tokens, heading_tokens, tags_tokens, space, doc_position, chunk_index) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        cid,
                        " ".join(self.tokenize(chunk["text"])),
                        " ".join(self.tokenize(chunk["heading_path"])),
                        tags_tokens,
                        space,
                        doc_position,
                        chunk["chunk_index"],
                    ),
                )
            self._update_root_monotonic(cursor, root_hex, log_size)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def remove_document(self, doc_position, root_hex, *, log_size=0):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            old_ids = [r[0] for r in cursor.execute("SELECT chunk_id FROM doc_chunks WHERE doc_position = ?", (doc_position,)).fetchall()]
            for cid in old_ids:
                cursor.execute("DELETE FROM chunk_fts WHERE rowid = ?", (cid,))
            cursor.execute("DELETE FROM doc_chunks WHERE doc_position = ?", (doc_position,))
            self._update_root_monotonic(cursor, root_hex, log_size)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def rebuild_documents(self, documents, chunk_provider, root_hex, *, log_size=0):
        prepared = [(pos, documents[pos], chunk_provider(pos)) for pos in sorted(documents)]
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM chunk_fts")
            cursor.execute("DELETE FROM doc_chunks")
            for pos, doc, chunks in prepared:
                if not chunks:
                    continue
                tags_tokens = " ".join(self.tokenize(" ".join(doc.get("tags", ())))) if doc.get("tags") else ""
                for chunk in chunks:
                    cursor.execute(
                        "INSERT INTO doc_chunks(doc_position, chunk_index, space, heading_path, text) VALUES (?, ?, ?, ?, ?)",
                        (pos, chunk["chunk_index"], doc["space"], chunk["heading_path"], chunk["text"]),
                    )
                    cid = cursor.lastrowid
                    cursor.execute(
                        "INSERT INTO chunk_fts(rowid, content_tokens, heading_tokens, tags_tokens, space, doc_position, chunk_index) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            cid,
                            " ".join(self.tokenize(chunk["text"])),
                            " ".join(self.tokenize(chunk["heading_path"])),
                            tags_tokens,
                            doc["space"],
                            pos,
                            chunk["chunk_index"],
                        ),
                    )
            self._set_meta(cursor, "chunker", self.chunker)
            self._update_root_monotonic(cursor, root_hex, log_size)
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def chunk_candidates(self, query, spaces, limit):
        tokens = self.tokenize(query)
        if not tokens or not spaces or limit <= 0:
            return []
        marks = ", ".join("?" for _ in spaces)
        rows = self.connection.execute(
            f"SELECT c.chunk_id, c.doc_position, c.chunk_index, c.heading_path, c.text, "
            f"bm25(chunk_fts, ?, ?, ?, 0.0, 0.0, 0.0) AS score "
            f"FROM chunk_fts JOIN doc_chunks c ON c.chunk_id = chunk_fts.rowid "
            f"WHERE chunk_fts MATCH ? AND chunk_fts.space IN ({marks}) "
            f"ORDER BY score LIMIT ?",
            (*self.bm25_weights, _match_expression(tokens), *spaces, limit),
        )
        return [
            {
                "chunk_id": row[0],
                "doc_position": row[1],
                "chunk_index": row[2],
                "heading_path": row[3],
                "text": row[4],
                "score": -row[5],
            }
            for row in rows
        ]

    def chunk_stamp(self):
        return tuple(self.connection.execute("SELECT COUNT(*), MAX(chunk_id) FROM doc_chunks").fetchone())

    def all_chunks(self):
        rows = self.connection.execute(
            "SELECT chunk_id, doc_position, chunk_index, space, heading_path, text FROM doc_chunks ORDER BY chunk_id"
        )
        names = ("chunk_id", "doc_position", "chunk_index", "space", "heading_path", "text")
        return [dict(zip(names, row)) for row in rows]

    def document_chunk_count(self, doc_position):
        row = self.connection.execute("SELECT COUNT(*) FROM doc_chunks WHERE doc_position = ?", (doc_position,)).fetchone()
        return int(row[0]) if row else 0
