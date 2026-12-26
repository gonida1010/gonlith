# 저장소·재생 검증 상태·검색 색인을 묶어 기억 저장·검색·휴지통 이동을 제공하는 서비스 계층 (docs/design.md §7, §9, §11)
from collections import Counter
from datetime import datetime, timedelta, timezone
import difflib
from pathlib import Path
import re

from gonlith import entries
from gonlith.chunking import chunk_markdown, chunker_name
from gonlith.config import semantic_installed
from gonlith.facts import FactCandidates, is_conversation
from gonlith.index import SearchIndex, dedup_hash
from gonlith.ingest import (
    IngestError,
    IngestProblemStore,
    extract_markdown,
    fetch_url,
    is_audio_source,
    is_url,
    sha256_hex,
    store_blob,
)
from gonlith.mirror import MarkdownMirror
from gonlith.store import Store, StoreError, sync_folder_warning
from gonlith.tidy import KeptSuggestions, exact_duplicate_groups, suggestion_key
from gonlith.verify import extend, read_content, replay, sync_checkpoint, verify_with_checkpoint

_UNSET = object()
WORD_SEPARATORS = re.compile(r"[,;，、；\n]")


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
            chunker=chunker_name(settings),
        )
        self.problems_store = IngestProblemStore(self.store.connection)
        self.kept_suggestions = KeptSuggestions(self.store.connection)
        self.fact_candidates = FactCandidates(self.store.connection)
        self.mirror = MarkdownMirror(self.home, self.store.connection, settings)
        self._semantic = None
        self._semantic_stamp = None
        self._version = self.store.data_version()
        self._ensure_index()
        self._sync_mirror()

    def close(self):
        self.close_semantic()
        self.store.close()

    def close_semantic(self):
        if self._semantic is not None:
            self._semantic.close()
            self._semantic, self._semantic_stamp = None, None

    def semantic_index(self):
        if not semantic_installed(self.home, self.settings):
            self.close_semantic()
            return None
        from gonlith.semantic import SemanticIndex, text_key

        if self._semantic is None:
            self._semantic = SemanticIndex(self.home, self.settings)
        stamp = (self._root(), self.index.chunk_stamp())
        if stamp != self._semantic_stamp:
            items = [
                {"kind": "document", "space": chunk["space"], "chunk": chunk, "text": chunk["text"], "key": text_key(chunk["text"])}
                for chunk in self.index.all_chunks()
            ]
            for position, memory in sorted(self._active().items()):
                content = read_content(self.state, self.store, position)
                if content is not None:
                    items.append(
                        {"kind": "memory", "space": memory["space"], "position": position, "text": content, "key": text_key(content)}
                    )
            self._semantic.set_items(items)
            self._semantic_stamp = stamp
        return self._semantic

    def embed_pending(self, *, keep_alive=None):
        self.refresh()
        semantic = self.semantic_index()
        if semantic is None:
            return 0
        root = self._root()
        count = semantic.embed_pending(keep_alive=keep_alive)
        semantic.finish(root)
        semantic.unload()
        return count

    def _candidates(self, query, scope, kinds, limit, positions=frozenset()):
        memories = self.index.candidates(query, scope, limit, positions) if "memory" in kinds else []
        chunks = self.index.chunk_candidates(query, scope, limit) if "document" in kinds else []
        semantic = self.semantic_index()
        if semantic is None:
            return memories, chunks, "keyword"
        semantic.embed_pending(budget_seconds=float(self.settings["semantic"]["search_budget_seconds"]))
        ranked = semantic.candidates(
            query,
            limit,
            lambda item: item["kind"] in kinds and (item["space"] in scope or item.get("position") in positions),
        )
        waiting = semantic.pending()
        waiting_positions = {item["position"] for item in waiting if item["kind"] == "memory"}
        chunk_ids = {item["chunk"]["chunk_id"] for item in waiting if item["kind"] == "document"}
        scores = [score for _, score in ranked] or [0.0]

        def interleaved(rank):
            return scores[min(rank, len(scores) - 1)]

        memories = [position for position, _ in memories if position in waiting_positions]
        chunks = [chunk for chunk in chunks if chunk["chunk_id"] in chunk_ids]
        memories = [(position, interleaved(rank)) for rank, position in enumerate(memories)]
        chunks = [dict(chunk, score=interleaved(rank)) for rank, chunk in enumerate(chunks)]
        for item, score in ranked:
            if item["kind"] == "memory":
                memories.append((item["position"], score))
            else:
                chunks.append(dict(item["chunk"], score=score))
        return memories, chunks, "semantic"

    def _sync_mirror(self, only_keys=None, only_doc_ids=None):
        if self.mirror.enabled:
            self.mirror.sync(
                self.state.memories,
                lambda position: read_content(self.state, self.store, position),
                only_keys=only_keys,
                documents=self.state.documents,
                only_doc_ids=only_doc_ids,
            )

    def _active_documents(self):
        return {
            position: doc
            for position, doc in self.state.documents.items()
            if doc["status"] == "active" and doc["integrity"] == "ok"
        }

    def _chunk_document(self, position):
        doc = self.state.documents.get(position)
        if doc is None:
            return []
        content = read_content(self.state, self.store, position)
        if not content:
            return []
        cfg = self.settings["ingest"]
        return chunk_markdown(
            doc["title"],
            content,
            max_chars=int(cfg["chunk_max_chars"]),
            contextual_headers=bool(cfg["contextual_headers"]),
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
        active_docs = self._active_documents()
        if not self.index.is_current(self._root()) or self.index.indexed_positions() != set(active):
            self.index.rebuild(
                active,
                lambda position: read_content(self.state, self.store, position),
                self._root(),
                log_size=self.state.size,
            )
            self.index.rebuild_documents(active_docs, self._chunk_document, self._root(), log_size=self.state.size)
        elif not self.index.chunks_current() or self.index.indexed_document_positions() != set(active_docs):
            self.index.rebuild_documents(active_docs, self._chunk_document, self._root(), log_size=self.state.size)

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
        dirty_docs = set()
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
                        tags=[*memory["tags"], *memory["search_words"]],
                        category=memory["category"],
                        log_size=self.state.size,
                    )
                dirty_mirror.add((memory["space"], memory["category"]))
            doc = self.state.documents.get(position)
            if doc is not None and doc["status"] == "active":
                chunks = self._chunk_document(position)
                self.index.set_document_chunks(
                    position,
                    doc["space"],
                    chunks,
                    doc["tags"],
                    self._root(),
                    log_size=self.state.size,
                )
                dirty_docs.add(position)
            if position in self.state.archives:
                target_id = self.state.archives[position]
                if target_id in self.state.memories:
                    self.index.remove(target_id, self._root(), log_size=self.state.size)
                    target = self.state.memories[target_id]
                    dirty_mirror.add((target["space"], target["category"]))
                elif target_id in self.state.documents:
                    self.index.remove_document(target_id, self._root(), log_size=self.state.size)
                    dirty_docs.add(target_id)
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
                            tags=[*target["tags"], *target["search_words"]],
                            category=target["category"],
                            log_size=self.state.size,
                        )
                    dirty_mirror.add((target["space"], target["category"]))
            if position in self.state.restores:
                target_id = self.state.restores[position]
                if target_id in self.state.memories:
                    target = self.state.memories[target_id]
                    if target["status"] == "active":
                        content = read_content(self.state, self.store, target_id)
                        if content is not None:
                            self.index.add(
                                target_id,
                                target["space"],
                                content,
                                self._root(),
                                tags=[*target["tags"], *target["search_words"]],
                                category=target["category"],
                                log_size=self.state.size,
                            )
                        dirty_mirror.add((target["space"], target["category"]))
                elif target_id in self.state.documents:
                    target = self.state.documents[target_id]
                    if target["status"] == "active":
                        chunks = self._chunk_document(target_id)
                        self.index.set_document_chunks(
                            target_id,
                            target["space"],
                            chunks,
                            target["tags"],
                            self._root(),
                            log_size=self.state.size,
                        )
                        dirty_docs.add(target_id)
        if dirty_mirror or dirty_docs:
            self._sync_mirror(only_keys=dirty_mirror, only_doc_ids=dirty_docs)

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

    def _clean_search_words(self, words):
        limits = self.settings["limits"]
        parts = (part.strip() for word in words if isinstance(word, str) for part in WORD_SEPARATORS.split(word))
        cleaned = dict.fromkeys(part for part in parts if part)
        return [word for word in cleaned if len(word) <= limits["max_search_word_chars"]][: limits["max_search_words"]]

    def remember(
        self,
        content,
        *,
        category,
        space=None,
        tags=(),
        search_words=(),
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
            external_refs = [
                position
                for position in self._recent_external_ids
                if position in self.state.memories or position in self.state.documents
            ]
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
                search_words=self._clean_search_words(search_words),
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

    def search(self, query, *, spaces=None, limit, as_of=None, kinds=None, share_insights=True, only_insights=False):
        self.refresh()
        max_limit = self.settings["search"]["max_limit"]
        if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= max_limit:
            raise ServiceError(f"limit must be an integer between 1 and {max_limit}")
        if as_of is not None and not entries.is_valid_instant(as_of):
            raise ServiceError(f"invalid as_of instant {as_of!r}")
        active_kinds = set(kinds) if kinds else {"memory", "document"}
        unknown = active_kinds - {"memory", "document"}
        if unknown:
            raise ServiceError(f"unknown kinds {sorted(unknown)}")
        scope = [] if only_insights else list(dict.fromkeys(spaces or [self.default_space, self.personal_space]))
        shared = self._shared_insights() if only_insights or share_insights else frozenset()
        pinned_boost = float(self.settings["search"]["pinned_boost"])
        pinned_margin = float(self.settings["semantic"]["pinned_margin"])
        fetch_limit = max(limit * 4, max_limit)
        results, warnings = [], []
        if self._sync_warning:
            warnings.append(self._sync_warning)
        if as_of is not None:
            active_kinds.discard("document")
        memory_hits, chunk_hits, ranking = self._candidates(query, scope, active_kinds, fetch_limit, shared)
        for position, score in memory_hits:
            memory = self.state.memories.get(position)
            if memory is None or memory["status"] != "active":
                continue
            if as_of is not None and not entries.instant_matches_window(as_of, memory["valid_from"], memory["valid_to"]):
                continue
            content = read_content(self.state, self.store, position)
            if content is None:
                warnings.append(f"memory {position} failed its integrity check and was withheld")
                continue
            boosted = score
            if memory["pinned"]:
                boosted = score + pinned_margin if ranking == "semantic" else score * pinned_boost
            results.append(dict(memory, id=position, kind="memory", content=content, score=boosted))
        for chunk in chunk_hits:
            doc = self.state.documents.get(chunk["doc_position"])
            if doc is None or doc["status"] != "active":
                continue
            if read_content(self.state, self.store, doc["position"]) is None:
                warnings.append(f"document {doc['position']} failed its integrity check and was withheld")
                continue
            results.append(
                {
                    "id": doc["position"],
                    "kind": "document",
                    "content": chunk["text"],
                    "category": "document",
                    "space": doc["space"],
                    "tags": list(doc["tags"]),
                    "origin": "external",
                    "source": doc["source_kind"],
                    "source_uri": doc["source_uri"],
                    "title": doc["title"],
                    "heading_path": chunk["heading_path"],
                    "chunk_index": chunk["chunk_index"],
                    "client": doc["client"],
                    "recorded_at": doc["recorded_at"],
                    "valid_from": None,
                    "valid_to": None,
                    "pinned": False,
                    "version": 1,
                    "score": chunk["score"],
                }
            )
        results.sort(key=lambda item: item["score"], reverse=True)
        if scope:
            own = [item for item in results if item["space"] in scope][:limit]
            extra = [item for item in results[:limit] if item["space"] not in scope][: self.settings["insights"]["shared_extra"]]
            results = sorted([*own, *extra], key=lambda item: item["score"], reverse=True)
        else:
            results = results[:limit]
        for item in results:
            if item["origin"] == "external" and item["id"] not in self._recent_external_ids:
                self._recent_external_ids.append(item["id"])
        if not self.state.ok:
            warnings.append(f"store integrity problems: {len(self.state.problems)} (run `gonlith verify`)")
        return {
            "results": results,
            "warnings": warnings,
            "spaces": scope,
            "ranking": ranking,
            "weak_match": not results or (ranking == "keyword" and self._is_weak_match(query, results)),
        }

    def _is_weak_match(self, query, results):
        wanted = set(self.index.tokenize(query))
        texts = (
            " ".join([item["content"], item["category"], *item["tags"], *item.get("search_words", ()), str(item.get("heading_path") or "")])
            for item in results
        )
        best = max(len(wanted & set(self.index.tokenize(text))) for text in texts)
        return best < self.settings["search"]["weak_match_share"] * len(wanted)

    def known_space(self, space):
        self.refresh()
        if space in (self.default_space, self.personal_space) or space in self.settings["spaces"]["visibility"]:
            return True
        return any(item["space"] == space for items in (self.state.memories, self.state.documents) for item in items.values())

    def no_match_memories(self, spaces, *, as_of=None, skip=()):
        options = self.settings["search"]
        room = {True: options["no_match_pinned"], False: options["no_match_recent"]}
        chosen = {True: [], False: []}
        for position, memory in sorted(self._active().items(), reverse=True):
            group = chosen[bool(memory["pinned"])]
            if position in skip or memory["space"] not in spaces or memory["origin"] == "external" or len(group) >= room[bool(memory["pinned"])]:
                continue
            if as_of is not None and not entries.instant_matches_window(as_of, memory["valid_from"], memory["valid_to"]):
                continue
            content = read_content(self.state, self.store, position)
            if content is not None:
                group.append(dict(memory, id=position, kind="memory", content=content, score=0.0))
        return [*chosen[True], *chosen[False]]

    def forget(self, memory_id, *, client, reason=None, writer="agent"):
        self.refresh()
        item = self.state.memories.get(memory_id) or self.state.documents.get(memory_id)
        if item is None or item["status"] != "active":
            raise ServiceError(f"{memory_id} is not an active memory or document")
        try:
            position = self.store.append_archive(memory_id, writer=writer, client=client, session=self.session, reason=reason)
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        return {"id": memory_id, "status": "archived", "event_position": position}

    def restore(self, memory_id, *, client=None, writer="human", reason=None):
        self.refresh()
        item = self.state.memories.get(memory_id) or self.state.documents.get(memory_id)
        if item is None or item["status"] != "archived":
            raise ServiceError(f"{memory_id} is not in the trash")
        is_memory = memory_id in self.state.memories
        current_content = read_content(self.state, self.store, memory_id) if is_memory else None
        norm_hash = dedup_hash(current_content) if current_content is not None else None
        try:
            position = self.store.append_restore(
                memory_id,
                writer=writer,
                client=client,
                session=self.session,
                reason=reason,
                dedup_space=item["space"] if is_memory else None,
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
        search_words=_UNSET,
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
        if search_words is _UNSET:
            search_words = memory["search_words"] if new_content == current_content else ()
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
                search_words=self._clean_search_words(search_words),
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
        if kind == "memory" and self._merged_into(target_id):
            return {"undone_position": event_position, "action": "unmerge", **self.unmerge(target_id, client=client, writer=writer)}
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
                search_words=previous["search_words"],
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
            search_words=snapshot["search_words"],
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
                search_settings = self.settings["search"]
                cap = search_settings["default_limit" if semantic_installed(self.home, self.settings) else "max_limit"]
                found = self.search(query.strip(), spaces=spaces, limit=min(effective_limit, cap), kinds=["memory"], share_insights=False)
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

    def _shared_insights(self):
        options = self.settings["insights"]
        private = set(options["excluded_spaces"]) | {
            space for space, scope in self.settings["spaces"]["visibility"].items() if scope in options["private_visibility"]
        }
        return frozenset(
            position
            for position, memory in self._active().items()
            if memory["category"] == options["category"] and memory["space"] not in private
        )

    def _merged_into(self, target_id):
        reason = self.settings["insights"]["merge_reason"].format(id=target_id)
        return [
            position
            for position, memory in self.state.memories.items()
            if memory["status"] == "archived" and memory["archive_reason"] == reason
        ]

    def _source_summary(self, position):
        memory = self.state.memories.get(position)
        if memory is not None:
            content = read_content(self.state, self.store, position) or ""
            return {
                "id": position,
                "kind": "memory",
                "title": content.partition("\n")[0],
                "status": memory["status"],
                "changed_at": memory["versions"][-1]["position"],
            }
        document = self.state.documents[position]
        return {
            "id": position,
            "kind": "document",
            "title": document["title"],
            "status": document["status"],
            "changed_at": position,
        }

    def _insight_summary(self, position):
        memory = self.state.memories[position]
        content = read_content(self.state, self.store, position)
        if content is None:
            return None
        return {
            **_memory_summary(memory, content),
            "sources": [self._source_summary(source) for source in memory["derived_from"]],
            "merged_from": sorted(self._merged_into(position)),
        }

    def insights(self):
        self.refresh()
        category = self.settings["insights"]["category"]
        ordered = sorted(
            (memory for memory in self._active().values() if memory["category"] == category),
            key=lambda memory: (memory["pinned"], memory["updated_at"], memory["position"]),
            reverse=True,
        )
        items = [item for memory in ordered if (item := self._insight_summary(memory["position"])) is not None]
        topics = Counter(tag for item in items for tag in item["tags"])
        briefs = [
            {**_memory_summary(memory, content), "stale_sources": self._stale_sources(memory)}
            for memory in sorted(self._active().values(), key=lambda memory: memory["position"], reverse=True)
            if memory["category"] == self.settings["insights"]["brief_category"]
            and any(self.state.memories.get(p, {}).get("category") == category for p in memory["derived_from"])
            and (content := read_content(self.state, self.store, memory["position"])) is not None
        ]
        return {
            "items": items,
            "briefs": briefs,
            "topics": [{"topic": topic, "count": count} for topic, count in sorted(topics.items(), key=lambda t: (-t[1], t[0]))],
            "spaces": sorted({memory["space"] for memory in self._active().values()} | {self.default_space}),
            "status": self.status(),
        }

    def related_insights(self, topic):
        self.refresh()
        if not isinstance(topic, str) or not topic.strip():
            raise ServiceError("topic must be a non-empty string")
        wanted = topic.casefold()
        tagged = [
            position
            for position in self._shared_insights()
            if any(tag.casefold() in wanted for tag in self.state.memories[position]["tags"])
        ]
        found = self.search(topic, limit=self.settings["insights"]["related_limit"], kinds=["memory"], only_insights=True)
        ranked = [memory["id"] for memory in found["results"]]
        order = {position: rank for rank, position in enumerate(ranked)}
        suggested = {*tagged, *ranked[: self.settings["insights"]["preselect_top"]]}
        tagged.sort(key=lambda position: (order.get(position, len(order)), position))
        items = []
        for position in dict.fromkeys([*tagged, *ranked]):
            item = self._insight_summary(position)
            if item is not None:
                items.append({**item, "tag_match": position in tagged, "suggested": position in suggested})
        return {"topic": topic.strip(), "items": items, "ranking": found["ranking"], "warnings": found["warnings"]}

    def _chosen(self, ids, category=None):
        chosen = sorted(set(ids))
        for position in chosen:
            memory = self.state.memories.get(position)
            if memory is None or memory["status"] != "active" or category not in (None, memory["category"]):
                raise ServiceError(f"{position} is not an active {category or 'memory'}")
        return chosen

    def _inherited_source(self, positions):
        external = [self.state.memories[p]["source"] for p in positions if self.state.memories[p]["origin"] == "external"]
        return external[0] if external else "user_typed"

    def start_from_insights(self, topic, ids, *, space, locale="en", client=None, writer="human"):
        self.refresh()
        chosen = self._chosen(ids, self.settings["insights"]["category"])
        if not chosen or not isinstance(topic, str) or not topic.strip():
            raise ServiceError("choose a topic and at least one insight")
        if not isinstance(space, str) or not space.strip():
            raise ServiceError("space must be a non-empty string")
        options = self.settings["insights"]
        headings = options["brief_heading"]
        lines = [headings.get(locale, headings["en"]).format(topic=topic.strip())]
        for position in chosen:
            content = read_content(self.state, self.store, position)
            if content is None:
                raise ServiceError(f"{position} failed its integrity check")
            lines.append(f"- {content.partition(chr(10))[0]} (#{position})")
        return self.remember(
            "\n".join(lines),
            category=options["brief_category"],
            space=space.strip(),
            source=self._inherited_source(chosen),
            client=client,
            writer=writer,
            derived_from=chosen,
        )

    def _stale_sources(self, memory):
        written = memory["versions"][-1]["position"]
        sources = [self._source_summary(source) for source in memory["derived_from"]]
        return [source for source in sources if source["status"] != "active" or source["changed_at"] > written]

    def merge(self, ids, content, *, space=None, tags=None, client=None, writer="human"):
        self.refresh()
        chosen = self._chosen(ids)
        if len(chosen) < 2:
            raise ServiceError("choose at least two memories to merge")
        members = [self.state.memories[position] for position in chosen]
        newest = max(members, key=lambda member: member["versions"][-1]["position"])
        outcome = self.remember(
            content,
            category=newest["category"],
            space=space or members[0]["space"],
            valid_from=newest["valid_from"],
            valid_to=newest["valid_to"],
            tags=sorted({tag for member in members for tag in member["tags"]}) if tags is None else tags,
            search_words=[word for member in reversed(members) for word in member["search_words"]],
            source=self._inherited_source(chosen),
            client=client,
            writer=writer,
            derived_from=chosen,
        )
        merged_id = outcome["id"]
        if outcome["duplicate"] and merged_id not in chosen:
            raise ServiceError(f"the same text is already saved as #{merged_id}; include it in the merge")
        if any(member["pinned"] for member in members) and not self.state.memories[merged_id]["pinned"]:
            self.revise(merged_id, pinned=True, client=client, writer=writer, reason="pin")
        reason = self.settings["insights"]["merge_reason"].format(id=merged_id)
        archived = [position for position in chosen if position != merged_id]
        for position in archived:
            self.forget(position, client=client, writer=writer, reason=reason)
        return {"id": merged_id, "merged_from": archived}

    def unmerge(self, memory_id, *, client=None, writer="human"):
        self.refresh()
        members = self._merged_into(memory_id)
        if not members:
            raise ServiceError(f"{memory_id} is not a merged memory")
        reason = self.settings["insights"]["unmerge_reason"].format(id=memory_id)
        for position in members:
            self.restore(position, client=client, writer=writer, reason=reason)
        memory = self.state.memories[memory_id]
        created_by_merge = set(members) <= set(memory["derived_from"])
        if created_by_merge and memory["status"] == "active":
            self.forget(memory_id, client=client, writer=writer, reason=reason)
        return {"id": memory_id, "restored": sorted(members), "archived": created_by_merge}

    def _similar_pairs(self, active):
        semantic = self.semantic_index()
        if semantic is None:
            return [], {"enabled": False, "waiting": 0, "skipped": 0}
        semantic.embed_pending(budget_seconds=float(self.settings["semantic"]["search_budget_seconds"]))
        order, scores, skipped = semantic.similarity(active.keys())
        shared = self._shared_insights()
        kept = self.kept_suggestions.keys()
        allowed = scores.copy()
        keys = {}
        texts = [read_content(self.state, self.store, position) for position in order]
        index = {position: row for row, position in enumerate(order)}
        for row, position in enumerate(order):
            memory = active[position]
            for column in range(row, len(order)):
                other = active[order[column]]
                together = memory["space"] == other["space"] or (position in shared and order[column] in shared)
                related = order[column] in memory["derived_from"] or position in other["derived_from"]
                if row == column or not together or related:
                    allowed[row, column] = allowed[column, row] = -1.0
        threshold = float(self.settings["tidy"]["similar_threshold"])
        for row, column in zip(*(allowed >= threshold).nonzero()):
            if row < column:
                key = suggestion_key("similar", texts[row], texts[column])
                if key in kept:
                    allowed[row, column] = allowed[column, row] = -1.0
                else:
                    keys[row, column] = key
        pairs = []
        if len(order) > 1:
            nearest = allowed.argmax(axis=1)
            for (row, column), key in keys.items():
                if nearest[row] == column and nearest[column] == row:
                    older, newer = sorted(
                        (active[order[row]], active[order[column]]), key=lambda memory: memory["versions"][-1]["position"]
                    )
                    pairs.append(
                        {
                            "key": key,
                            "score": float(allowed[row, column]),
                            "older": _memory_summary(older, texts[index[older["position"]]]),
                            "newer": _memory_summary(newer, texts[index[newer["position"]]]),
                        }
                    )
        waiting = sum(1 for item in semantic.pending() if item["kind"] == "memory")
        return sorted(pairs, key=lambda pair: -pair["score"]), {"enabled": True, "waiting": waiting, "skipped": skipped}

    def suggestions(self):
        self.refresh()
        active = {
            position: memory
            for position, memory in self._active().items()
            if read_content(self.state, self.store, position) is not None
        }
        kept = self.kept_suggestions.keys()
        now = entries.now_timestamp()
        expired = []
        for position in sorted(active, reverse=True):
            memory = active[position]
            item = _memory_summary(memory, read_content(self.state, self.store, position))
            if memory["valid_to"] is not None and not entries.instant_matches_window(now, None, memory["valid_to"]):
                key = suggestion_key("expired", item["content"], memory["valid_to"])
                if key not in kept:
                    expired.append({"key": key, "item": item})
        similar, meaning = self._similar_pairs(active)
        shown = self.settings["tidy"]["show_limit"]
        return {
            "similar": similar[:shown],
            "similar_total": len(similar),
            "expired": expired,
            "facts": self._open_facts(),
            "meaning": meaning,
            "status": self.status(),
        }

    def keep_suggestion(self, key):
        data = self.suggestions()
        if key not in {entry["key"] for kind in ("similar", "expired") for entry in data[kind]}:
            raise ServiceError("this suggestion is no longer open")
        self.kept_suggestions.keep(key)
        return {"key": key, "kept": True}

    def _open_facts(self):
        groups = {}
        for candidate in self.fact_candidates.open():
            document = self.state.documents.get(candidate["document"])
            if document is not None and document["status"] == "active":
                group = groups.setdefault(
                    candidate["document"],
                    {"document": candidate["document"], "title": document["title"], "space": document["space"], "facts": []},
                )
                group["facts"].append({"id": candidate["id"], "content": candidate["content"]})
        return list(groups.values())

    def conversation(self, document_id):
        document = self.get_document(document_id)
        if document["status"] != "active" or not is_conversation(self.state.documents[document_id], self.settings):
            raise ServiceError(f"document {document_id} is not an active conversation")
        return document

    def resolve_facts(self, document_id, chosen, *, client=None):
        self.refresh()
        group = next((group for group in self._open_facts() if group["document"] == document_id), None)
        waiting = {fact["id"]: fact["content"] for fact in group["facts"]} if group else {}
        if not waiting or not set(chosen) <= set(waiting):
            raise ServiceError("these facts are no longer waiting")
        options = self.settings["facts"]
        saved = []
        for number in sorted(set(chosen)):
            outcome = self.remember(
                waiting[number],
                category=options["category"],
                space=group["space"],
                source=options["source"],
                client=client,
                writer="human",
                derived_from=[document_id],
            )
            self.fact_candidates.resolve([number], "saved")
            saved.append(outcome["id"])
        self.fact_candidates.resolve(sorted(set(waiting) - set(chosen)), "skipped")
        return {"saved": saved, "skipped": len(waiting) - len(set(chosen))}

    def tidy_exact_duplicates(self):
        self.refresh()
        template = self.settings["tidy"]["duplicate_reason"]
        prefix = template.partition("{id}")[0]
        returned = {
            event["target"] for event in self.state.events if event["kind"] == "archive" and (event["reason"] or "").startswith(prefix)
        }
        archived = []
        for group in exact_duplicate_groups(self.store.connection):
            members = [position for position in group if self._is_active(position)]
            if len(members) < 2:
                continue
            keeper = next((position for position in members if self.state.memories[position]["pinned"]), members[0])
            for position in members:
                memory = self.state.memories[position]
                if position == keeper or memory["pinned"] or position in returned:
                    continue
                missing = set(memory["tags"]) - set(self.state.memories[keeper]["tags"])
                if missing:
                    self.revise(keeper, tags=sorted({*self.state.memories[keeper]["tags"], *missing}), writer="agent", reason="tags")
                self.forget(position, client=None, reason=template.format(id=keeper))
                archived.append(position)
        return archived

    def get_document(self, document_id):
        self.refresh()
        document = self.state.documents.get(document_id)
        content = read_content(self.state, self.store, document_id) if document is not None else None
        if content is None:
            raise ServiceError(f"document {document_id} not found")
        return {
            "id": document_id,
            "title": document["title"],
            "space": document["space"],
            "source_uri": document["source_uri"],
            "status": document["status"],
            "content": content,
        }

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
            elif event["target"] in self.state.documents:
                preview = self.state.documents[event["target"]]["title"]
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

    def ingest_bytes(
        self,
        filename,
        raw_bytes,
        *,
        source_kind="upload",
        source_uri=None,
        media_type=None,
        space=None,
        tags=(),
        client=None,
        writer="human",
        use_ocr=False,
        copy_blob=True,
        keep_audio=None,
    ):
        self.refresh()
        max_bytes = int(self.settings["ingest"]["max_upload_bytes"])
        if len(raw_bytes) > max_bytes:
            raise ServiceError(f"file exceeds max_upload_bytes ({max_bytes})")
        space = space or self.default_space
        effective_uri = source_uri or filename
        is_audio = is_audio_source(effective_uri, media_type)
        store_original = (
            bool(self.settings["voice"]["keep_original_audio"] if keep_audio is None else keep_audio)
            if is_audio
            else copy_blob
        )
        raw_hash = store_blob(self.home, self.settings, raw_bytes)[0] if store_original else sha256_hex(raw_bytes)
        for pos, existing in self.state.documents.items():
            if (
                existing["status"] == "active"
                and existing["space"] == space
                and existing["raw_hash"] == raw_hash
                and not use_ocr
            ):
                return {
                    "id": pos,
                    "duplicate": True,
                    "space": space,
                    "title": existing["title"],
                    "converter": existing["converter"],
                    "chunks": self.index.document_chunk_count(pos),
                    "needs_ocr": False,
                }
        try:
            extracted = extract_markdown(raw_bytes, effective_uri, self.settings, media_type=media_type, use_ocr=use_ocr)
        except IngestError as error:
            self.problems_store.record(effective_uri, str(error), needs_ocr=False)
            raise ServiceError(str(error)) from error
        if not extracted["markdown"]:
            reason = (
                "no extractable text found (likely scanned PDF; retry with docling OCR)"
                if extracted["needs_ocr"]
                else "extracted document text is empty"
            )
            self.problems_store.record(effective_uri, reason, needs_ocr=bool(extracted["needs_ocr"]))
            raise ServiceError(reason)
        if extracted["needs_ocr"]:
            self.problems_store.record(
                effective_uri,
                f"low text density ({extracted['chars_per_page']} chars/page); consider docling OCR re-extraction",
                needs_ocr=True,
            )
        try:
            position = self.store.append_document(
                extracted["markdown"],
                space=space,
                title=extracted["title"],
                source_kind=source_kind,
                source_uri=effective_uri,
                media_type=extracted["media_type"],
                raw_hash=raw_hash,
                converter=extracted["converter"],
                tags=list(tags),
                writer=writer,
                client=client,
                session=self.session,
            )
        except (StoreError, entries.EntryError) as error:
            raise ServiceError(str(error)) from error
        self._advance()
        return {
            "id": position,
            "duplicate": False,
            "space": space,
            "title": extracted["title"],
            "source_uri": effective_uri,
            "converter": extracted["converter"],
            "raw_hash": raw_hash,
            "chunks": self.index.document_chunk_count(position),
            "needs_ocr": bool(extracted["needs_ocr"]),
            "chars_per_page": extracted["chars_per_page"],
        }

    def ingest_file(
        self,
        path,
        *,
        space=None,
        tags=(),
        client=None,
        writer="human",
        use_ocr=False,
        copy_blob=True,
        keep_audio=None,
    ):
        file_path = Path(path).expanduser().resolve()
        if not file_path.is_file():
            raise ServiceError(f"file not found: {file_path}")
        raw_bytes = file_path.read_bytes()
        return self.ingest_bytes(
            file_path.name,
            raw_bytes,
            source_kind="file",
            source_uri=str(file_path),
            space=space,
            tags=tags,
            client=client,
            writer=writer,
            use_ocr=use_ocr,
            copy_blob=copy_blob,
            keep_audio=keep_audio,
        )

    def ingest_url(self, url, *, space=None, tags=(), client=None, writer="human"):
        try:
            raw_bytes, media_type, final_url = fetch_url(url, self.settings)
        except IngestError as error:
            self.problems_store.record(url, str(error), needs_ocr=False)
            raise ServiceError(str(error)) from error
        return self.ingest_bytes(
            final_url,
            raw_bytes,
            source_kind="url",
            source_uri=final_url,
            media_type=media_type,
            space=space,
            tags=tags,
            client=client,
            writer=writer,
            copy_blob=True,
        )

    def ingest(self, source, *, space=None, tags=(), client=None, writer="human", use_ocr=False, keep_audio=None):
        if is_url(source):
            return self.ingest_url(source, space=space, tags=tags, client=client, writer=writer)
        return self.ingest_file(
            source, space=space, tags=tags, client=client, writer=writer, use_ocr=use_ocr, keep_audio=keep_audio
        )

    def list_documents(self, *, space=None, status="active"):
        self.refresh()
        items = []
        ordered = sorted(self.state.documents.values(), key=lambda d: (d["recorded_at"], d["position"]), reverse=True)
        for doc in ordered:
            if status and status != "all" and doc["status"] != status:
                continue
            if space and doc["space"] != space:
                continue
            items.append(
                {
                    "id": doc["position"],
                    "title": doc["title"],
                    "space": doc["space"],
                    "source_kind": doc["source_kind"],
                    "source_uri": doc["source_uri"],
                    "media_type": doc["media_type"],
                    "converter": doc["converter"],
                    "conversation": is_conversation(doc, self.settings),
                    "raw_hash": doc["raw_hash"],
                    "tags": list(doc["tags"]),
                    "status": doc["status"],
                    "recorded_at": doc["recorded_at"],
                    "chunks": self.index.document_chunk_count(doc["position"]),
                }
            )
        return {"documents": items, "problems": self.problems_store.list_all(), "status": self.status()}

    def status(self):
        self.refresh()
        memories = self.state.memories.values()
        docs = self.state.documents.values()
        warnings = [self._sync_warning] if self._sync_warning else []
        return {
            "entries": self.state.size,
            "active": sum(m["status"] == "active" for m in memories),
            "archived": sum(m["status"] == "archived" for m in memories),
            "documents": sum(d["status"] == "active" for d in docs),
            "spaces": dict(Counter(m["space"] for m in memories if m["status"] == "active")),
            "integrity_ok": self.state.ok,
            "problems": len(self.state.problems),
            "warnings": warnings,
            "semantic": self.semantic_status(),
        }

    def semantic_status(self):
        semantic = self.semantic_index()
        return {"enabled": False} if semantic is None else {"enabled": True, **semantic.progress()}
