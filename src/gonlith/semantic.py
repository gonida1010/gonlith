# 선택형 의미 검색: 공식 모델 내려받기·int8 변환, 토큰별 벡터 인코더, 내용 해시로 찾는 벡터 저장소와 MaxSim 검색 (docs/design.md §9)
import hashlib
import json
import os
import shutil
import sqlite3
import threading
import time
import urllib.request
from importlib.resources import files
from pathlib import Path

import numpy as np

from gonlith.config import FILE_BUSY_ERRORS, WEIGHTS_FILE, semantic_installed, semantic_model_dir, semantic_removal_marker

BLOCK_BYTES = 1 << 20
GRAPH_FILE = "graph.onnx"
RECIPE_FILE = "recipe.json"
INT8_MAX = 127
SCHEMA = """
CREATE TABLE IF NOT EXISTS vectors (text_hash BLOB PRIMARY KEY, tokens INTEGER NOT NULL, data BLOB NOT NULL) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""


class SemanticError(RuntimeError):
    pass


def text_key(text):
    return hashlib.sha256(text.encode("utf-8")).digest()


def _file_sha256(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for block in iter(lambda: handle.read(BLOCK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def read_tensors(path):
    with Path(path).open("rb") as handle:
        header_bytes = int.from_bytes(handle.read(8), "little")
        header = json.loads(handle.read(header_bytes))
    raw = np.memmap(path, dtype=np.uint8, mode="r", offset=8 + header_bytes)
    for name, entry in header.items():
        if name == "__metadata__":
            continue
        start, end = entry["data_offsets"]
        if entry["dtype"] == "BF16":
            values = (raw[start:end].view("<u2").astype("<u4") << 16).view("<f4")
        elif entry["dtype"] == "F32":
            values = np.array(raw[start:end].view("<f4"))
        else:
            raise SemanticError(f"unsupported tensor type {entry['dtype']}")
        yield name, values.reshape(entry["shape"])


def _converted(rule, tensors):
    if rule["kind"] == "zeros":
        return np.zeros(rule["bytes"], dtype=np.uint8)
    values = tensors[rule["file"]][rule["tensor"]]
    values = values.T if rule["transpose"] else values
    if rule["kind"] == "float32":
        return values
    if rule["kind"] == "uint8":
        return np.clip(np.round(values / np.float32(rule["scale"])) + rule["zero_point"], 0, 255).astype(np.uint8)
    scale = np.abs(values).max(axis=rule["axis"], keepdims=True) / np.float32(INT8_MAX)
    if rule["kind"] == "int8_scale":
        return scale
    safe = np.where(scale == 0, np.float32(1), scale)
    return np.clip(np.round(values / safe), -INT8_MAX, INT8_MAX).astype(np.int8)


def build_weights(recipe, source, target):
    names = sorted({rule["file"] for rule in recipe["weights"] if "file" in rule})
    tensors = {name: dict(read_tensors(Path(source) / name)) for name in names}
    with Path(target).open("wb") as handle:
        for rule in recipe["weights"]:
            data = np.ascontiguousarray(_converted(rule, tensors)).tobytes()
            if len(data) != rule["bytes"]:
                raise SemanticError(f"unexpected size for {rule}")
            handle.seek(rule["offset"])
            handle.write(data)
        handle.truncate(recipe["weights_bytes"])
    return _file_sha256(target)


def load_recipe(settings):
    folder = files("gonlith").joinpath("models", settings["semantic"]["model"])
    return json.loads(folder.joinpath(RECIPE_FILE).read_text(encoding="utf-8")), folder


def download_bytes(settings):
    recipe, _ = load_recipe(settings)
    return sum(entry["size"] for entry in recipe["files"])


def _download(url, target, entry, timeout, advance):
    digest = hashlib.sha256()
    with urllib.request.urlopen(url, timeout=timeout) as response, target.open("wb") as handle:
        for block in iter(lambda: response.read(BLOCK_BYTES), b""):
            handle.write(block)
            digest.update(block)
            advance(len(block))
    if digest.hexdigest() != entry["sha256"]:
        raise SemanticError(f"checksum mismatch for {entry['path']}; nothing was installed")


def install_model(home, settings, progress=None):
    if semantic_installed(home, settings):
        return semantic_model_dir(home, settings)
    remove_model(home, settings)
    if semantic_model_dir(home, settings).exists():
        raise SemanticError("files of the previous model are still in use; close your AI apps and try again")
    recipe, assets = load_recipe(settings)
    target = semantic_model_dir(home, settings)
    partial = target.with_name(f"{target.name}.{os.getpid()}.partial")
    total, done = sum(entry["size"] for entry in recipe["files"]), 0

    def advance(count):
        nonlocal done
        done += count
        if progress is not None:
            progress(done, total)

    shutil.rmtree(partial, ignore_errors=True)
    try:
        for entry in recipe["files"]:
            path = partial / entry["path"]
            path.parent.mkdir(parents=True, exist_ok=True)
            url = settings["semantic"]["base_url"].format(id=recipe["id"], revision=recipe["revision"], path=entry["path"])
            _download(url, path, entry, settings["semantic"]["download_timeout_seconds"], advance)
        if build_weights(recipe, partial, partial / WEIGHTS_FILE) != recipe["weights_sha256"]:
            raise SemanticError("converted model does not match the expected checksum; nothing was installed")
        (partial / GRAPH_FILE).write_bytes(assets.joinpath(GRAPH_FILE).read_bytes())
        for name in {rule["file"] for rule in recipe["weights"] if "file" in rule}:
            (partial / name).unlink()
        semantic_removal_marker(home, settings).unlink(missing_ok=True)
        os.replace(partial, target)
    except OSError as error:
        raise SemanticError(f"could not install the semantic search model: {error}") from error
    finally:
        shutil.rmtree(partial, ignore_errors=True)
    return target


def backlog(home, settings, root):
    if not semantic_installed(home, settings):
        return False
    index = SemanticIndex(home, settings)
    try:
        return index.finished_root() != root
    finally:
        index.close()


def remove_model(home, settings):
    folder, marker = semantic_model_dir(home, settings), semantic_removal_marker(home, settings)
    database = Path(home) / settings["semantic"]["database_file"]
    if not folder.exists() and not database.exists():
        marker.unlink(missing_ok=True)
        return
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    shutil.rmtree(folder, ignore_errors=True)
    try:
        for suffix in ("", "-journal"):
            database.with_name(database.name + suffix).unlink(missing_ok=True)
    except FILE_BUSY_ERRORS:
        return
    if not folder.exists():
        marker.unlink(missing_ok=True)


class Encoder:
    def __init__(self, folder, recipe, settings):
        import onnxruntime
        from tokenizers import Tokenizer

        config = json.loads((folder / "config_sentence_transformers.json").read_text(encoding="utf-8"))
        self.tokenizer = Tokenizer.from_file(str(folder / "tokenizer.json"))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        self.query_prefix = self.tokenizer.token_to_id(config["query_prefix"])
        self.document_prefix = self.tokenizer.token_to_id(config["document_prefix"])
        self.query_length = config["query_length"]
        self.expansion = self.tokenizer.token_to_id(recipe["expansion_token"])
        self.skiplist = np.array([self.tokenizer.token_to_id(word) for word in config["skiplist_words"]])
        self.window_tokens = int(settings["semantic"]["window_tokens"])
        options = onnxruntime.SessionOptions()
        options.intra_op_num_threads = int(settings["semantic"]["threads"])
        options.enable_cpu_mem_arena = False
        self.session = onnxruntime.InferenceSession(str(folder / GRAPH_FILE), options, providers=["CPUExecutionProvider"])

    def encode_query(self, text):
        ids = self.tokenizer.encode(text).ids
        if len(ids) > self.query_length - 1:
            ids = ids[: self.query_length - 2] + ids[-1:]
        ids = [ids[0], self.query_prefix, *ids[1:]]
        padding = self.query_length - len(ids)
        feed = {
            "input_ids": np.array([ids + [self.expansion] * padding], dtype=np.int64),
            "attention_mask": np.array([[1] * len(ids) + [0] * padding], dtype=np.int64),
        }
        return self.session.run(None, feed)[0][0]

    def _windows(self, text):
        first, *body, last = self.tokenizer.encode(text).ids
        size = self.window_tokens - 3
        return [[first, self.document_prefix, *body[start : start + size], last] for start in range(0, max(len(body), 1), size)]

    def encode_documents(self, texts):
        pieces = [(owner, window) for owner, text in enumerate(texts) for window in self._windows(text)]
        encoded = [None] * len(pieces)
        batch = []
        for index in [*sorted(range(len(pieces)), key=lambda i: len(pieces[i][1])), None]:
            if batch and (index is None or len(pieces[index][1]) * (len(batch) + 1) > self.window_tokens):
                width = max(len(pieces[i][1]) for i in batch)
                ids = np.zeros((len(batch), width), dtype=np.int64)
                mask = np.zeros_like(ids)
                for row, i in enumerate(batch):
                    window = pieces[i][1]
                    ids[row, : len(window)] = window
                    mask[row, : len(window)] = 1
                output = self.session.run(None, {"input_ids": ids, "attention_mask": mask})[0]
                keep = (mask == 1) & ~np.isin(ids, self.skiplist)
                for row, i in enumerate(batch):
                    encoded[i] = output[row][keep[row]]
                batch = []
            if index is not None:
                batch.append(index)
        rows = [[] for _ in texts]
        for (owner, _), vectors in zip(pieces, encoded):
            rows[owner].append(vectors)
        return [np.concatenate(parts) for parts in rows]


def quantize(vectors):
    peak = np.abs(vectors).max(axis=1, keepdims=True)
    return np.round(vectors * (INT8_MAX / peak)).astype(np.int8)


class SemanticIndex:
    def __init__(self, home, settings):
        self.home = Path(home)
        self.settings = settings
        self.options = settings["semantic"]
        self.recipe, _ = load_recipe(settings)
        self._encoder = None
        self._unload_timer = None
        self._lock = threading.RLock()
        self._connection = None
        self._items = []
        self._cache = {}
        self._layout = None
        self._similarity = None

    def _database(self):
        if self._connection is None:
            connection = sqlite3.connect(
                self.home / self.options["database_file"],
                timeout=self.settings["storage"]["busy_timeout_seconds"],
                isolation_level=None,
                check_same_thread=False,
            )
            connection.execute("PRAGMA secure_delete = ON")
            connection.executescript(SCHEMA)
            row = connection.execute("SELECT value FROM meta WHERE key = 'weights'").fetchone()
            if row is None or row[0] != self.recipe["weights_sha256"]:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute("DELETE FROM vectors")
                connection.execute("INSERT OR REPLACE INTO meta VALUES ('weights', ?)", (self.recipe["weights_sha256"],))
                connection.execute("COMMIT")
            self._connection = connection
        return self._connection

    def close(self):
        with self._lock:
            self.unload()
            self._cache, self._layout = {}, None
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def unload(self):
        with self._lock:
            if self._unload_timer is not None:
                self._unload_timer.cancel()
                self._unload_timer = None
            self._encoder = None

    def _loaded_encoder(self):
        if self._encoder is None:
            self._encoder = Encoder(semantic_model_dir(self.home, self.settings), self.recipe, self.settings)
        if self._unload_timer is not None:
            self._unload_timer.cancel()
        self._unload_timer = threading.Timer(self.options["idle_unload_seconds"], self.unload)
        self._unload_timer.daemon = True
        self._unload_timer.start()
        return self._encoder

    def set_items(self, items):
        with self._lock:
            wanted = {item["key"] for item in items}
            self._items = items
            self._cache = {key: value for key, value in self._cache.items() if key in wanted}
            self._layout = None

    def _load_vectors(self):
        missing = {item["key"] for item in self._items} - self._cache.keys()
        if not missing:
            return
        database = self._database()
        for key in missing:
            row = database.execute("SELECT tokens, data FROM vectors WHERE text_hash = ?", (key,)).fetchone()
            if row is not None:
                self._cache[key] = np.frombuffer(row[1], dtype=np.int8).reshape(row[0], -1)
                self._layout = None

    def pending(self):
        with self._lock:
            return [item for item in self._items if item["key"] not in self._cache]

    def embed_pending(self, *, budget_seconds=None, keep_alive=None):
        with self._lock:
            self._load_vectors()
            queue = {item["key"]: item["text"] for item in self.pending()}
        started = time.monotonic()
        batch_chars = self.options["embed_batch_chars"]
        keys, done = list(queue), 0
        while keys:
            batch, size = [], 0
            while keys and (not batch or size + len(queue[keys[-1]]) <= batch_chars):
                batch.append(keys.pop())
                size += len(queue[batch[-1]])
            with self._lock:
                rows = [quantize(vectors) for vectors in self._loaded_encoder().encode_documents([queue[key] for key in batch])]
                database = self._database()
                database.execute("BEGIN IMMEDIATE")
                database.executemany(
                    "INSERT OR IGNORE INTO vectors(text_hash, tokens, data) VALUES (?, ?, ?)",
                    [(key, len(row), row.tobytes()) for key, row in zip(batch, rows)],
                )
                database.execute("COMMIT")
                self._cache.update(zip(batch, rows))
                self._layout = None
            done += len(batch)
            if keep_alive is not None:
                keep_alive()
            if budget_seconds is not None and time.monotonic() - started >= budget_seconds:
                break
        return done

    def finished_root(self):
        with self._lock:
            row = self._database().execute("SELECT value FROM meta WHERE key = 'finished_root'").fetchone()
            return row[0] if row else None

    def finish(self, root):
        self.prune()
        with self._lock:
            self._database().execute("INSERT OR REPLACE INTO meta VALUES ('finished_root', ?)", (root,))

    def progress(self):
        with self._lock:
            keys = {item["key"] for item in self._items}
            stored = {row[0] for row in self._database().execute("SELECT text_hash FROM vectors")}
            return {"indexed": len(keys & stored), "total": len(keys)}

    def prune(self):
        with self._lock:
            wanted = {item["key"] for item in self._items}
            database = self._database()
            stale = [row for row in database.execute("SELECT text_hash FROM vectors") if row[0] not in wanted]
            database.execute("BEGIN IMMEDIATE")
            database.executemany("DELETE FROM vectors WHERE text_hash = ?", stale)
            database.execute("COMMIT")

    def _matrix(self):
        if self._layout is None:
            ready = [item for item in self._items if item["key"] in self._cache]
            blocks, block, tokens = [], [], 0
            for item in ready:
                block.append(item)
                tokens += len(self._cache[item["key"]])
                if tokens >= self.options["scan_block_tokens"]:
                    blocks.append(block)
                    block, tokens = [], 0
            if block:
                blocks.append(block)
            self._layout = []
            for members in blocks:
                vectors = np.concatenate([self._cache[item["key"]] for item in members])
                lengths = np.array([len(self._cache[item["key"]]) for item in members])
                norms = np.linalg.norm(vectors.astype(np.float32), axis=1)
                self._layout.append((members, vectors, 1 / norms, np.concatenate([[0], np.cumsum(lengths)[:-1]])))
        return self._layout

    def similarity(self, positions):
        with self._lock:
            self._load_vectors()
            ready, tokens, skipped = [], 0, 0
            memories = [item for item in self._items if item.get("position") in positions and item["key"] in self._cache]
            for item in sorted(memories, key=lambda item: -item["position"]):
                size = len(self._cache[item["key"]])
                if tokens + size > self.settings["tidy"]["max_tokens"]:
                    skipped += 1
                    continue
                ready.append(item)
                tokens += size
            stamp = tuple((item["position"], item["key"]) for item in ready)
            if self._similarity is None or self._similarity[0] != stamp:
                self._similarity = (stamp, self._pairwise([self._cache[item["key"]] for item in ready]))
            return [item["position"] for item in ready], self._similarity[1], skipped

    def _pairwise(self, rows):
        if not rows:
            return np.empty((0, 0), dtype=np.float32)
        lengths = np.array([len(row) for row in rows])
        starts = np.concatenate([[0], np.cumsum(lengths)[:-1]])
        vectors = np.concatenate(rows).astype(np.float32)
        vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
        best = np.empty((len(vectors), len(rows)), dtype=np.float32)
        for start in range(0, len(vectors), self.options["scan_block_tokens"]):
            block = vectors[start : start + self.options["scan_block_tokens"]] @ vectors.T
            best[start : start + len(block)] = np.maximum.reduceat(block, starts, axis=1)
        directed = np.add.reduceat(best, starts, axis=0) / lengths[:, None]
        return (directed + directed.T) / 2

    def candidates(self, query, limit, accept):
        with self._lock:
            encoded = np.ascontiguousarray(self._loaded_encoder().encode_query(query).T, dtype=np.float32)
            found, layout = [], self._matrix()
            widest = max((len(vectors) for _, vectors, _, _ in layout), default=0)
            floats = np.empty((widest, encoded.shape[0]), dtype=np.float32)
            products = np.empty((widest, encoded.shape[1]), dtype=np.float32)
            for members, vectors, inverse_norms, starts in layout:
                size = len(vectors)
                np.copyto(floats[:size], vectors)
                similarity = np.dot(floats[:size], encoded, out=products[:size])
                similarity *= inverse_norms[:, None]
                scores = np.maximum.reduceat(similarity, starts, axis=0).mean(axis=1)
                found.extend((item, float(score)) for item, score in zip(members, scores) if accept(item))
        found.sort(key=lambda pair: -pair[1])
        return found[:limit]
