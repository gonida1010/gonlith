# 어휘 검색(2-gram·kiwi·혼합·FTS5 기준선)과 임베딩·RRF 결합·리랭커를 평가셋으로 비교해 Recall@k·MRR·nDCG·지연·색인 시간을 잰다 (docs/design.md §9, §17)
import argparse
import hashlib
import json
import math
import platform
import re
import sqlite3
import statistics
import sys
import time
import tomllib
from collections import defaultdict
from pathlib import Path

from gonlith.index import SearchIndex
from gonlith.tokens import normalize

WORD = re.compile(r"[^\W_]+", re.UNICODE)
PROJECT_ROOT = Path(__file__).resolve().parent.parent
MODEL_REGISTRY = PROJECT_ROOT / "eval" / "models.toml"


def gonlith_method(name):
    def build(memories):
        connection = sqlite3.connect(":memory:", isolation_level=None)
        index = SearchIndex(connection, name)
        state = {position: {"space": item["space"]} for position, item in enumerate(memories)}
        started = time.perf_counter()
        index.rebuild(state, lambda position: memories[position]["content"], "eval")
        build_seconds = time.perf_counter() - started
        spaces = sorted({item["space"] for item in memories})
        return (lambda query, k: index.candidates(query, spaces, k)), build_seconds

    return build


def fts_baseline(tokenizer, min_chars):
    def build(memories):
        connection = sqlite3.connect(":memory:", isolation_level=None)
        connection.execute(f"CREATE VIRTUAL TABLE t USING fts5(body, tokenize = '{tokenizer}')")
        started = time.perf_counter()
        connection.executemany("INSERT INTO t(rowid, body) VALUES (?, ?)", [(i, m["content"]) for i, m in enumerate(memories)])
        build_seconds = time.perf_counter() - started

        def search(query, k):
            words = [w for w in WORD.findall(normalize(query)) if len(w) >= min_chars]
            if not words:
                return []
            expression = " OR ".join('"' + w.replace('"', '""') + '"' for w in words)
            rows = connection.execute("SELECT rowid, -bm25(t) FROM t WHERE t MATCH ? ORDER BY bm25(t) LIMIT ?", (expression, k))
            return list(rows)

        return search, build_seconds

    return build


METHODS = {
    "bigram": gonlith_method("bigram"),
    "kiwi": gonlith_method("kiwi"),
    "hybrid": gonlith_method("hybrid"),
    "fts5_trigram": fts_baseline("trigram", 3),
    "fts5_unicode61_words": fts_baseline("unicode61", 1),
}


class Model2VecEmbedder:
    def __init__(self, path, spec, args):
        from model2vec import StaticModel

        self.model = StaticModel.from_pretrained(str(path))

    def encode(self, texts):
        import numpy as np

        vectors = np.asarray(self.model.encode(list(texts), max_length=None), dtype=np.float32)
        return vectors / np.maximum(np.linalg.norm(vectors, axis=1, keepdims=True), np.finfo(np.float32).tiny)


class OnnxEmbedder:
    def __init__(self, path, spec, args):
        import onnxruntime
        from tokenizers import Tokenizer

        self.tokenizer = Tokenizer.from_file(str(path / "tokenizer.json"))
        self.tokenizer.no_truncation()
        self.tokenizer.no_padding()
        self.session = onnxruntime.InferenceSession(str(path / spec["model_file"]), providers=["CPUExecutionProvider"])
        self.inputs = {item.name: item for item in self.session.get_inputs()}
        self.outputs = [item.name for item in self.session.get_outputs()]
        self.pooling = spec["pooling"]
        self.batch_tokens = args.batch_tokens

    def _run(self, encodings):
        import numpy as np

        width = max(len(ids) for ids in encodings)
        ids = np.zeros((len(encodings), width), dtype=np.int64)
        mask = np.zeros_like(ids)
        for row, tokens in enumerate(encodings):
            ids[row, : len(tokens)] = tokens
            mask[row, : len(tokens)] = 1
        feed = {"input_ids": ids, "attention_mask": mask}
        if "position_ids" in self.inputs:
            feed["position_ids"] = np.broadcast_to(np.arange(width, dtype=np.int64), ids.shape)
        if "token_type_ids" in self.inputs:
            feed["token_type_ids"] = np.zeros_like(ids)
        for name, item in self.inputs.items():
            if name.startswith("past_key_values"):
                shape = [len(encodings), item.shape[1], 0, item.shape[3]]
                feed[name] = np.zeros(shape, dtype=np.float16 if "float16" in item.type else np.float32)
            elif name.endswith("_features"):
                feed[name] = np.zeros([0, *item.shape[1:]], dtype=np.float32)
        if self.pooling == "sentence_embedding":
            vectors = self.session.run(["sentence_embedding"], feed)[0]
        else:
            hidden = self.session.run([self.outputs[0]], feed)[0]
            vectors = hidden[:, 0] if self.pooling == "cls" else hidden[np.arange(len(encodings)), mask.sum(axis=1) - 1]
        vectors = vectors.astype(np.float32)
        return vectors / np.linalg.norm(vectors, axis=1, keepdims=True)

    def encode(self, texts):
        import numpy as np

        encodings = [item.ids for item in self.tokenizer.encode_batch(list(texts))]
        order = sorted(range(len(encodings)), key=lambda index: len(encodings[index]))
        rows, batch = [None] * len(encodings), []
        for index in order + [None]:
            full = batch and (index is None or len(encodings[index]) * (len(batch) + 1) > self.batch_tokens)
            if full:
                for position, vector in zip(batch, self._run([encodings[i] for i in batch])):
                    rows[position] = vector
                batch = []
            if index is not None:
                batch.append(index)
        return np.stack(rows)


class GonlithLateInteraction:
    def __init__(self, path, spec, args):
        from gonlith.config import load_settings
        from gonlith.semantic import Encoder, install_model, load_recipe

        cache = PROJECT_ROOT / tomllib.loads(MODEL_REGISTRY.read_text(encoding="utf-8"))["cache_dir"]
        settings = load_settings(cache / "installed")
        settings["semantic"]["base_url"] = cache.as_uri() + "/{id}/{revision}/{path}"
        folder = install_model(cache / "installed", settings)
        self.encoder = Encoder(folder, load_recipe(settings)[0], settings)
        self.encode_query = self.encoder.encode_query
        self.encode_documents = self.encoder.encode_documents


class PylateLateInteraction:
    def __init__(self, path, spec, args):
        from pylate import models

        self.model = models.ColBERT(model_name_or_path=str(path), device=args.device)
        self.batch_size = args.batch_size

    def encode_query(self, text):
        return self.model.encode([text], is_query=True, show_progress_bar=False)[0]

    def encode_documents(self, texts):
        return self.model.encode(list(texts), batch_size=self.batch_size, is_query=False, show_progress_bar=False)


class SentenceTransformerEmbedder:
    def __init__(self, path, spec, args):
        from sentence_transformers import SentenceTransformer

        self.model = SentenceTransformer(str(path), device=args.device)
        self.batch_size = args.batch_size

    def encode(self, texts):
        return self.model.encode(list(texts), batch_size=self.batch_size, normalize_embeddings=True, prompt="").astype("float32")


EMBEDDERS = {"model2vec": Model2VecEmbedder, "onnx": OnnxEmbedder, "sentence_transformers": SentenceTransformerEmbedder}
LATE_INTERACTION = {"gonlith": GonlithLateInteraction, "pylate": PylateLateInteraction}


def model_specs():
    registry = tomllib.loads(MODEL_REGISTRY.read_text(encoding="utf-8"))
    cache = PROJECT_ROOT / registry["cache_dir"]
    return {spec["name"]: dict(spec, path=cache / spec["id"] / spec["revision"]) for spec in registry["model"]}


def corpus_cache(spec, dataset, suffix):
    digest = hashlib.sha256("\0".join(m["content"] for m in dataset["memories"]).encode("utf-8")).hexdigest()
    folder = PROJECT_ROOT / tomllib.loads(MODEL_REGISTRY.read_text(encoding="utf-8"))["cache_dir"] / "vectors"
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{spec['name']}-{spec['revision']}-{digest}{suffix}"


def dense_method(spec, dataset, args):
    import numpy as np

    started = time.perf_counter()
    model = EMBEDDERS[spec["backend"]](spec["path"], spec, args)
    load_seconds = time.perf_counter() - started
    cached = corpus_cache(spec, dataset, ".npz")
    if cached.exists():
        stored = np.load(cached)
        vectors, build_seconds = stored["vectors"], float(stored["seconds"])
    else:
        started = time.perf_counter()
        vectors = model.encode([spec["document_prefix"] + m["content"] for m in dataset["memories"]])
        build_seconds = time.perf_counter() - started
        np.savez(cached, vectors=vectors, seconds=build_seconds)

    def search(query, k):
        scores = vectors @ model.encode([spec["query_prefix"] + query])[0]
        top = np.argsort(-scores, kind="stable")[:k]
        return [(int(position), float(scores[position])) for position in top]

    return search, build_seconds, {"load_ms": round(load_seconds * 1000, 1), "dimensions": int(vectors.shape[1])}


def late_interaction_method(spec, dataset, args):
    import torch

    started = time.perf_counter()
    model = LATE_INTERACTION[spec["backend"]](spec["path"], spec, args)
    load_seconds = time.perf_counter() - started
    cached = corpus_cache(spec, dataset, ".pt")
    if cached.exists():
        stored = torch.load(cached, weights_only=True)
    else:
        started = time.perf_counter()
        rows = model.encode_documents([m["content"] for m in dataset["memories"]])
        tokens = torch.cat([torch.as_tensor(row, dtype=torch.float32) for row in rows])
        owners = torch.repeat_interleave(torch.arange(len(rows)), torch.tensor([len(row) for row in rows]))
        stored = {"tokens": tokens, "owners": owners, "seconds": time.perf_counter() - started}
        torch.save(stored, cached)
    tokens, owners = stored["tokens"], stored["owners"]
    size = len(dataset["memories"])

    def search(query, k):
        encoded = torch.as_tensor(model.encode_query(query), dtype=torch.float32)
        similarity = tokens @ encoded.T
        best = torch.full((size, encoded.shape[0]), -torch.inf)
        best.scatter_reduce_(0, owners[:, None].expand_as(similarity), similarity, reduce="amax")
        values, positions = (best.sum(dim=1) / encoded.shape[0]).topk(min(k, size))
        return list(zip(positions.tolist(), values.tolist()))

    return search, stored["seconds"], {"load_ms": round(load_seconds * 1000, 1), "token_vectors": len(tokens)}


def fuse(rankings, rrf_k, weights):
    scores = defaultdict(float)
    for ranking, weight in zip(rankings, weights):
        for rank, (position, _) in enumerate(ranking, start=1):
            scores[position] += weight / (rrf_k + rank)
    return sorted(scores.items(), key=lambda item: (-item[1], item[0]))


def separate_stores(memories, build):
    positions = defaultdict(list)
    for position, memory in enumerate(memories):
        positions[memory["space"]].append(position)
    built = {space: build([memories[position] for position in own]) for space, own in positions.items()}

    def search(query, k, space):
        return [(positions[space][local], value) for local, value in built[space][0](query, k)]

    return search, sum(seconds for _, seconds in built.values())


def only_in_space(memories, search):
    def filtered(query, k, space):
        return [hit for hit in search(query, len(memories)) if memories[hit[0]]["space"] == space][:k]

    return filtered


def run_queries(dataset, search, depth):
    rankings, latencies = [], []
    for query in dataset["queries"]:
        scope = (query["space"],) if "space" in query else ()
        started = time.perf_counter()
        rankings.append(search(query["q"], depth, *scope))
        latencies.append(time.perf_counter() - started)
    return rankings, latencies


def rerank(spec, dataset, rankings, depth, args):
    from sentence_transformers import CrossEncoder

    model = CrossEncoder(str(spec["path"]), device=args.device)
    contents = [m["content"] for m in dataset["memories"]]
    reranked, latencies = [], []
    for query, ranking in zip(dataset["queries"], rankings):
        head = [position for position, _ in ranking[:depth]]
        started = time.perf_counter()
        scores = model.predict([(query["q"], contents[p]) for p in head], batch_size=args.batch_size, show_progress_bar=False) if head else []
        latencies.append(time.perf_counter() - started)
        order = sorted(zip(head, map(float, scores)), key=lambda item: -item[1])
        reranked.append(order + ranking[depth:])
    return reranked, latencies


def score(dataset, method, rankings, latencies, build_seconds, ks, extra=None):
    position_of = {item["id"]: position for position, item in enumerate(dataset["memories"])}
    per_query, unanswerable = [], []
    for query, ranking in zip(dataset["queries"], rankings):
        ranked = [position for position, _ in ranking]
        relevant = {position_of[r] for r in query["relevant"]}
        if not relevant:
            unanswerable.append(ranking[0][1] if ranking else None)
            continue
        first_hit = next((rank for rank, position in enumerate(ranked, start=1) if position in relevant), None)
        gain = sum(1 / math.log2(rank + 1) for rank, position in enumerate(ranked[:10], start=1) if position in relevant)
        ideal = sum(1 / math.log2(rank + 1) for rank in range(1, min(len(relevant), 10) + 1))
        per_query.append(
            {
                "type": query["type"],
                "recall": {k: len(relevant & set(ranked[:k])) / len(relevant) for k in ks},
                "rr": 1 / first_hit if first_hit else 0.0,
                "ndcg": gain / ideal,
            }
        )
    by_type, first_by_type = defaultdict(list), defaultdict(list)
    for row in per_query:
        by_type[row["type"]].append(row["recall"][5 if 5 in ks else max(ks)])
        first_by_type[row["type"]].append(row["rr"] == 1.0)
    report = {
        "method": method,
        "recall": {f"@{k}": round(statistics.mean(r["recall"][k] for r in per_query), 4) for k in ks},
        "mrr": round(statistics.mean(r["rr"] for r in per_query), 4),
        "ndcg@10": round(statistics.mean(r["ndcg"] for r in per_query), 4),
        "recall_at5_by_type": {t: round(statistics.mean(v), 4) for t, v in sorted(by_type.items())},
        "first_result_correct_by_type": {t: round(statistics.mean(v), 4) for t, v in sorted(first_by_type.items())},
        "index_build_ms": round(build_seconds * 1000, 2),
        "query_p50_ms": round(statistics.median(latencies) * 1000, 3),
        "query_max_ms": round(max(latencies) * 1000, 3),
    }
    if unanswerable:
        report["no_answer_returned"] = round(sum(item is not None for item in unanswerable) / len(unanswerable), 4)
    return dict(report, **(extra or {}))


def evaluate_all(dataset, args):
    specs = model_specs()
    depth = args.depth
    results, saved = [], {}
    scoped = any("space" in query for query in dataset["queries"])

    def record(name, rankings, latencies, build_seconds, extra=None):
        results.append(score(dataset, name, rankings, latencies, build_seconds, args.ks, extra))
        saved[name] = rankings
        print(json.dumps(results[-1], ensure_ascii=False), file=sys.stderr, flush=True)

    for method in args.methods:
        build = METHODS[method]
        search, build_seconds = separate_stores(dataset["memories"], build) if scoped else build(dataset["memories"])
        rankings, latencies = run_queries(dataset, search, depth)
        record(method, rankings, latencies, build_seconds)
    for name in args.embedders:
        spec = specs[name]
        build = late_interaction_method if spec["role"] == "late_interaction" else dense_method
        search, build_seconds, extra = build(spec, dataset, args)
        if scoped:
            search = only_in_space(dataset["memories"], search)
        rankings, latencies = run_queries(dataset, search, depth)
        record(name, rankings, latencies, build_seconds, extra)
        for method in args.methods:
            fused = [fuse(pair, args.rrf_k, (1.0, 1.0)) for pair in zip(saved[method], rankings)]
            record(f"{method}+{name}", fused, latencies, build_seconds)
    for name in args.rerankers:
        for first_stage in args.rerank_from:
            rankings, latencies = rerank(specs[name], dataset, saved[first_stage], args.rerank_depth, args)
            record(f"{first_stage}>{name}", rankings, latencies, 0.0)
    if args.rankings:
        args.rankings.write_text(json.dumps({"dataset": dataset["version"], "rankings": saved}), encoding="utf-8")
    return results


def _jsonl(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def load_beir(root, split):
    corpus = _jsonl(root / "corpus.jsonl")
    queries = {row["_id"]: row["text"] for row in _jsonl(root / "queries.jsonl")}
    relevant = defaultdict(list)
    for row in _jsonl(root / "qrels" / f"{split}.jsonl"):
        if row["score"] > 0:
            relevant[row["query-id"]].append(row["corpus-id"])
    return {
        "version": f"beir:{root.parent.name}@{root.name}:{split}",
        "memories": [{"id": doc["_id"], "space": "eval", "content": doc["text"]} for doc in corpus],
        "queries": [{"q": queries[qid], "relevant": ids, "type": "beir"} for qid, ids in relevant.items() if qid in queries],
    }


def load_belebele(path):
    rows = _jsonl(path)
    passages = {}
    for row in rows:
        passages.setdefault(row["flores_passage"], f"p{len(passages)}")
    return {
        "version": f"belebele:{path.name}",
        "memories": [{"id": pid, "space": "eval", "content": text} for text, pid in passages.items()],
        "queries": [{"q": row["question"], "relevant": [passages[row["flores_passage"]]], "type": "belebele"} for row in rows],
    }


def load_longmemeval(path):
    turns, queries = {}, []
    for row in _jsonl(path):
        relevant = []
        for session in row["haystack_sessions"]:
            for turn in session:
                if turn["role"] != "user":
                    continue
                key = turns.setdefault(turn["content"], f"t{len(turns)}")
                if turn.get("has_answer") and key not in relevant:
                    relevant.append(key)
        if relevant and not row["question_id"].endswith("_abs"):
            queries.append({"q": row["question"], "relevant": relevant, "type": row["question_type"]})
    return {
        "version": f"longmemeval-ko-user-turns:{path.name}",
        "memories": [{"id": key, "space": "eval", "content": text} for text, key in turns.items()],
        "queries": queries,
    }


def load_dataset(path, kind, split):
    if kind == "longmemeval":
        return load_longmemeval(path)
    if kind == "beir":
        return load_beir(path, split)
    if kind == "belebele":
        return load_belebele(path)
    return json.loads(path.read_text(encoding="utf-8"))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dataset", type=Path, required=True)
    parser.add_argument("--format", choices=("gonlith", "beir", "belebele", "longmemeval"), required=True)
    parser.add_argument("--split", help="qrels split for beir datasets")
    parser.add_argument("--methods", nargs="+", choices=sorted(METHODS), required=True)
    parser.add_argument("--ks", type=int, nargs="+", required=True)
    parser.add_argument("--embedders", nargs="*", default=[], help="embedding model names from eval/models.toml")
    parser.add_argument("--rerankers", nargs="*", default=[], help="reranker model names from eval/models.toml")
    parser.add_argument("--rerank-from", nargs="*", default=[], help="methods whose top results are reranked")
    parser.add_argument("--rerank-depth", type=int, default=30)
    parser.add_argument("--depth", type=int, default=100, help="results kept per method before fusion (search.max_limit)")
    parser.add_argument("--rrf-k", type=int, default=60, help="RRF constant (Cormack et al., SIGIR 2009)")
    parser.add_argument("--device", default="mps")
    parser.add_argument("--batch-size", type=int, default=32)
    parser.add_argument("--batch-tokens", type=int, default=8192)
    parser.add_argument("--rankings", type=Path, help="write per-query rankings for later analysis")
    args = parser.parse_args()
    dataset = load_dataset(args.dataset, args.format, args.split)
    report = {
        "dataset": dataset["version"],
        "memories": len(dataset["memories"]),
        "queries": len(dataset["queries"]),
        "environment": {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version, "platform": platform.platform()},
        "results": evaluate_all(dataset, args),
    }
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main()
