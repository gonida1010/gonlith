# 저장소·재생 검증 상태·검색 색인을 묶어 기억 저장·검색·휴지통 이동을 제공하는 서비스 계층 (docs/design.md §7, §9, §11)
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path

from gonlith import entries
from gonlith.index import SearchIndex, dedup_hash
from gonlith.store import Store, StoreError, sync_folder_warning
from gonlith.verify import extend, read_content, replay, sync_checkpoint, verify_with_checkpoint


class ServiceError(ValueError):
    pass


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
        self._version = self.store.data_version()
        self._ensure_index()

    def close(self):
        self.store.close()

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
        self.state = verify_with_checkpoint(extend(self.state, self.store), self.checkpoint_path)
        sync_checkpoint(self.checkpoint_path, self.state)
        if self.state.size < previous or self.state.first_bad_position is not None:
            self._ensure_index()
            return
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
            if position in self.state.archives:
                self.index.remove(self.state.archives[position], self._root(), log_size=self.state.size)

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
        fetch_limit = max(limit * 4, max_limit) if as_of is not None else limit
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
            results.append(dict(memory, id=position, content=content, score=score))
            if memory["origin"] == "external" and position not in self._recent_external_ids:
                self._recent_external_ids.append(position)
            if len(results) >= limit:
                break
        if not self.state.ok:
            warnings.append(f"store integrity problems: {len(self.state.problems)} (run `gonlith verify`)")
        return {"results": results, "warnings": warnings, "spaces": scope}

    def forget(self, memory_id, *, client, reason=None, writer="agent"):
        self.refresh()
        memory = self.state.memories.get(memory_id)
        if memory is None or memory["status"] != "active":
            raise ServiceError(f"{memory_id} is not an active memory")
        try:
            self.store.append_archive(memory_id, writer=writer, client=client, session=self.session, reason=reason)
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        return {"id": memory_id, "status": "archived"}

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
