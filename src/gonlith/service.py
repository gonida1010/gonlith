# 저장소·재생 검증 상태·검색 색인을 묶어 기억 저장·검색·휴지통 이동을 제공하는 서비스 계층 (docs/design.md §7, §9, §11)
from collections import Counter
from datetime import datetime, timedelta, timezone
import difflib
from pathlib import Path

from gonlith import entries
from gonlith.index import SearchIndex, dedup_hash
from gonlith.mirror import MarkdownMirror
from gonlith.store import Store, StoreError, sync_folder_warning
from gonlith.verify import extend, read_content, replay, sync_checkpoint, verify_with_checkpoint

_UNSET = object()


class ServiceError(ValueError):
    pass


def _memory_summary(memory, content):
    return {
        "id": memory["position"],
        "content": content,
        "category": memory["category"],
        "space": memory["space"],
        "tags": list(memory["tags"]),
        "origin": memory["origin"],
        "source": memory["source"],
        "writer": memory["writer"],
        "client": memory["client"],
        "recorded_at": memory["recorded_at"],
        "updated_at": memory["updated_at"],
        "valid_from": memory["valid_from"],
        "valid_to": memory["valid_to"],
        "status": memory["status"],
        "pinned": memory["pinned"],
        "version": memory["version"],
        "derived_from": list(memory["derived_from"]),
        "integrity": memory["integrity"],
    }


class MemoryService:
    def __init__(self, home, settings, *, session, default_space=None):
        self.home = Path(home)
        self.settings = settings
        self.session = session
        self.personal_space = settings["spaces"]["personal"]
        self.default_space = default_space or self.personal_space
        self.checkpoint_path = self.home / settings["storage"]["checkpoint_file"]
        self._sync_warning = sync_folder_warning(self.home, settings["storage"]["sync_folder_markers"])
        self._session_writes = 0
        self._recent_external_ids = []
        self.store = Store.open(self.home, settings)
        if self.store.entry_at(0) is None:
            try:
                self.store.initialize()
            except StoreError:
                pass
        self.state = verify_with_checkpoint(replay(self.store), self.checkpoint_path)
        sync_checkpoint(self.checkpoint_path, self.state)
        self.index = SearchIndex(
            self.store.connection,
            settings["search"]["tokenizer"],
            settings["search"]["bm25_weights"],
        )
        self.mirror = MarkdownMirror(self.home, self.store.connection, settings)
        self._version = self.store.data_version()
        self._ensure_index()
        self._sync_mirror()

    def close(self):
        self.store.close()

    def _sync_mirror(self, only_keys=None):
        if self.mirror.enabled:
            self.mirror.sync(
                self.state.memories,
                lambda position: read_content(self.state, self.store, position),
                only_keys=only_keys,
            )

    def _root(self):
        return self.state.root().hex()

    def _is_active(self, position):
        memory = self.state.memories.get(position)
        return memory is not None and memory["status"] == "active" and memory["integrity"] == "ok"

    def _active(self):
        return {
            position: memory
            for position, memory in self.state.memories.items()
            if memory["status"] == "active" and memory["integrity"] == "ok"
        }

    def _ensure_index(self):
        active = self._active()
        if not self.index.is_current(self._root()) or self.index.indexed_positions() != set(active):
            self.index.rebuild(
                active,
                lambda position: read_content(self.state, self.store, position),
                self._root(),
                log_size=self.state.size,
            )

    def _advance(self):
        previous = self.state.size
        prior_keys = {pos: (mem["space"], mem["category"]) for pos, mem in self.state.memories.items()}
        self.state = verify_with_checkpoint(extend(self.state, self.store), self.checkpoint_path)
        sync_checkpoint(self.checkpoint_path, self.state)
        if self.state.size < previous or self.state.first_bad_position is not None:
            self._ensure_index()
            self._sync_mirror()
            return
        dirty_mirror = set()
        for position in range(previous, self.state.size):
            memory = self.state.memories.get(position)
            if memory is not None and memory["status"] == "active":
                content = read_content(self.state, self.store, position)
                if content is not None:
                    self.index.add(
                        position,
                        memory["space"],
                        content,
                        self._root(),
                        tags=memory["tags"],
                        category=memory["category"],
                        log_size=self.state.size,
                    )
                dirty_mirror.add((memory["space"], memory["category"]))
            if position in self.state.archives:
                target_id = self.state.archives[position]
                self.index.remove(target_id, self._root(), log_size=self.state.size)
                target = self.state.memories.get(target_id)
                if target is not None:
                    dirty_mirror.add((target["space"], target["category"]))
            if position in self.state.revisions:
                target_id = self.state.revisions[position]
                target = self.state.memories.get(target_id)
                if target_id in prior_keys:
                    dirty_mirror.add(prior_keys[target_id])
                if target is not None and target["status"] == "active":
                    content = read_content(self.state, self.store, target_id)
                    if content is not None:
                        self.index.add(
                            target_id,
                            target["space"],
                            content,
                            self._root(),
                            tags=target["tags"],
                            category=target["category"],
                            log_size=self.state.size,
                        )
                    dirty_mirror.add((target["space"], target["category"]))
            if position in self.state.restores:
                target_id = self.state.restores[position]
                target = self.state.memories.get(target_id)
                if target is not None and target["status"] == "active":
                    content = read_content(self.state, self.store, target_id)
                    if content is not None:
                        self.index.add(
                            target_id,
                            target["space"],
                            content,
                            self._root(),
                            tags=target["tags"],
                            category=target["category"],
                            log_size=self.state.size,
                        )
                    dirty_mirror.add((target["space"], target["category"]))
        if dirty_mirror:
            self._sync_mirror(only_keys=dirty_mirror)

    def refresh(self):
        version = self.store.data_version()
        if version != self._version:
            self._version = version
            self._advance()
        else:
            verify_with_checkpoint(self.state, self.checkpoint_path)

    def _hourly_agent_writes(self):
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=1)).strftime(entries.TIMESTAMP_FORMAT)
        count = 0
        for position in range(self.state.size - 1, 0, -1):
            memory = self.state.memories.get(position)
            if memory is None:
                continue
            if memory["recorded_at"] < cutoff:
                break
            if memory["writer"] == "agent":
                count += 1
        return count

    def remember(
        self,
        content,
        *,
        category,
        space=None,
        tags=(),
        valid_from=None,
        valid_to=None,
        source,
        client,
        writer="agent",
        derived_from=(),
    ):
        self.refresh()
        limits = self.settings["limits"]
        if not isinstance(content, str) or content == "":
            raise ServiceError("content must be a non-empty string")
        if len(content) > limits["max_content_chars"]:
            raise ServiceError(f"content exceeds max_content_chars ({limits['max_content_chars']})")
        space = space or self.default_space
        existing = [position for position in self.index.duplicates(space, content) if self._is_active(position)]
        if existing:
            return {"id": existing[0], "duplicate": True, "space": space}
        if writer == "agent":
            if self._session_writes >= limits["max_writes_per_session"]:
                raise ServiceError(f"session write limit reached ({limits['max_writes_per_session']})")
            if self._hourly_agent_writes() >= limits["max_writes_per_hour"]:
                raise ServiceError(f"hourly write limit reached ({limits['max_writes_per_hour']})")
        linked_derived = list(derived_from)
        laundering_suspected = False
        if writer == "agent" and entries.origin_of(source) == "own" and self._recent_external_ids:
            external_refs = [position for position in self._recent_external_ids if position in self.state.memories]
            if external_refs:
                linked_derived = sorted(set(linked_derived) | set(external_refs))
                laundering_suspected = True
        try:
            position, duplicate = self.store.append_memory(
                content,
                space=space,
                category=category,
                valid_from=valid_from,
                valid_to=valid_to,
                writer=writer,
                client=client,
                session=self.session,
                source=source,
                derived_from=linked_derived,
                tags=list(tags),
                check_dedup_hash=dedup_hash(content),
            )
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        if duplicate:
            return {"id": position, "duplicate": True, "space": space}
        if writer == "agent":
            self._session_writes += 1
        outcome = {
            "id": position,
            "duplicate": False,
            "space": space,
            "origin": entries.origin_of(source),
            "derived_from": linked_derived,
            "laundering_suspected": laundering_suspected,
        }
        return outcome

    def search(self, query, *, spaces=None, limit, as_of=None):
        self.refresh()
        max_limit = self.settings["search"]["max_limit"]
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= max_limit:
            raise ServiceError(f"limit must be an integer between 1 and {max_limit}")
        if as_of is not None and not entries.is_valid_instant(as_of):
            raise ServiceError(f"invalid as_of instant {as_of!r}")
        scope = list(dict.fromkeys(spaces or [self.default_space, self.personal_space]))
        pinned_boost = float(self.settings["search"]["pinned_boost"])
        fetch_limit = max(limit * 4, max_limit)
        results, warnings = [], []
        if self._sync_warning:
            warnings.append(self._sync_warning)
        for position, score in self.index.candidates(query, scope, fetch_limit):
            memory = self.state.memories.get(position)
            if memory is None or memory["status"] != "active":
                continue
            if as_of is not None and not entries.instant_matches_window(as_of, memory["valid_from"], memory["valid_to"]):
                continue
            content = read_content(self.state, self.store, position)
            if content is None:
                warnings.append(f"memory {position} failed its integrity check and was withheld")
                continue
            boosted = score * pinned_boost if memory["pinned"] else score
            results.append(dict(memory, id=position, content=content, score=boosted))
        results.sort(key=lambda item: item["score"], reverse=True)
        results = results[:limit]
        for memory in results:
            if memory["origin"] == "external" and memory["id"] not in self._recent_external_ids:
                self._recent_external_ids.append(memory["id"])
        if not self.state.ok:
            warnings.append(f"store integrity problems: {len(self.state.problems)} (run `gonlith verify`)")
        return {"results": results, "warnings": warnings, "spaces": scope}

    def forget(self, memory_id, *, client, reason=None, writer="agent"):
        self.refresh()
        memory = self.state.memories.get(memory_id)
        if memory is None or memory["status"] != "active":
            raise ServiceError(f"{memory_id} is not an active memory")
        try:
            position = self.store.append_archive(memory_id, writer=writer, client=client, session=self.session, reason=reason)
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        return {"id": memory_id, "status": "archived", "event_position": position}

    def restore(self, memory_id, *, client=None, writer="human", reason=None):
        self.refresh()
        memory = self.state.memories.get(memory_id)
        if memory is None or memory["status"] != "archived":
            raise ServiceError(f"{memory_id} is not in the trash")
        current_content = read_content(self.state, self.store, memory_id)
        norm_hash = dedup_hash(current_content) if current_content is not None else None
        try:
            position = self.store.append_restore(
                memory_id,
                writer=writer,
                client=client,
                session=self.session,
                reason=reason,
                dedup_space=memory["space"],
                dedup_norm_hash=norm_hash,
            )
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        return {"id": memory_id, "status": "active", "event_position": position}

    def revise(
        self,
        memory_id,
        *,
        content=_UNSET,
        category=_UNSET,
        space=_UNSET,
        tags=_UNSET,
        valid_from=_UNSET,
        valid_to=_UNSET,
        pinned=_UNSET,
        client=None,
        writer="human",
        reason=None,
    ):
        self.refresh()
        memory = self.state.memories.get(memory_id)
        if memory is None or memory["status"] != "active":
            raise ServiceError(f"{memory_id} is not an active memory")
        current_content = read_content(self.state, self.store, memory_id)
        if current_content is None:
            raise ServiceError(f"{memory_id} failed its integrity check")
        new_content = current_content if content is _UNSET else content
        if not isinstance(new_content, str) or new_content == "":
            raise ServiceError("content must be a non-empty string")
        if len(new_content) > self.settings["limits"]["max_content_chars"]:
            raise ServiceError(f"content exceeds max_content_chars ({self.settings['limits']['max_content_chars']})")
        new_category = memory["category"] if category is _UNSET else category
        if new_category not in self.settings["memory"]["categories"]:
            raise ServiceError(f"invalid category {new_category!r}")
        new_space = memory["space"] if space is _UNSET else space
        new_tags = list(memory["tags"]) if tags is _UNSET else [t.strip() for t in tags if isinstance(t, str) and t.strip()]
        new_valid_from = memory["valid_from"] if valid_from is _UNSET else (valid_from or None)
        new_valid_to = memory["valid_to"] if valid_to is _UNSET else (valid_to or None)
        new_pinned = memory["pinned"] if pinned is _UNSET else bool(pinned)
        try:
            position = self.store.append_revise(
                memory_id,
                new_content,
                space=new_space,
                category=new_category,
                valid_from=new_valid_from,
                valid_to=new_valid_to,
                tags=new_tags,
                pinned=new_pinned,
                writer=writer,
                client=client,
                session=self.session,
                reason=reason,
                dedup_norm_hash=dedup_hash(new_content),
            )
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        updated = self.state.memories[memory_id]
        return {"id": memory_id, "version": updated["version"], "event_position": position, "pinned": updated["pinned"]}

    def undo(self, event_position, *, client=None, writer="human"):
        self.refresh()
        event = next((item for item in self.state.events if item["position"] == event_position), None)
        if event is None:
            raise ServiceError(f"event {event_position} not found")
        target_id = event["target"]
        memory = self.state.memories.get(target_id)
        if memory is None:
            raise ServiceError(f"memory {target_id} not found")
        kind = event["kind"]
        reason = f"undo:#{event_position}"
        if kind == "archive":
            outcome = self.restore(target_id, client=client, writer=writer, reason=reason)
            return {"undone_position": event_position, "action": "restore", **outcome}
        if kind in ("restore", "memory"):
            outcome = self.forget(target_id, client=client, writer=writer, reason=reason)
            return {"undone_position": event_position, "action": "archive", **outcome}
        if kind == "revise":
            versions = memory["versions"]
            idx = next((i for i, v in enumerate(versions) if v["position"] == event_position), None)
            if idx is None or idx == 0:
                raise ServiceError(f"cannot find previous version before event {event_position}")
            previous = versions[idx - 1]
            prev_content = read_content(self.state, self.store, target_id, version_position=previous["position"])
            if prev_content is None:
                raise ServiceError(f"previous version {previous['position']} content is unavailable")
            outcome = self.revise(
                target_id,
                content=prev_content,
                space=previous["space"],
                category=previous["category"],
                tags=previous["tags"],
                valid_from=previous["valid_from"],
                valid_to=previous["valid_to"],
                pinned=previous["pinned"],
                client=client,
                writer=writer,
                reason=reason,
            )
            return {"undone_position": event_position, "action": "revise", **outcome}
        raise ServiceError(f"cannot undo event kind {kind!r}")

    def revert_to_version(self, memory_id, version_position, *, client=None, writer="human"):
        self.refresh()
        memory = self.state.memories.get(memory_id)
        if memory is None or memory["status"] != "active":
            raise ServiceError(f"{memory_id} is not an active memory")
        snapshot = next((v for v in memory["versions"] if v["position"] == version_position), None)
        if snapshot is None:
            raise ServiceError(f"version {version_position} not found for memory {memory_id}")
        content = read_content(self.state, self.store, memory_id, version_position=version_position)
        if content is None:
            raise ServiceError(f"version {version_position} content is unavailable")
        return self.revise(
            memory_id,
            content=content,
            space=snapshot["space"],
            category=snapshot["category"],
            tags=snapshot["tags"],
            valid_from=snapshot["valid_from"],
            valid_to=snapshot["valid_to"],
            pinned=snapshot["pinned"],
            client=client,
            writer=writer,
            reason=f"revert:v{snapshot['version']}",
        )

    def list_memories(self, *, space=None, category=None, status="active", origin=None, query=None, limit=None):
        self.refresh()
        effective_limit = limit or self.settings["web"]["list_limit"]
        items = []
        if query and query.strip() and status == "active":
            spaces = [space] if space else sorted({m["space"] for m in self.state.memories.values() if m["status"] == "active"})
            if spaces:
                found = self.search(query.strip(), spaces=spaces, limit=min(effective_limit, self.settings["search"]["max_limit"]))
                for memory in found["results"]:
                    if category and memory["category"] != category:
                        continue
                    if origin and memory["origin"] != origin:
                        continue
                    items.append(_memory_summary(self.state.memories[memory["id"]], memory["content"]))
        else:
            needle = query.strip().casefold() if query and query.strip() else None
            ordered = sorted(
                self.state.memories.values(),
                key=lambda m: (m["pinned"], m["updated_at"], m["position"]),
                reverse=True,
            )
            for memory in ordered:
                if status and status != "all" and memory["status"] != status:
                    continue
                if space and memory["space"] != space:
                    continue
                if category and memory["category"] != category:
                    continue
                if origin and memory["origin"] != origin:
                    continue
                content = read_content(self.state, self.store, memory["position"])
                if content is None:
                    continue
                if needle and needle not in content.casefold() and not any(needle in t.casefold() for t in memory["tags"]):
                    continue
                items.append(_memory_summary(memory, content))
                if len(items) >= effective_limit:
                    break
        all_spaces = sorted({m["space"] for m in self.state.memories.values()})
        return {
            "items": items,
            "spaces": all_spaces,
            "categories": list(self.settings["memory"]["categories"]),
            "status": self.status(),
        }

    def get_memory(self, memory_id):
        self.refresh()
        memory = self.state.memories.get(memory_id)
        if memory is None:
            raise ServiceError(f"memory {memory_id} not found")
        current_content = read_content(self.state, self.store, memory_id)
        versions = []
        prev_text = None
        for snapshot in memory["versions"]:
            text = read_content(self.state, self.store, memory_id, version_position=snapshot["position"])
            diff_lines = []
            if prev_text is not None and text is not None:
                diff_lines = list(
                    difflib.unified_diff(
                        prev_text.splitlines(),
                        text.splitlines(),
                        fromfile=f"v{snapshot['version'] - 1}",
                        tofile=f"v{snapshot['version']}",
                        lineterm="",
                    )
                )
            versions.append({**snapshot, "content": text, "diff": diff_lines})
            if text is not None:
                prev_text = text
        return {**_memory_summary(memory, current_content), "versions": list(reversed(versions))}

    def about_me(self):
        self.refresh()
        grouped = {}
        ordered = sorted(
            (m for m in self.state.memories.values() if m["status"] == "active" and m["space"] == self.personal_space),
            key=lambda m: (m["pinned"], m["updated_at"], m["position"]),
            reverse=True,
        )
        for memory in ordered:
            content = read_content(self.state, self.store, memory["position"])
            if content is None:
                continue
            grouped.setdefault(memory["category"], []).append(_memory_summary(memory, content))
        return {"space": self.personal_space, "categories": grouped, "status": self.status()}

    def history(self, *, limit=None):
        self.refresh()
        effective_limit = limit or self.settings["web"]["history_limit"]
        recent = list(reversed(self.state.events[-effective_limit:]))
        enriched = []
        for event in recent:
            target = self.state.memories.get(event["target"])
            preview = None
            if target is not None:
                vpos = event["position"] if event["kind"] in ("memory", "revise") else None
                preview = read_content(self.state, self.store, event["target"], version_position=vpos)
            enriched.append({**event, "preview": preview, "target_status": target["status"] if target else None})
        return {"events": enriched, "status": self.status()}

    def profile(self, space=None):
        self.refresh()
        scope = list(dict.fromkeys([space, self.personal_space] if space else [self.default_space, self.personal_space]))
        per_category = self.settings["profile"]["max_memories_per_category"]
        grouped = {}
        warnings = []
        if self._sync_warning:
            warnings.append(self._sync_warning)
        total_active = 0
        for position in sorted(self.state.memories, reverse=True):
            memory = self.state.memories[position]
            if memory["status"] != "active" or memory["space"] not in scope:
                continue
            total_active += 1
            bucket = grouped.setdefault(memory["category"], [])
            if len(bucket) >= per_category:
                continue
            content = read_content(self.state, self.store, position)
            if content is None:
                warnings.append(f"memory {position} failed its integrity check and was withheld")
                continue
            bucket.append(dict(memory, id=position, content=content))
            if memory["origin"] == "external" and position not in self._recent_external_ids:
                self._recent_external_ids.append(position)
        if not self.state.ok:
            warnings.append(f"store integrity problems: {len(self.state.problems)} (run `gonlith verify`)")
        return {"spaces": scope, "categories": grouped, "total_active": total_active, "warnings": warnings}

    def status(self):
        self.refresh()
        memories = self.state.memories.values()
        warnings = [self._sync_warning] if self._sync_warning else []
        return {
            "entries": self.state.size,
            "active": sum(m["status"] == "active" for m in memories),
            "archived": sum(m["status"] == "archived" for m in memories),
            "spaces": dict(Counter(m["space"] for m in memories if m["status"] == "active")),
            "integrity_ok": self.state.ok,
            "problems": len(self.state.problems),
            "warnings": warnings,
        }
