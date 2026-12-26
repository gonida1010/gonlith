# 단어 검색 결과가 질문과 얼마나 겹치는지로 "엉뚱한 기억만 나온 경우"를 가려낼 수 있는지, 함께 줄 최근 기억에 정답이 드는지 잰다 (docs/design.md §9)
import argparse
import json
import math
import random
import tempfile
from collections import Counter
from pathlib import Path

from gonlith.config import default_settings
from gonlith.server import _render_other_memories
from gonlith.service import MemoryService
from gonlith.tokens import tokenizer

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def coverage(query_tokens, content_tokens, weights):
    total = sum(weights[token] for token in query_tokens)
    return sum(weights[token] for token in query_tokens if token in content_tokens) / total if total else 0.0


def outcomes(dataset, sizes, repeats, seed):
    settings = default_settings()
    tokenize = tokenizer(settings["search"]["tokenizer"])
    memories = {m["id"]: m["content"] for m in dataset["memories"]}
    rng = random.Random(seed)
    for size in sizes:
        for _ in range(repeats if size < len(memories) else 1):
            order = rng.sample(sorted(memories), min(size, len(memories)))
            tokens = {i: set(tokenize(memories[i])) for i in order}
            df = Counter(token for item in tokens.values() for token in item)
            with tempfile.TemporaryDirectory() as home:
                service = MemoryService(home, settings, session="measure")
                ids = {
                    service.remember(memories[i], category="fact", space="personal", source="conversation", client="eval", writer="human")["id"]: i
                    for i in order
                }
                for query in dataset["queries"]:
                    relevant = {i for i in query["relevant"] if i in tokens}
                    if query["relevant"] and not relevant:
                        continue
                    outcome = service.search(query["q"], limit=settings["search"]["default_limit"])
                    found = [ids[r["id"]] for r in outcome["results"]]
                    others, listing = [], ""
                    if outcome["weak_match"]:
                        nearby = service.no_match_memories(outcome["spaces"], skip={r["id"] for r in outcome["results"]})
                        others, listing = _render_other_memories(nearby, settings["search"]["no_match_max_chars"], settings["text"])
                    words = set(tokenize(query["q"]))
                    flat = dict.fromkeys(words, 1.0)
                    idf = {t: math.log(1 + (len(order) - df[t] + 0.5) / (df[t] + 0.5)) for t in words}
                    yield {
                        "size": size,
                        "split": query.get("split", "all"),
                        "answerable": bool(relevant),
                        "kind": "none" if not found else "hit" if relevant & set(found) else "unrelated",
                        "shown": bool(relevant & {*found, *(ids[m["id"]] for m in others)}),
                        "listing": len(listing),
                        "count": max((coverage(words, tokens[i], flat) for i in found), default=0.0),
                        "idf": max((coverage(words, tokens[i], idf) for i in found), default=0.0),
                    }
                service.close()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--sizes", type=int, nargs="+", default=[20, 50, 100])
    parser.add_argument("--repeats", type=int, default=3)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--thresholds", type=float, nargs="+", default=[0.2, 0.3, 0.4, 0.5, 0.6, 0.7, 0.8, 1.01])
    parser.add_argument("--datasets", nargs="+", default=["memory_semantic_ko_en_v1", "memory_retrieval_ko_en_v1"])
    parser.add_argument("--signals", action="store_true")
    args = parser.parse_args()
    for name in args.datasets:
        dataset = json.loads((PROJECT_ROOT / "eval" / f"{name}.json").read_text(encoding="utf-8"))
        rows = list(outcomes(dataset, args.sizes, args.repeats, args.seed))
        for split in sorted({row["split"] for row in rows}):
            for size in args.sizes:
                part = [r for r in rows if r["split"] == split and r["size"] == size and r["answerable"]]
                kinds = Counter(r["kind"] for r in part)
                print(f"\n{name} split={split} store={size} answerable={len(part)} {dict(kinds)}")
                if not part:
                    continue
                print(
                    f"  answer visible to the AI: results only {kinds['hit'] / len(part):.0%}, with other memories "
                    f"{sum(r['shown'] for r in part) / len(part):.0%}; list added to {sum(r['listing'] > 0 for r in part) / len(part):.0%} "
                    f"of queries, mean {sum(r['listing'] for r in part) / max(1, sum(r['listing'] > 0 for r in part)):.0f} chars"
                )
                for signal in ("count", "idf") if args.signals else ():
                    cells = []
                    for threshold in args.thresholds:
                        share = {
                            kind: sum(r[signal] < threshold for r in part if r["kind"] == kind) / kinds[kind]
                            for kind in ("unrelated", "hit")
                            if kinds[kind]
                        }
                        cells.append(f"<{threshold:g}: " + "/".join(f"{share.get(k, float('nan')):.0%}" for k in ("unrelated", "hit")))
                    print(f"  {signal:<5} flagged unrelated/hit  " + "  ".join(cells))


if __name__ == "__main__":
    main()
