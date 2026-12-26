# 저장소(SQLite)의 활성 기억을 단방향 Markdown 거울 폴더로 자동 생성·동기화하고 수동 수정본을 수집함에 보관한다 (docs/design.md §7.4)
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import tempfile

from gonlith.config import FILE_BUSY_ERRORS

SCHEMA = """
CREATE TABLE IF NOT EXISTS mirror_manifest (
    rel_path TEXT PRIMARY KEY,
    sha256 TEXT NOT NULL
);
"""
UNSAFE_SEGMENT = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _sha256_bytes(data):
    return hashlib.sha256(data).hexdigest()


def _safe_segment(name):
    cleaned = UNSAFE_SEGMENT.sub("_", str(name).strip()).strip(".")
    return cleaned or "unnamed"


def resolve_path(home, configured):
    path = Path(configured).expanduser()
    return path if path.is_absolute() else Path(home) / path


def is_inside_mirror(candidate, mirror_dir):
    try:
        resolved_candidate = Path(candidate).expanduser().resolve()
        resolved_mirror = Path(mirror_dir).expanduser().resolve()
    except OSError:
        return False
    return resolved_candidate.is_relative_to(resolved_mirror) or resolved_mirror.is_relative_to(resolved_candidate)


def _yaml_scalar(value):
    return json.dumps(value, ensure_ascii=False)


def _render_category_markdown(space, category, items, header_notice):
    ordered = sorted(items, key=lambda item: (item["pinned"], item["updated_at"], item["position"]), reverse=True)
    ids = [item["position"] for item in ordered]
    sources = sorted({item["source"] for item in ordered})
    origins = sorted({item["origin"] for item in ordered})
    clients = sorted({item["client"] for item in ordered if item["client"]})
    latest_update = max(item["updated_at"] for item in ordered)
    lines = [
        "---",
        'generated_by: "gonlith"',
        f"space: {_yaml_scalar(space)}",
        f"category: {_yaml_scalar(category)}",
        f"ids: {json.dumps(ids)}",
        f"sources: {json.dumps(sources, ensure_ascii=False)}",
        f"clients: {json.dumps(clients, ensure_ascii=False)}",
        f"origins: {json.dumps(origins, ensure_ascii=False)}",
        f"updated_at: {_yaml_scalar(latest_update)}",
        "---",
        "",
        header_notice,
        "",
    ]
    for item in ordered:
        meta_parts = [
            f"#{item['position']}",
            item["updated_at"][:10],
            item["origin"],
            item["source"],
        ]
        if item["client"]:
            meta_parts.append(item["client"])
        if item["pinned"]:
            meta_parts.append("pinned")
        if item["tags"]:
            meta_parts.append("tags: " + ", ".join(item["tags"]))
        if item["valid_from"] or item["valid_to"]:
            meta_parts.append(f"valid: {item['valid_from'] or ''}..{item['valid_to'] or ''}")
        lines.append(f"## {' · '.join(meta_parts)}")
        lines.append("")
        lines.append(item["content"])
        lines.append("")
    return "\n".join(lines).encode("utf-8")


def _render_document_markdown(doc, content, header_notice):
    lines = [
        "---",
        'generated_by: "gonlith"',
        'kind: "document"',
        f"id: {doc['position']}",
        f"space: {_yaml_scalar(doc['space'])}",
        f"title: {_yaml_scalar(doc['title'])}",
        f"source_kind: {_yaml_scalar(doc['source_kind'])}",
        f"source_uri: {_yaml_scalar(doc['source_uri'])}",
        f"converter: {_yaml_scalar(doc['converter'])}",
        f"raw_hash: {_yaml_scalar(doc['raw_hash'])}",
        'origin: "external"',
        f"tags: {json.dumps(doc.get('tags', []), ensure_ascii=False)}",
        f"updated_at: {_yaml_scalar(doc['updated_at'])}",
        "---",
        "",
        header_notice,
        "",
        content,
        "",
    ]
    return "\n".join(lines).encode("utf-8")


def _atomic_write(target, payload):
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".mirror-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
        os.replace(tmp_name, target)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


class MarkdownMirror:
    def __init__(self, home, connection, settings):
        mirror_cfg = settings["mirror"]
        self.enabled = bool(mirror_cfg["enabled"])
        self.mirror_dir = resolve_path(home, mirror_cfg["dir"])
        self.inbox_dir = resolve_path(home, mirror_cfg["inbox_dir"])
        self.header_notice = mirror_cfg["header_notice"]
        self.visibility = dict(settings["spaces"].get("visibility", {}))
        self.connection = connection
        self.connection.executescript(SCHEMA)

    def is_hidden(self, space):
        return self.visibility.get(space, "all") == "hidden"

    def _rel_path(self, space, category):
        return f"{_safe_segment(space)}/{_safe_segment(category)}.md"

    def _doc_rel_path(self, doc):
        return f"{_safe_segment(doc['space'])}/documents/{doc['position']}-{_safe_segment(doc['title'])}.md"

    def _target_path(self, rel_path):
        root = self.mirror_dir.resolve()
        candidate = (root / rel_path).resolve()
        if not candidate.is_relative_to(root):
            raise ValueError(f"mirror path escapes root: {rel_path!r}")
        return candidate

    def _manifest(self):
        rows = self.connection.execute("SELECT rel_path, sha256 FROM mirror_manifest").fetchall()
        return {rel_path: sha256 for rel_path, sha256 in rows}

    def _preserve_if_edited(self, rel_path, target, expected_hash, preserved):
        if not target.is_file():
            return
        actual_hash = _sha256_bytes(target.read_bytes())
        if expected_hash is None or actual_hash != expected_hash:
            stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            dest = self.inbox_dir / stamp / rel_path
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, dest)
            preserved.append(str(dest))

    def _prune_empty_dirs(self):
        if not self.mirror_dir.is_dir():
            return
        for directory in sorted(self.mirror_dir.rglob("*"), reverse=True):
            if directory.is_dir():
                try:
                    directory.rmdir()
                except OSError:
                    pass

    def sync(self, memories, read_content, *, only_keys=None, documents=None, only_doc_ids=None):
        if not self.enabled:
            return {"written": 0, "removed": 0, "preserved": []}
        grouped = {}
        for position, memory in memories.items():
            if memory["status"] != "active" or memory["integrity"] != "ok":
                continue
            if self.is_hidden(memory["space"]):
                continue
            key = (memory["space"], memory["category"])
            if only_keys is not None and key not in only_keys:
                continue
            content = read_content(position)
            if content is None:
                continue
            grouped.setdefault(key, []).append(dict(memory, content=content))

        manifest = self._manifest()
        desired = {}
        for (space, category), items in grouped.items():
            rel_path = self._rel_path(space, category)
            desired[rel_path] = _render_category_markdown(space, category, items, self.header_notice)

        docs_map = documents or {}
        for position, doc in docs_map.items():
            if only_doc_ids is not None and position not in only_doc_ids:
                continue
            if doc["status"] != "active" or doc["integrity"] != "ok":
                continue
            if self.is_hidden(doc["space"]):
                continue
            content = read_content(position)
            if content is None:
                continue
            desired[self._doc_rel_path(doc)] = _render_document_markdown(doc, content, self.header_notice)

        if only_keys is None and only_doc_ids is None:
            candidate_removals = set(manifest) - set(desired)
        else:
            scoped_rel_paths = set()
            if only_keys is not None:
                scoped_rel_paths.update(self._rel_path(space, category) for space, category in only_keys)
            if only_doc_ids is not None:
                for doc_id in only_doc_ids:
                    if doc_id in docs_map:
                        scoped_rel_paths.add(self._doc_rel_path(docs_map[doc_id]))
            candidate_removals = (scoped_rel_paths & set(manifest)) - set(desired)

        written, removed, preserved = 0, 0, []
        manifest_updates = {}
        manifest_deletes = []

        for rel_path, payload in desired.items():
            target = self._target_path(rel_path)
            new_hash = _sha256_bytes(payload)
            expected_hash = manifest.get(rel_path)
            try:
                if target.is_file() and _sha256_bytes(target.read_bytes()) == new_hash:
                    if expected_hash != new_hash:
                        manifest_updates[rel_path] = new_hash
                    continue
                self._preserve_if_edited(rel_path, target, expected_hash, preserved)
                _atomic_write(target, payload)
            except FILE_BUSY_ERRORS:
                continue
            manifest_updates[rel_path] = new_hash
            written += 1

        for rel_path in sorted(candidate_removals):
            target = self._target_path(rel_path)
            try:
                self._preserve_if_edited(rel_path, target, manifest.get(rel_path), preserved)
                if target.is_file():
                    target.unlink()
                    removed += 1
            except FILE_BUSY_ERRORS:
                continue
            manifest_deletes.append(rel_path)

        if manifest_updates or manifest_deletes:
            cursor = self.connection.cursor()
            cursor.execute("BEGIN IMMEDIATE")
            try:
                for rel_path, digest in manifest_updates.items():
                    cursor.execute(
                        "INSERT INTO mirror_manifest(rel_path, sha256) VALUES (?, ?) "
                        "ON CONFLICT(rel_path) DO UPDATE SET sha256 = excluded.sha256",
                        (rel_path, digest),
                    )
                for rel_path in manifest_deletes:
                    cursor.execute("DELETE FROM mirror_manifest WHERE rel_path = ?", (rel_path,))
                cursor.execute("COMMIT")
            except BaseException:
                cursor.execute("ROLLBACK")
                raise

        if removed:
            self._prune_empty_dirs()

        return {"written": written, "removed": removed, "preserved": preserved}
