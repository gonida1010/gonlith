# 긴 대화를 조각으로 찾기·사실 단위 기억으로 찾기·둘을 반씩 쓰기 중 무엇이 정답을 더 맞히게 하는지 단계별로 재는 스크립트 (docs/design.md §8.5)
import argparse
import json
import random
import sys
import tempfile
import time
import tomllib
import urllib.request
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import numpy as np

from gonlith.chunking import chunk_markdown


def record(**properties):
    return {"type": "object", "properties": properties, "required": list(properties), "additionalProperties": False}


FACTS = record(facts={"type": "array", "items": {"type": "string"}})
GRADE = record(correct={"type": "boolean"})


def ask(config, model, prompt, tokens, schema=None):
    body = {"model": model, "messages": [{"role": "user", "content": prompt}], "temperature": config["temperature"], "max_tokens": tokens, "reasoning_effort": config["reasoning_effort"]}
    if schema:
        body["response_format"] = {"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": schema}}
    request = urllib.request.Request(config["endpoint"], json.dumps(body).encode(), {"Content-Type": "application/json"})
    with urllib.request.urlopen(request, timeout=config["timeout_seconds"]) as response:
        choice = json.load(response)["choices"][0]
    if choice["finish_reason"] != "stop":
        raise ValueError(f"reply ended with {choice['finish_reason']}")
    return json.loads(choice["message"]["content"]) if schema else choice["message"]["content"].strip()


def tried(config, work):
    for attempt in range(1, config["attempts"] + 1):
        try:
            return work()
        except (ValueError, KeyError) as error:
            print(f"attempt {attempt}: {error}", file=sys.stderr, flush=True)
    return None


def rows_of(path):
    return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []


def load(path, config, fresh=0):
    source = [row for row in rows_of(path) if not row["question_id"].endswith("_abs")]
    chosen = random.Random(config["seed"]).sample(source, config["questions"])
    if fresh:
        used = {row["question_id"] for row in chosen}
        rest = [row for row in source if row["question_id"] not in used]
        chosen = random.Random(config["seed"]).sample(rest, min(fresh, len(rest)))
    sessions = {}
    for row in chosen:
        for name, date, turns in zip(row["haystack_session_ids"], row["haystack_dates"], row["haystack_sessions"]):
            sessions[name] = {"date": str(date), "turns": turns, "text": "\n\n".join(f"### {turn['role']}\n\n{turn['content'].strip()}" for turn in turns)}
    return chosen, sessions


def write_facts(config, model, sessions, path):
    done = {row["session"] for row in rows_of(path)}
    started = time.perf_counter()
    with path.open("a") as output:
        for name, session in sessions.items():
            if name in done:
                continue
            prompt = config["fact_prompt"].format(date=session["date"], conversation=session["text"])
            reply = tried(config, lambda: ask(config, model, prompt, config["fact_tokens"], FACTS))
            facts = [fact.strip() for fact in reply["facts"] if fact.strip()] if reply else []
            output.write(json.dumps({"session": name, "facts": facts, "failed": reply is None}, ensure_ascii=False) + "\n")
            output.flush()
    print(f"{model}: {len(sessions)} conversations in {time.perf_counter() - started:.0f}s", flush=True)


def fill(ranked, budget):
    lines, left = [], budget
    for text in ranked:
        if len(text) + 1 > left:
            break
        lines.append(text)
        left -= len(text) + 1
    return lines


def write_contexts(config, home, chosen, sessions, folder):
    from gonlith.config import load_settings, semantic_model_dir
    from gonlith.semantic import Encoder, load_recipe

    settings = load_settings(home)
    encoder = Encoder(semantic_model_dir(home, settings), load_recipe(settings)[0], settings)
    size = int(settings["ingest"]["chunk_max_chars"])
    sources = {"chunks": [c["text"] for s in sessions.values() for c in chunk_markdown(f"{s['date']} 대화", s["text"], max_chars=size)]}
    for path in sorted(folder.glob("facts.*.jsonl")):
        sources[path.stem] = [f"[{sessions[row['session']]['date']}] {fact}" for row in rows_of(path) if row["session"] in sessions for fact in row["facts"]]
    ranked = {}
    for name, texts in sources.items():
        vectors = [row.astype(np.float32) for start in range(0, len(texts), 64) for row in encoder.encode_documents(texts[start : start + 64])]
        starts = np.cumsum([0, *map(len, vectors[:-1])])
        stacked = np.concatenate(vectors)
        print(f"{name}: {len(texts)} pieces, {sum(map(len, texts))} chars", flush=True)
        ranked[name] = []
        for row in chosen:
            similarity = stacked @ encoder.encode_query(row["question"]).astype(np.float32).T
            scores = np.maximum.reduceat(similarity, starts, axis=0).sum(axis=1)
            ranked[name].append([texts[i] for i in np.argsort(-scores, kind="stable")[:200]])
    budget = config["budget_chars"]
    with (folder / "contexts.jsonl").open("w") as output:
        for number, row in enumerate(chosen):
            contexts = {name: fill(lists[number], budget) for name, lists in ranked.items()}
            for name in ranked:
                if name != "chunks":
                    contexts[f"{name} + chunks"] = fill(ranked[name][number], budget // 2) + fill(ranked["chunks"][number], budget // 2)
            everything = [sessions[name]["date"] + "\n" + sessions[name]["text"] for name in row["haystack_session_ids"]]
            contexts["whole conversations"] = everything
            contexts["nothing"] = []
            for name, notes in contexts.items():
                output.write(json.dumps({"number": number, "way": name, "notes": "\n".join(notes)}, ensure_ascii=False) + "\n")


def write_search_contexts(config, model_home, chosen, sessions, folder, facts_path):
    from gonlith.config import load_settings
    from gonlith.service import MemoryService

    limit = config["search_results"]
    with tempfile.TemporaryDirectory() as temporary, (folder / "contexts.jsonl").open("w") as output:
        home = Path(temporary)
        settings = load_settings(home)
        service = MemoryService(home, settings, session="measure")
        documents = {}
        for name, session in sessions.items():
            sent = datetime.strptime(session["date"][:10], "%Y/%m/%d").date().isoformat()
            turns = [{"sender": turn["role"], "text": turn["content"], "created_at": f"{sent}T00:00:00Z"} for turn in session["turns"]]
            body = json.dumps({"name": "대화", "chat_messages": turns}, ensure_ascii=False).encode()
            documents[name] = (service.ingest_bytes(f"{name}.json", body)["id"], sent)
        for row in rows_of(facts_path):
            if row["session"] in documents:
                document, sent = documents[row["session"]]
                for fact in row["facts"]:
                    service.remember(f"[{sent}] {fact}", category="fact", source="file", client="measure", writer="human", derived_from=[document])
        for ranking in ("keyword", "semantic"):
            if ranking == "semantic":
                (home / settings["semantic"]["models_dir"]).symlink_to((model_home / settings["semantic"]["models_dir"]).resolve())
                service.embed_pending()
            mixed = []
            for number, row in enumerate(chosen):
                found = {}
                for way, kinds in (("facts", ["memory"]), ("chunks", ["document"]), ("as ranked", None)):
                    outcome = service.search(row["question"], limit=limit, kinds=kinds)
                    assert outcome["ranking"] == ranking, outcome["ranking"]
                    found[way] = outcome["results"]
                mixed.append(sum(item["kind"] == "memory" for item in found["as ranked"]))
                found["half and half"] = found.pop("facts")[: limit // 2] + found["chunks"][: limit - limit // 2]
                for way, results in found.items():
                    notes = [item["content"] for item in results]
                    output.write(json.dumps({"number": number, "way": f"{ranking} {way}", "notes": "\n\n".join(notes)}, ensure_ascii=False) + "\n")
            print(f"{ranking}: facts among the {limit} results as ranked {np.mean(mixed):.1f}, questions with none {mixed.count(0)}, only facts {mixed.count(limit)}", flush=True)
        service.close()


def write_answers(config, model, chosen, folder, ways):
    with (folder / "answers.jsonl").open("w") as output:
        for row in rows_of(folder / "contexts.jsonl"):
            if ways and row["way"] not in ways:
                continue
            question = chosen[row["number"]]
            prompt = config["answer_prompt"].format(date=question["question_date"], notes=row["notes"] or "(none)", question=question["question"])
            answer = tried(config, lambda: ask(config, model, prompt, config["answer_tokens"]))
            output.write(json.dumps({"number": row["number"], "way": row["way"], "answer": answer or ""}, ensure_ascii=False) + "\n")
            output.flush()


def write_grades(config, model, chosen, folder):
    rows = rows_of(folder / "answers.jsonl")
    with (folder / f"grades.{model.replace(':', '-')}.jsonl").open("w") as output:
        for row in rows:
            question = chosen[row["number"]]
            prompt = config["grade_prompt"].format(question=question["question"], reference=question["answer"], answer=row["answer"])
            reply = tried(config, lambda: ask(config, model, prompt, 100, GRADE)) if row["answer"] else {"correct": False}
            output.write(json.dumps(row | {"type": question["question_type"], "correct": bool(reply and reply["correct"])}, ensure_ascii=False) + "\n")
            output.flush()


def report(folder, base_way):
    for path in sorted(folder.glob("grades.*.jsonl")):
        ways = defaultdict(dict)
        for row in rows_of(path):
            ways[row["way"]][row["number"]] = row["correct"]
        base, rng = ways[base_way], np.random.default_rng(42)
        print(path.stem)
        for way, marks in ways.items():
            gain = np.array([marks[n] - base[n] for n in sorted(base)], dtype=float)
            low, high = np.percentile(gain[rng.integers(0, len(gain), (10000, len(gain)))].mean(axis=1), [2.5, 97.5])
            print(f"  {way:44} correct {np.mean(list(marks.values())):.3f}  vs {base_way} {gain.mean():+.3f} [{low:+.3f}, {high:+.3f}]")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("stage", choices=("facts", "contexts", "search", "answers", "grades", "report"))
    parser.add_argument("--config", type=Path, default=Path("eval/conversation_memory.toml"))
    parser.add_argument("--chats", type=Path, required=True, help="longmemeval-oracle-ko jsonl")
    parser.add_argument("--folder", type=Path, required=True, help="where every stage writes its rows")
    parser.add_argument("--model")
    parser.add_argument("--home", type=Path)
    parser.add_argument("--questions", type=int)
    parser.add_argument("--facts", type=Path, help="facts file used by the search stage")
    parser.add_argument("--fresh", type=int, default=0, help="use this many questions that the default sample does not contain")
    parser.add_argument("--way", action="append", help="answer only this way (repeatable)")
    parser.add_argument("--base", default="chunks", help="way every other way is compared with in the report")
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text())
    config["questions"] = args.questions or config["questions"]
    args.folder.mkdir(parents=True, exist_ok=True)
    chosen, sessions = load(args.chats, config, args.fresh)
    if args.stage == "facts":
        write_facts(config, args.model, sessions, args.folder / f"facts.{args.model.replace(':', '-')}.jsonl")
    elif args.stage == "contexts":
        write_contexts(config, args.home, chosen, sessions, args.folder)
    elif args.stage == "search":
        write_search_contexts(config, args.home, chosen, sessions, args.folder, args.facts)
    elif args.stage == "answers":
        write_answers(config, args.model, chosen, args.folder, args.way)
    elif args.stage == "grades":
        write_grades(config, args.model, chosen, args.folder)
    else:
        report(args.folder, args.base)


if __name__ == "__main__":
    main()
