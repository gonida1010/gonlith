# 공개 한국인 가상 인물 표본을 받아 로컬 모델로 기억·질문·정답을 만들고 평가셋 파일로 묶는 스크립트
from __future__ import annotations

import argparse
import hashlib
import json
import random
import re
import sys
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def read_lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def append_line(path: Path, record: dict) -> None:
    with path.open("a") as handle:
        handle.write(json.dumps(record, ensure_ascii=False) + "\n")


def fetch_people(config: dict, path: Path, count: int | None) -> list[dict]:
    indices = random.Random(config["seed"]).sample(range(config["total_rows"]), config["people"])[:count]
    people = read_lines(path)
    have = {person["row"] for person in people}
    for index in indices:
        if index in have:
            continue
        query = urllib.parse.urlencode(
            {"dataset": config["dataset"], "config": "default", "split": "train", "offset": index, "length": 1}
        )
        for attempt in range(1, config["request_attempts"] + 1):
            try:
                with urllib.request.urlopen(
                    f"{config['rows_url']}?{query}", timeout=config["request_timeout_seconds"]
                ) as response:
                    revision = response.headers.get("X-Revision")
                    row = json.load(response)["rows"][0]
                break
            except (urllib.error.URLError, TimeoutError) as error:
                if attempt == config["request_attempts"]:
                    raise
                wait = getattr(error, "headers", None) and error.headers.get("Retry-After")
                time.sleep(float(wait) if wait else config["request_interval_seconds"] * 2**attempt)
        if revision != config["revision"] or row["row_idx"] != index or row["truncated_cells"]:
            raise SystemExit(f"unexpected row {index}: revision={revision} truncated={row['truncated_cells']}")
        person = {"row": index, "persona": row["row"]}
        append_line(path, person)
        people.append(person)
        time.sleep(config["request_interval_seconds"])
    by_row = {person["row"]: person for person in people}
    return [by_row[index] for index in indices]


def ask(llm: dict, prompt: str, schema: dict) -> dict:
    body = {
        "model": llm["model"],
        "messages": [{"role": "user", "content": prompt}],
        "stream": False,
        "think": llm["think"],
        "format": schema,
        "options": {"temperature": llm["temperature"], "num_ctx": llm["context_tokens"]},
    }
    request = urllib.request.Request(
        llm["endpoint"], json.dumps(body).encode(), {"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=llm["timeout_seconds"]) as response:
        reply = json.load(response)
    if reply.get("done_reason") != "stop":
        raise ValueError(f"generation ended with {reply.get('done_reason')}")
    return json.loads(reply["message"]["content"])


def array(items: dict, size: int | None = None) -> dict:
    schema = {"type": "array", "items": items}
    return schema | ({"minItems": size, "maxItems": size} if size else {})


def record(properties: dict) -> dict:
    return {"type": "object", "properties": properties, "required": list(properties)}


def dump(value) -> str:
    return json.dumps(value, ensure_ascii=False, indent=1)


def build_person(config: dict, person: dict) -> dict:
    llm, options = config["llm"], config["generate"]
    text, number = {"type": "string"}, {"type": "integer"}
    facts = {k: v for k, v in person["persona"].items() if k not in options["exclude_fields"]}
    memories = ask(
        llm,
        options["memory_prompt"].format(memories=options["memories"], persona=dump(facts)),
        record({"memories": array(text, options["memories"])}),
    )["memories"]
    if len(set(memories)) != options["memories"]:
        raise ValueError("duplicate or missing memories")
    listing = dump([{"id": i, "content": content} for i, content in enumerate(memories, 1)])
    pairs = ask(
        llm,
        options["question_prompt"].format(questions=options["questions"], memories=listing),
        record(
            {"items": array(record({"id": number, "natural": text, "paraphrase": text}), options["questions"])}
        ),
    )["items"]
    questions = [
        {"q": pair[kind], "type": kind, "source": pair["id"]}
        for pair in pairs
        for kind in ("natural", "paraphrase")
    ]
    if foreign := [t for t in memories + [q["q"] for q in questions] if not re.search("[가-힣]", t) or re.search("[\u4e00-\u9fff]", t)]:
        raise ValueError(f"not Korean: {foreign}")
    if len({pair["id"] for pair in pairs}) != options["questions"]:
        raise ValueError("repeated source memory")
    verdicts = ask(
        llm,
        options["judge_prompt"].format(
            memories=listing, questions=dump([{"no": i, "q": q["q"]} for i, q in enumerate(questions, 1)])
        ),
        record({"answers": array(record({"no": number, "ids": array(number)}), len(questions))}),
    )["answers"]
    judged = {verdict["no"]: sorted(set(verdict["ids"])) for verdict in verdicts}
    valid = set(range(1, len(memories) + 1))
    for i, question in enumerate(questions, 1):
        question["relevant"] = [m for m in judged.get(i, []) if m in valid]
    return {"row": person["row"], "model": llm["model"], "memories": memories, "questions": questions}


def assemble(config: dict, built: list[dict]) -> dict:
    memories, queries, dropped = [], [], 0
    for person in built:
        space = f"p{person['row']}"
        memories += [
            {"id": f"{space}-{i}", "space": space, "content": content}
            for i, content in enumerate(person["memories"], 1)
        ]
        for question in person["questions"]:
            if question["source"] not in question["relevant"]:
                dropped += 1
                continue
            queries.append(
                {
                    "q": question["q"],
                    "space": space,
                    "type": question["type"],
                    "relevant": [f"{space}-{i}" for i in question["relevant"]],
                }
            )
    return {
        "version": Path(config["output"]).stem,
        "source": f"{config['dataset']}@{config['revision']} (NVIDIA, CC BY 4.0), modified",
        "description": (
            f"Memories and questions generated by {config['llm']['model']} from synthetic Korean personas. "
            "Each space is one person's own store; search only inside the query's space. "
            f"{dropped} questions whose source memory was not confirmed by a second pass were dropped."
        ),
        "memories": memories,
        "queries": queries,
    }


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=ROOT / "eval/persona_eval.toml")
    parser.add_argument("--model")
    parser.add_argument("--people", type=int)
    parser.add_argument("--fetch-only", action="store_true")
    parser.add_argument("--assemble", action="store_true")
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text())
    config["llm"]["model"] = args.model or config["llm"]["model"]
    work = ROOT / config["work_dir"]
    work.mkdir(parents=True, exist_ok=True)
    people = fetch_people(config, work / "personas.jsonl", args.people)
    target = work / f"built-{config['llm']['model'].replace(':', '-')}.jsonl"
    built = {person["row"]: person for person in read_lines(target)}
    failed = 0
    for person in people if not args.fetch_only else []:
        if person["row"] in built:
            continue
        started = time.perf_counter()
        for attempt in range(1, config["llm"]["attempts"] + 1):
            try:
                result = build_person(config, person)
                break
            except (ValueError, KeyError) as error:
                print(f"row {person['row']} attempt {attempt}: {error}", file=sys.stderr, flush=True)
        else:
            failed += 1
            continue
        append_line(target, result)
        built[person["row"]] = result
        print(f"{len(built)}/{len(people)} row {person['row']} {time.perf_counter() - started:.1f}s", flush=True)
    if args.assemble:
        data = assemble(config, [built[p["row"]] for p in people if p["row"] in built])
        payload = json.dumps(data, ensure_ascii=False, indent=1) + "\n"
        (ROOT / config["output"]).write_text(payload)
        print(len(data["memories"]), len(data["queries"]), hashlib.sha256(payload.encode()).hexdigest())
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
