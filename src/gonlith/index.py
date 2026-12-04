# 검증된 상태에서 만드는 파생 검색 색인(SQLite FTS5, BM25)과 완전 중복 확인용 정규화 해시 표 (docs/design.md §7.3, §9)
import hashlib
import re

from gonlith.tokens import normalize, tokenizer

SCHEMA_VERSION = "2"
BASE_SCHEMA = """
CREATE TABLE IF NOT EXISTS dedup (space TEXT NOT NULL, norm_hash TEXT NOT NULL, position INTEGER PRIMARY KEY);
CREATE INDEX IF NOT EXISTS dedup_lookup ON dedup (space, norm_hash);
CREATE TABLE IF NOT EXISTS index_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""
FTS_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS search_fts USING fts5(
    content_tokens,
    tags_tokens,
    category_tokens,
    space UNINDEXED,
    tokenize = 'unicode61 remove_diacritics 0'
);
"""
WHITESPACE = re.compile(r"\s+")


def dedup_hash(content):
    return hashlib.sha256(WHITESPACE.sub(" ", normalize(content)).strip().encode("utf-8")).hexdigest()


def _match_expression(tokens):
    return " OR ".join('"' + token.replace('"', '""') + '"' for token in dict.fromkeys(tokens))


class SearchIndex:
    def __init__(self, connection, tokenizer_name, bm25_weights=(1.0, 1.5, 0.5)):
        self.connection = connection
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
                cursor.execute("DELETE FROM index_meta WHERE key IN ('root', 'log_size', 'schema_version')")
                cursor.execute(FTS_SCHEMA)
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise
        else:
            self.connection.executescript(FTS_SCHEMA)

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
                        tags=memory.get("tags", ()),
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

    def candidates(self, query, spaces, limit):
        tokens = self.tokenize(query)
        if not tokens or not spaces or limit <= 0:
            return []
        marks = ", ".join("?" for _ in spaces)
        rows = self.connection.execute(
            f"SELECT rowid, bm25(search_fts, ?, ?, ?, 0.0) FROM search_fts WHERE search_fts MATCH ? AND space IN ({marks}) "
            "ORDER BY bm25(search_fts, ?, ?, ?, 0.0) LIMIT ?",
            (*self.bm25_weights, _match_expression(tokens), *spaces, *self.bm25_weights, limit),
        )
        return [(position, -score) for position, score in rows]

    def indexed_positions(self):
        return {row[0] for row in self.connection.execute("SELECT rowid FROM search_fts")}
