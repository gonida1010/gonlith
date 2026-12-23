# 정리함에 보일 제안의 식별 키와 "그대로 두기" 선택을 보관하는 파생 표 (docs/design.md §10.1)
import hashlib

from gonlith import entries

SCHEMA = "CREATE TABLE IF NOT EXISTS tidy_kept (key TEXT PRIMARY KEY, kept_at TEXT NOT NULL);"


def suggestion_key(kind, *parts):
    digests = sorted(hashlib.sha256(part.encode("utf-8")).hexdigest() for part in parts)
    return hashlib.sha256(":".join([kind, *digests]).encode("ascii")).hexdigest()


def exact_duplicate_groups(connection):
    rows = connection.execute(
        "SELECT group_concat(position) FROM dedup GROUP BY space, norm_hash HAVING COUNT(*) > 1 ORDER BY MIN(position)"
    )
    return [sorted(int(position) for position in row[0].split(",")) for row in rows]


class KeptSuggestions:
    def __init__(self, connection):
        self.connection = connection
        self.connection.executescript(SCHEMA)

    def keys(self):
        return {row[0] for row in self.connection.execute("SELECT key FROM tidy_kept")}

    def keep(self, key):
        self.connection.execute("INSERT OR IGNORE INTO tidy_kept(key, kept_at) VALUES (?, ?)", (key, entries.now_timestamp()))
