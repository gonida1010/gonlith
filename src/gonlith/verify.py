# 로그를 처음부터 재생해 엄격 판독·연속 위치·Merkle 루트·내용 해시를 검증하고 기억별 검증 상태를 만드는 재생기 (docs/design.md §7.2)
import base64
import binascii
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from gonlith import entries
from gonlith.config import FILE_BUSY_ERRORS
from gonlith.merkle import Frontier, leaf_hash


@dataclass
class Problem:
    position: int
    reason: str


@dataclass
class VerifiedLog:
    origin: str | None = None
    leaf_hashes: list = field(default_factory=list)
    frontier: Frontier = field(default_factory=Frontier)
    memories: dict = field(default_factory=dict)
    documents: dict = field(default_factory=dict)
    archives: dict = field(default_factory=dict)
    revisions: dict = field(default_factory=dict)
    restores: dict = field(default_factory=dict)
    events: list = field(default_factory=list)
    problems: list = field(default_factory=list)
    first_bad_position: int | None = None
    _roots_cache: dict = field(default_factory=dict)

    @property
    def size(self):
        return self.frontier.size

    @property
    def ok(self):
        return not self.problems

    def root(self):
        cached = self._roots_cache.get(self.size)
        if cached is None:
            cached = self.frontier.root()
            self._roots_cache[self.size] = cached
        return cached

    def root_at(self, size):
        if not 0 <= size <= self.size:
            raise ValueError(f"size {size} outside 0..{self.size}")
        if size == self.size:
            return self.root()
        cached = self._roots_cache.get(size)
        if cached is not None:
            return cached
        prefix = Frontier()
        for digest in self.leaf_hashes[:size]:
            prefix.append(digest)
        digest = prefix.root()
        self._roots_cache[size] = digest
        return digest

    def checkpoint(self):
        return checkpoint_text(self.origin, self.size, self.root())


def checkpoint_text(origin, size, root):
    return f"{origin}\n{size}\n{base64.b64encode(root).decode('ascii')}\n"


def parse_checkpoint(text):
    if not isinstance(text, str) or not text.endswith("\n"):
        raise ValueError("checkpoint must end with newline")
    lines = text.splitlines()
    if len(lines) != 3:
        raise ValueError("checkpoint must have exactly 3 lines")
    origin, size_text, root_b64 = lines
    if not origin or not size_text.isdigit() or (len(size_text) > 1 and size_text.startswith("0")):
        raise ValueError("invalid checkpoint origin or size")
    try:
        root = base64.b64decode(root_b64.encode("ascii"), validate=True)
    except (UnicodeEncodeError, binascii.Error) as error:
        raise ValueError("invalid checkpoint root encoding") from error
    if len(root) != 32 or base64.b64encode(root).decode("ascii") != root_b64:
        raise ValueError("checkpoint root must be canonical 32-byte base64")
    return origin, int(size_text), root


def load_checkpoint(path):
    target = Path(path)
    if not target.is_file():
        return None
    return parse_checkpoint(target.read_text(encoding="utf-8"))


def save_checkpoint(path, state):
    if not state.origin:
        return
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = state.checkpoint().encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".checkpoint-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def check_checkpoint(state, path):
    try:
        saved = load_checkpoint(path)
    except FILE_BUSY_ERRORS:
        return []
    except (OSError, ValueError) as error:
        return [Problem(0, f"checkpoint file is invalid: {error}")]
    if saved is None:
        return []
    saved_origin, saved_size, saved_root = saved
    if state.origin != saved_origin:
        return [Problem(0, "checkpoint origin mismatch: store may have been replaced")]
    if state.size < saved_size:
        return [Problem(state.size, f"checkpoint rollback or truncation detected: size {state.size} < saved {saved_size}")]
    if state.root_at(saved_size) != saved_root:
        return [Problem(saved_size, f"checkpoint root mismatch at size {saved_size}: log was rewritten")]
    return []


def verify_with_checkpoint(state, path):
    existing = {(problem.position, problem.reason) for problem in state.problems}
    for problem in check_checkpoint(state, path):
        if (problem.position, problem.reason) not in existing:
            state.problems.append(problem)
    return state


def sync_checkpoint(path, state):
    if not state.ok or not state.origin:
        return
    try:
        saved = load_checkpoint(path)
    except (OSError, ValueError):
        return
    if saved is None or (saved[0] == state.origin and state.size > saved[1]):
        try:
            save_checkpoint(path, state)
        except FILE_BUSY_ERRORS:
            return


def _fail(state, position, reason):
    state.problems.append(Problem(position, reason))
    if state.first_bad_position is None:
        state.first_bad_position = position


def _content_ok(store, position, digest):
    row = store.content_at(position)
    return row is not None and entries.content_hash(row[0], row[1]) == digest


def _apply(state, store, position, entry):
    state.leaf_hashes.append(leaf_hash(entry))
    state.frontier.append(state.leaf_hashes[-1])
    if state.first_bad_position is not None:
        return
    try:
        body = entries.unwrap(entry)
        entries.validate(body, position)
    except entries.EntryError as error:
        _fail(state, position, f"invalid entry: {error}")
        return
    if body["kind"] == "genesis":
        state.origin = body["origin"]
        return
    if body["kind"] == "archive":
        target = state.memories.get(body["target"]) or state.documents.get(body["target"])
        if target is None or target["status"] != "active":
            _fail(state, position, f"archive target {body['target']} is not an active memory")
            return
        target["status"] = "archived"
        target["archived_at"] = position
        target["archive_reason"] = body["reason"]
        state.archives[position] = body["target"]
        state.events.append(
            {
                "position": position,
                "kind": "archive",
                "target": body["target"],
                "recorded_at": body["recorded_at"],
                "writer": body["writer"],
                "client": body["client"],
                "space": target["space"],
                "category": target.get("category", "document"),
                "reason": body["reason"],
            }
        )
        return
    if body["kind"] == "restore":
        target = state.memories.get(body["target"]) or state.documents.get(body["target"])
        if target is None or target["status"] != "archived":
            _fail(state, position, f"restore target {body['target']} is not an archived memory")
            return
        target["status"] = "active"
        target["archived_at"] = None
        target["archive_reason"] = None
        state.restores[position] = body["target"]
        state.events.append(
            {
                "position": position,
                "kind": "restore",
                "target": body["target"],
                "recorded_at": body["recorded_at"],
                "writer": body["writer"],
                "client": body["client"],
                "space": target["space"],
                "category": target.get("category", "document"),
                "reason": body["reason"],
            }
        )
        return
    if body["kind"] == "document":
        doc = dict(
            body,
            position=position,
            content_position=position,
            integrity="ok",
            status="active",
            origin="external",
            updated_at=body["recorded_at"],
        )
        if not _content_ok(store, position, body["content_hash"]):
            doc["integrity"] = "broken"
            state.problems.append(Problem(position, "content missing or hash mismatch"))
        state.documents[position] = doc
        state.events.append(
            {
                "position": position,
                "kind": "document",
                "target": position,
                "recorded_at": body["recorded_at"],
                "writer": body["writer"],
                "client": body["client"],
                "space": body["space"],
                "category": "document",
                "reason": body["converter"],
            }
        )
        return
    if body["kind"] == "revise":
        target = state.memories.get(body["target"])
        if target is None or target["status"] != "active":
            _fail(state, position, f"revise target {body['target']} is not an active memory")
            return
        version_integrity = "ok"
        if not _content_ok(store, position, body["content_hash"]):
            version_integrity = "broken"
            state.problems.append(Problem(position, "content missing or hash mismatch"))
        target["version"] += 1
        target["content_position"] = position
        target["content_hash"] = body["content_hash"]
        target["space"] = body["space"]
        target["category"] = body["category"]
        target["tags"] = list(body["tags"])
        target["search_words"] = list(body.get("search_words", ()))
        target["valid_from"] = body["valid_from"]
        target["valid_to"] = body["valid_to"]
        target["pinned"] = body["pinned"]
        target["updated_at"] = body["recorded_at"]
        target["integrity"] = version_integrity
        target["versions"].append(
            {
                "version": target["version"],
                "position": position,
                "content_hash": body["content_hash"],
                "space": body["space"],
                "category": body["category"],
                "tags": list(body["tags"]),
                "search_words": list(body.get("search_words", ())),
                "valid_from": body["valid_from"],
                "valid_to": body["valid_to"],
                "pinned": body["pinned"],
                "recorded_at": body["recorded_at"],
                "writer": body["writer"],
                "client": body["client"],
                "reason": body["reason"],
                "integrity": version_integrity,
            }
        )
        state.revisions[position] = body["target"]
        state.events.append(
            {
                "position": position,
                "kind": "revise",
                "target": body["target"],
                "recorded_at": body["recorded_at"],
                "writer": body["writer"],
                "client": body["client"],
                "space": body["space"],
                "category": body["category"],
                "reason": body["reason"],
                "version": target["version"],
            }
        )
        return
    for target in body["derived_from"]:
        if target not in state.memories and target not in state.documents:
            _fail(state, position, f"derived_from {target} is not a memory or document")
            return
    memory = dict(
        body,
        search_words=list(body.get("search_words", ())),
        position=position,
        content_position=position,
        integrity="ok",
        status="active",
        origin=entries.origin_of(body["source"]),
        pinned=False,
        version=1,
        updated_at=body["recorded_at"],
    )
    if not _content_ok(store, position, body["content_hash"]):
        memory["integrity"] = "broken"
        state.problems.append(Problem(position, "content missing or hash mismatch"))
    memory["versions"] = [
        {
            "version": 1,
            "position": position,
            "content_hash": body["content_hash"],
            "space": body["space"],
            "category": body["category"],
            "tags": list(body["tags"]),
            "search_words": list(body.get("search_words", ())),
            "valid_from": body["valid_from"],
            "valid_to": body["valid_to"],
            "pinned": False,
            "recorded_at": body["recorded_at"],
            "writer": body["writer"],
            "client": body["client"],
            "reason": None,
            "integrity": memory["integrity"],
        }
    ]
    state.memories[position] = memory
    state.events.append(
        {
            "position": position,
            "kind": "memory",
            "target": position,
            "recorded_at": body["recorded_at"],
            "writer": body["writer"],
            "client": body["client"],
            "space": body["space"],
            "category": body["category"],
            "reason": None,
            "version": 1,
        }
    )


def _replay_rows(state, store, start):
    expected = start
    for position, entry in store.entries_from(start):
        if position != expected:
            _fail(state, expected, f"position gap: found {position}")
            expected = position
        _apply(state, store, position, entry)
        expected += 1


def replay(store):
    state = VerifiedLog()
    _replay_rows(state, store, 0)
    if state.size == 0:
        _fail(state, 0, "log is empty")
    return state


def extend(state, store):
    if state.size:
        current = store.entry_at(state.size - 1)
        if current is None or leaf_hash(current) != state.leaf_hashes[-1]:
            return replay(store)
    _replay_rows(state, store, state.size)
    return state


def read_content(state, store, position, *, version_position=None):
    item = state.memories.get(position) or state.documents.get(position)
    if item is None:
        return None
    if version_position is None:
        if item["integrity"] != "ok":
            return None
        content_pos = item["content_position"]
        expected_hash = item["content_hash"]
        row = store.content_at(content_pos)
        if row is None or entries.content_hash(row[0], row[1]) != expected_hash:
            item["integrity"] = "broken"
            state.problems.append(Problem(content_pos, "content missing or hash mismatch"))
            return None
        return row[1].decode("utf-8")
    snapshot = next((v for v in item.get("versions", []) if v["position"] == version_position), None)
    if snapshot is None or snapshot["integrity"] != "ok":
        return None
    row = store.content_at(version_position)
    if row is None or entries.content_hash(row[0], row[1]) != snapshot["content_hash"]:
        snapshot["integrity"] = "broken"
        state.problems.append(Problem(version_position, "content missing or hash mismatch"))
        return None
    return row[1].decode("utf-8")
