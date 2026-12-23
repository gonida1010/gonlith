# 기억에 AI가 붙인 꼬리표(짧은 낱말 / 나중에 물을 때 쓸 말)가 단어·의미 검색을 얼마나 돕는지 재는 스크립트 (docs/design.md §9)
import argparse
import json
import random
import sqlite3
import sys
import time
import tomllib
import urllib.request
from collections import defaultdict
from pathlib import Path

import numpy as np

from gonlith.index import SearchIndex

TEXTS = {"type": "array", "items": {"type": "string"}}
SCHEMA = {
    "type": "object",
    "properties": {
        "notes": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {"id": {"type": "integer"}, "tags": TEXTS, "ask": TEXTS},
                "required": ["id", "tags", "ask"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["notes"],
    "additionalProperties": False,
}


def label(config, model, contents):
    notes = json.dumps([{"id": number, "note": text} for number, text in enumerate(contents, 1)], ensure_ascii=False, indent=1)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": config["prompt"].format(notes=notes)}],
        "temperature": config["temperature"],
        "max_tokens": config["max_tokens"],
        "reasoning_effort": config["reasoning_effort"],
        "response_format": {"type": "json_schema", "json_schema": {"name": "labels", "strict": True, "schema": SCHEMA}},
    }
    request = urllib.request.Request(config["endpoint"], json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=config["timeout_seconds"]) as response:
        reply = json.loads(json.load(response)["choices"][0]["message"]["content"])
    found = {item["id"]: item for item in reply["notes"]}
    return [{kind: [w.strip() for w in found.get(n, {}).get(kind, []) if w.strip()][:6] for kind in ("tags", "ask")} for n in range(1, len(contents) + 1)]


def write_labels(config, model, stores, path):
    done = {json.loads(line)["space"] for line in path.read_text().splitlines()} if path.exists() else set()
    started = time.perf_counter()
    with path.open("a") as output:
        for space, memories in stores.items():
            if space in done:
                continue
            for attempt in range(1, config["attempts"] + 1):
                try:
                    labels = label(config, model, [memory["content"] for memory in memories])
                    break
                except (ValueError, KeyError) as error:
                    print(f"{space} attempt {attempt}: {error}", file=sys.stderr, flush=True)
                    labels = [{"tags": [], "ask": []} for _ in memories]
            output.write(json.dumps({"space": space, "labels": labels}, ensure_ascii=False) + "\n")
            output.flush()
    print(f"{model}: {len(stores)} stores in {time.perf_counter() - started:.0f}s", flush=True)


def keyword_first(stores, queries, extra):
    ranks = {}
    for space, memories in stores.items():
        index = SearchIndex(sqlite3.connect(":memory:", isolation_level=None), "bigram")
        index.rebuild({i: {"space": space, "tags": extra[m["id"]]} for i, m in enumerate(memories)}, lambda i: memories[i]["content"], "eval")
        for number, query in queries[space]:
            ranks[number] = [memories[i]["id"] for i, _ in index.candidates(query["q"], [space], len(memories))]
    return ranks


def meaning_first(encoder, stores, queries, extra, encoded):
    ranks = {}
    for space, memories in stores.items():
        rows = encoder.encode_documents([" ".join([m["content"], *extra[m["id"]]]) for m in memories])
        for number, query in queries[space]:
            if number not in encoded:
                encoded[number] = encoder.encode_query(query["q"]).astype(np.float32)
            scores = [float((row.astype(np.float32) @ encoded[number].T).max(axis=0).sum()) for row in rows]
            ranks[number] = [memories[i]["id"] for i in np.argsort(-np.array(scores), kind="stable")]
    return ranks


def summary(ranks, flat):
    result = {}
    for kind in ("natural", "paraphrase"):
        chosen = [number for number, query in flat.items() if query["type"] == kind]
        first = [bool(ranks[n]) and ranks[n][0] in flat[n]["relevant"] for n in chosen]
        five = [len(set(ranks[n][:5]) & set(flat[n]["relevant"])) / len(flat[n]["relevant"]) for n in chosen]
        result[kind] = (round(float(np.mean(first)), 3), round(float(np.mean(five)), 3))
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("eval/memory_labels.toml"))
    parser.add_argument("--dataset", type=Path, default=Path("eval/memory_persona_ko_v1.json"))
    parser.add_argument("--people", type=int, default=100)
    parser.add_argument("--labels", type=Path, required=True, help="folder for one label file per model")
    parser.add_argument("--model", help="write labels with this model")
    parser.add_argument("--home", type=Path, help="score every label file with keyword search and this data folder's semantic model")
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text())
    data = json.loads(args.dataset.read_text())
    everyone = defaultdict(list)
    for memory in data["memories"]:
        everyone[memory["space"]].append(memory)
    spaces = random.Random(config["seed"]).sample(sorted(everyone), args.people)
    stores = {space: everyone[space] for space in spaces}
    args.labels.mkdir(parents=True, exist_ok=True)
    if args.model:
        write_labels(config, args.model, stores, args.labels / f"{args.model.replace(':', '-')}.jsonl")
        return
    from gonlith.config import load_settings, semantic_model_dir
    from gonlith.semantic import Encoder, load_recipe

    settings = load_settings(args.home)
    encoder = Encoder(semantic_model_dir(args.home, settings), load_recipe(settings)[0], settings)
    flat = {number: query for number, query in enumerate(data["queries"]) if query["space"] in stores}
    queries = defaultdict(list)
    for number, query in flat.items():
        queries[query["space"]].append((number, query))
    conditions = {"no labels": {m["id"]: [] for memories in stores.values() for m in memories}}
    for path in sorted(args.labels.glob("*.jsonl")):
        rows = {row["space"]: row["labels"] for row in map(json.loads, path.read_text().splitlines())}
        for kind in ("tags", "ask"):
            conditions[f"{path.stem} {kind}"] = {m["id"]: item[kind] for space, memories in stores.items() for m, item in zip(memories, rows[space])}
    encoded = {}
    print(f"{len(stores)} people, {len(flat)} questions; (first result correct, recall@5)")
    for name, extra in conditions.items():
        empty = sum(not words for words in extra.values())
        print(f"{name:32} keyword {summary(keyword_first(stores, queries, extra), flat)} | meaning {summary(meaning_first(encoder, stores, queries, extra, encoded), flat)} | empty {empty}", flush=True)


if __name__ == "__main__":
    main()
