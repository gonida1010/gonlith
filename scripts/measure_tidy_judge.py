# 로컬 AI(OpenAI 호환 주소)가 비슷한 기억 짝을 합칠지·바꿀지·둘 다 둘지 얼마나 맞게 고르는지 재는 스크립트 (docs/design.md §10.2)
import argparse
import json
import random
import sys
import time
import tomllib
import urllib.request
from collections import Counter
from pathlib import Path

RELATIONS = ("same", "conflict", "both")
EXPECTED = {"duplicate": "same", "conflict": "conflict", "compatible": "both", "contradiction": "conflict", "update": "conflict", "merely_related": "both", "compatible_detail": "both"}
SCHEMA = {
    "type": "object",
    "properties": {"relation": {"type": "string", "enum": list(RELATIONS)}},
    "required": ["relation"],
    "additionalProperties": False,
}


def ask(config, model, first, second):
    notes = json.dumps({"note_1": first, "note_2": second}, ensure_ascii=False, indent=1)
    body = {
        "model": model,
        "messages": [{"role": "user", "content": config["prompt"].format(notes=notes)}],
        "temperature": config["temperature"],
        "max_tokens": config["max_tokens"],
        "reasoning_effort": config["reasoning_effort"],
        "response_format": {"type": "json_schema", "json_schema": {"name": "relation", "strict": True, "schema": SCHEMA}},
    }
    request = urllib.request.Request(config["endpoint"], json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=config["timeout_seconds"]) as response:
        reply = json.load(response)["choices"][0]["message"]["content"]
    try:
        relation = json.loads(reply)["relation"]
    except (ValueError, KeyError, TypeError):
        return "invalid"
    return relation if relation in RELATIONS else "invalid"


def summarize(rows):
    def share(selected, condition):
        return round(sum(map(condition, selected)) / len(selected), 3) if selected else None

    agreed = [row for row in rows if row["forward"] == row["backward"] and row["forward"] != "invalid"]
    apart = [row for row in rows if row["expected"] == "both"]
    return {
        "pairs": len(rows),
        "invalid replies": sum(row[side] == "invalid" for row in rows for side in ("forward", "backward")),
        "correct, one order": share(rows, lambda row: row["forward"] == row["expected"]),
        "same answer in both orders": share(rows, lambda row: row in agreed),
        "correct when both orders agree": share(agreed, lambda row: row["forward"] == row["expected"]),
        "would wrongly remove one, one order": share(apart, lambda row: row["forward"] in ("same", "conflict")),
        "would wrongly remove one, both orders agree": share(apart, lambda row: row in agreed and row["forward"] != "both"),
        "confusion, both orders agree": {f"{e} -> {g}": n for (e, g), n in sorted(Counter((r["expected"], r["forward"]) for r in agreed).items())},
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=Path("eval/tidy_judge.toml"))
    parser.add_argument("--pairs", type=Path, default=Path("eval/tidy_pairs_ko_v1.json"))
    parser.add_argument("--english", type=Path, help="memory-contradiction-pairs-hard jsonl")
    parser.add_argument("--models", nargs="*")
    parser.add_argument("--endpoint")
    parser.add_argument("--rows", type=Path, required=True, help="where every answer is written")
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text())
    config["endpoint"] = args.endpoint or config["endpoint"]
    items = [{"set": "korean", "group": p["group"], "label": p["label"], "a": p["a"], "b": p["b"]} for p in json.loads(args.pairs.read_text())["pairs"]]
    if args.english:
        by_type = {}
        for line in args.english.read_text().splitlines():
            pair = json.loads(line)
            by_type.setdefault(pair["type"] or pair["label"], []).append(pair)
        for label, pairs in sorted(by_type.items()):
            if label not in EXPECTED:
                raise SystemExit(f"unknown pair type {label}: {len(pairs)} rows")
            for pair in random.Random(config["seed"]).sample(pairs, min(config["english_per_type"], len(pairs))):
                items.append({"set": "english", "group": label, "label": label, "a": pair["a"]["text"], "b": pair["b"]["text"]})
    report = {}
    with args.rows.open("w") as output:
        for model in args.models or config["models"]:
            ask(config, model, items[0]["a"], items[0]["b"])
            started = time.perf_counter()
            rows = []
            for item in items:
                row = item | {"model": model, "expected": EXPECTED[item["label"]]}
                row["forward"] = ask(config, model, item["a"], item["b"])
                row["backward"] = ask(config, model, item["b"], item["a"])
                rows.append(row)
                output.write(json.dumps(row, ensure_ascii=False) + "\n")
            korean = [row for row in rows if row["set"] == "korean"]
            report[model] = {
                "seconds per answer": round((time.perf_counter() - started) / (2 * len(rows)), 2),
                "korean": summarize(korean),
                "korean by group": {g: summarize([r for r in korean if r["group"] == g])["correct when both orders agree"] for g in sorted({r["group"] for r in korean})},
                "english": summarize([row for row in rows if row["set"] == "english"]),
            }
            print(model, "done", file=sys.stderr, flush=True)
    json.dump(report, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
