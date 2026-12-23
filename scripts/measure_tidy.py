# 정리 제안의 "비슷한 기억" 짝을 단어 겹침과 의미 벡터로 얼마나 찾고 얼마나 귀찮게 하는지 재는 스크립트 (docs/design.md §10.1)
import argparse
import itertools
import json
import sys
from pathlib import Path

import numpy as np

from gonlith.config import load_settings
from gonlith.tokens import bigram_tokens


def lexical(a, b):
    left, right = set(bigram_tokens(a)), set(bigram_tokens(b))
    return len(left & right) / len(left | right) if left | right else 0.0


def meaning_scorer(home, texts):
    from gonlith.semantic import Encoder, load_recipe
    from gonlith.config import semantic_model_dir

    settings = load_settings(home)
    recipe, _ = load_recipe(settings)
    encoder = Encoder(semantic_model_dir(home, settings), recipe, settings)
    unique = sorted(set(texts))
    vectors = {}
    for start in range(0, len(unique), 64):
        part = unique[start : start + 64]
        for text, rows in zip(part, encoder.encode_documents(part)):
            vectors[text] = rows / np.linalg.norm(rows, axis=1, keepdims=True)

    def score(a, b):
        similarity = vectors[a] @ vectors[b].T
        return float((similarity.max(axis=1).mean() + similarity.max(axis=0).mean()) / 2)

    return score


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--pairs", type=Path, default=Path("eval/tidy_pairs_ko_v1.json"))
    parser.add_argument("--english", type=Path, help="memory-contradiction-pairs-hard jsonl")
    parser.add_argument("--stores", type=Path, help="jsonl with one person's distinct memories per line")
    parser.add_argument("--home", type=Path, help="data folder with an installed semantic model")
    parser.add_argument("--burdens", type=float, nargs="*", default=[0.2, 0.5, 1.0, 2.0])
    args = parser.parse_args()
    pairs = json.loads(args.pairs.read_text())["pairs"]
    english = [json.loads(line) for line in args.english.read_text().splitlines()] if args.english else []
    stores = [json.loads(line)["memories"] for line in args.stores.read_text().splitlines()] if args.stores else []
    texts = [p[side] for p in pairs for side in "ab"]
    texts += [p[side]["text"] for p in english for side in "ab"] + [text for store in stores for text in store]
    scorers = {"words": lexical}
    if args.home:
        scorers["meaning"] = meaning_scorer(args.home, texts)
    report = {"pairs": len(pairs), "stores": len(stores), "memories in stores": sum(map(len, stores))}
    for name, score in scorers.items():
        scored = [(p["label"], p["group"], score(p["a"], p["b"])) for p in pairs]
        noise = sorted((score(a, b) for store in stores for a, b in itertools.combinations(store, 2)), reverse=True)
        foreign = [(p["type"] or p["label"], score(p["a"]["text"], p["b"]["text"])) for p in english]
        result = {}
        for burden in args.burdens:
            index = int(burden * len(stores))
            threshold = noise[index] if index < len(noise) else 0.0
            result[f"{burden} false alarms per store"] = {
                "threshold": round(threshold, 3),
                **{label: round(float(np.mean([s > threshold for l, _, s in scored if l == label])), 3) for label in ("duplicate", "conflict", "compatible")},
                "by group": {
                    group: round(float(np.mean([s > threshold for l, g, s in scored if g == group and l != "compatible"])), 3)
                    for group in sorted({g for _, g, _ in scored})
                },
                "english": {kind: round(float(np.mean([s > threshold for k, s in foreign if k == kind])), 3) for kind in sorted({k for k, _ in foreign})},
            }
        report[name] = result
    json.dump(report, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
