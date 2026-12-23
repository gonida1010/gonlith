# 긴 문서·대화를 나누는 방식(크기·경계·머리말·겹침·이웃 확장)을 같은 글자 수만 읽을 때 정답 근거가 얼마나 들어오는지로 비교하는 스크립트 (docs/design.md §8.2)
import argparse
import json
import random
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

from gonlith.chunking import chunk_markdown
from gonlith.index import SearchIndex

HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
FENCE = re.compile(r"^\s*(`{3,}|~{3,})")
SENTENCE = re.compile(r"(?<=[.!?。！？…])[\"'”’)\]]*\s+")
SECTION, PARAGRAPH, LINE, WITHIN = 3, 2, 1, 0


def read_lines(path):
    with path.open(encoding="utf-8") as handle:
        return [json.loads(line) for line in handle if line.strip()]


def units(markdown):
    found, stack, fence, offset, strength = [], [], None, 0, SECTION
    for line in markdown.splitlines(keepends=True):
        start, offset = offset, offset + len(line)
        body = line.rstrip()
        mark = FENCE.match(body)
        if fence is None and not body:
            strength = max(strength, PARAGRAPH)
            continue
        heading = HEADING.match(body.strip()) if fence is None and mark is None else None
        if heading:
            level = len(heading.group(1))
            stack = [entry for entry in stack if entry[0] < level] + [(level, heading.group(2))]
            strength = SECTION
        cuts = [0]
        if fence is None and mark is None and not heading and not body.lstrip().startswith("|"):
            cuts += [match.end() for match in SENTENCE.finditer(body)]
        for index, cut in enumerate(cuts):
            end = cuts[index + 1] if index + 1 < len(cuts) else len(body)
            found.append((start + cut, start + end, WITHIN if index else strength, tuple(name for _, name in stack)))
        if mark and fence is None:
            fence = mark.group(1)
        elif mark and body.strip().startswith(fence) and body.strip().strip(fence[0]) == "":
            fence = None
        strength = PARAGRAPH if heading else LINE
    return found


def group(pieces, size, floor=WITHIN):
    if not pieces:
        return []
    if pieces[-1][1] - pieces[0][0] <= size and max((p[2] for p in pieces[1:]), default=WITHIN) <= floor_limit(floor):
        return [pieces]
    if len(pieces) == 1:
        return [pieces]
    strongest = max(piece[2] for piece in pieces[1:])
    parts, current = [], [pieces[0]]
    for piece in pieces[1:]:
        if piece[2] == strongest:
            parts.append(current)
            current = []
        current.append(piece)
    parts.append(current)
    packed = []
    for part in parts:
        for chunk in group(part, size, floor):
            joinable = packed and strongest <= floor_limit(floor) and chunk[-1][1] - packed[-1][0][0] <= size
            if joinable:
                packed[-1] = packed[-1] + chunk
            else:
                packed.append(chunk)
    return packed


def floor_limit(floor):
    return SECTION if floor == SECTION else PARAGRAPH


def structured(size, *, join_sections=False, header="path", overlap=0):
    def split(title, markdown):
        chunks = []
        pieces = [p for p in units(markdown)]
        for chunk in group(pieces, size, SECTION if join_sections else WITHIN):
            paths = [piece[3] for piece in chunk]
            shared = [names[0] for names in zip(*paths) if len(set(names)) == 1]
            start = chunk[0][0]
            if overlap and chunks and chunk[0][2] < SECTION:
                earlier = [p for p in pieces if p[1] <= start and p[0] >= start - overlap]
                start = earlier[0][0] if earlier else start
            text = markdown[start : chunk[-1][1]]
            if all(HEADING.match(line) for line in text.splitlines() if line.strip()):
                continue
            path = " > ".join([title, *[name for name in shared if name != title]])
            prefix = {"path": f"[{path}]\n", "title": f"[{title}]\n", "none": ""}[header]
            chunks.append({"chunk_index": len(chunks), "heading_path": path if header != "none" else "", "text": prefix + text})
        return chunks

    return split


def nested(small, large):
    def split(title, markdown):
        chunks = []
        for whole in structured(large)(title, markdown):
            prefix, _, body = whole["text"].partition("\n")
            for piece in group([(a, b, w, ()) for a, b, w, _ in units(body)], small):
                text = f"{prefix}\n{body[piece[0][0] : piece[-1][1]]}"
                chunks.append(whole | {"chunk_index": len(chunks), "text": text, "whole": whole["text"], "whole_index": whole["chunk_index"]})
        return chunks

    return split


def shipped(size):
    return lambda title, markdown: chunk_markdown(title, markdown, max_chars=size)


VARIANTS = {
    "shipped 600": shipped(600),
    "shipped 900": shipped(900),
    "shipped 1200": shipped(1200),
    "structure 300": structured(300),
    "structure 600": structured(600),
    "structure 1200": structured(1200),
    "structure 2400": structured(2400),
    "find 300, return 1200": nested(300, 1200),
    "find 300, return 600": nested(300, 600),
    "structure 600 joined": structured(600, join_sections=True),
    "structure 1200 joined": structured(1200, join_sections=True),
    "structure 2400 joined": structured(2400, join_sections=True),
    "structure 1200 joined, overlap 150": structured(1200, join_sections=True, overlap=150),
    "structure 1200 joined, title only": structured(1200, join_sections=True, header="title"),
    "structure 1200 joined, no header": structured(1200, join_sections=True, header="none"),
}


def wiki(root, documents, seed):
    passages = defaultdict(list)
    for row in read_lines(root / "corpus.jsonl"):
        name, number = row["_id"].rsplit("-", 1)
        passages[name].append((int(number), row["_id"], row["text"]))
    questions = {row["_id"]: row["text"] for row in read_lines(root / "queries.jsonl")}
    gold = defaultdict(list)
    for row in read_lines(root / "qrels" / "dev.jsonl"):
        if row["score"] > 0:
            gold[row["query-id"]].append(row["corpus-id"])
    text_of = {pid: text for rows in passages.values() for _, pid, text in rows}
    needed = {pid.rsplit("-", 1)[0] for ids in gold.values() for pid in ids}
    others = sorted(set(passages) - needed)
    names = sorted(needed) + random.Random(seed).sample(others, max(0, min(documents - len(needed), len(others))))
    docs = {n: (n, f"# {n}\n\n" + "\n\n".join(text for _, _, text in sorted(passages[n]))) for n in names}
    queries = [{"q": questions[q], "type": "wiki", "gold": [(p.rsplit("-", 1)[0], text_of[p]) for p in ids]} for q, ids in gold.items()]
    return docs, queries


def chats(path, count, seed):
    rows = [row for row in read_lines(path) if not row["question_id"].endswith("_abs")]
    docs, queries = {}, []
    for row in random.Random(seed).sample(rows, min(count, len(rows))):
        gold = []
        for name, date, session in zip(row["haystack_session_ids"], row["haystack_dates"], row["haystack_sessions"]):
            title = f"{str(date)[:10]} 대화"
            turns = "\n\n".join(f"### {turn['role']}\n\n{turn['content'].strip()}" for turn in session)
            docs[name] = ("대화 기록", f"# 대화 기록\n\n## {title}\n\n{turns}")
            gold += [(name, turn["content"].strip()) for turn in session if turn.get("has_answer")]
        if gold:
            queries.append({"q": row["question"], "type": row["question_type"], "gold": gold})
    return docs, queries


def flat(text):
    return re.sub(r"\s+", " ", text).strip()


def evidence(gold):
    return [(name, [flat(s) for line in text.splitlines() for s in SENTENCE.split(line) if flat(s)]) for name, text in gold]


def coverage(chosen, parts, budget):
    seen, left = defaultdict(list), budget
    for chunk in chosen:
        if left <= 0:
            break
        seen[chunk["document"]].append(flat(chunk["text"][:left]))
        left -= len(chunk["text"])
    shares = []
    for name, sentences in parts:
        text = "\n".join(seen[name])
        shares.append(sum(len(s) for s in sentences if s in text) / sum(map(len, sentences)))
    return float(np.mean(shares))


def returned_whole(ranked):
    used = set()
    for chunk in ranked:
        place = (chunk["document"], chunk["whole_index"])
        if place not in used:
            used.add(place)
            yield chunk | {"text": chunk["whole"]}


def with_neighbours(ranked, by_place):
    used = set()
    for chunk in ranked:
        for step in (0, -1, 1):
            place = (chunk["document"], chunk["chunk_index"] + step)
            if place in by_place and place not in used:
                used.add(place)
                yield by_place[place]


def keyword_ranker(chunks, depth):
    connection = sqlite3.connect(":memory:", isolation_level=None)
    index = SearchIndex(connection, "bigram")
    grouped = defaultdict(list)
    for chunk in chunks:
        grouped[chunk["document"]].append(chunk)
    names = sorted(grouped)
    documents = {position: {"space": "eval", "tags": []} for position in range(len(names))}
    index.rebuild_documents(documents, lambda position: grouped[names[position]], "eval")
    place = {(c["document"], c["chunk_index"]): c for c in chunks}
    return lambda query: [place[names[hit["doc_position"]], hit["chunk_index"]] for hit in index.chunk_candidates(query, ["eval"], depth)]


def meaning_ranker(chunks, depth, home):
    import torch

    from gonlith.config import load_settings, semantic_model_dir
    from gonlith.semantic import Encoder, load_recipe

    settings = load_settings(home)
    encoder = Encoder(semantic_model_dir(home, settings), load_recipe(settings)[0], settings)
    rows = []
    for start in range(0, len(chunks), 64):
        rows += encoder.encode_documents([chunk["text"] for chunk in chunks[start : start + 64]])
    tokens = torch.from_numpy(np.concatenate(rows).astype(np.float32))
    owners = torch.repeat_interleave(torch.arange(len(rows)), torch.tensor([len(row) for row in rows]))

    def rank(query):
        encoded = torch.from_numpy(encoder.encode_query(query).astype(np.float32))
        similarity = tokens @ encoded.T
        best = torch.full((len(chunks), encoded.shape[0]), -torch.inf)
        best.scatter_reduce_(0, owners[:, None].expand_as(similarity), similarity, reduce="amax")
        return [chunks[i] for i in best.sum(dim=1).topk(min(depth, len(chunks))).indices.tolist()]

    return rank


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--wiki", type=Path, help="Ko-StrategyQA folder")
    parser.add_argument("--chats", type=Path, help="longmemeval-oracle-ko jsonl")
    parser.add_argument("--home", type=Path, help="data folder with an installed semantic model; omit for keyword search")
    parser.add_argument("--documents", type=int, default=1500)
    parser.add_argument("--questions", type=int, default=120)
    parser.add_argument("--budgets", type=int, nargs="+", default=[2000, 4000, 8000])
    parser.add_argument("--variants", nargs="*", default=list(VARIANTS))
    parser.add_argument("--neighbours", action="store_true", help="also try returning the chunks before and after")
    parser.add_argument("--depth", type=int, default=60)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--rows", type=Path, required=True, help="append per-query results here")
    args = parser.parse_args()
    data = {}
    if args.wiki:
        data["wiki"] = wiki(args.wiki, args.documents, args.seed)
    if args.chats:
        data["chats"] = chats(args.chats, args.questions, args.seed)
    for name, (docs, queries) in data.items():
        print(name, len(docs), "documents", sum(len(text) for _, text in docs.values()), "chars", len(queries), "queries", file=sys.stderr, flush=True)
        parts = [evidence(query["gold"]) for query in queries]
        for variant in args.variants:
            started = time.perf_counter()
            chunks = [c | {"document": doc} for doc, (title, text) in docs.items() for c in VARIANTS[variant](title, text)]
            ranker = meaning_ranker(chunks, args.depth, args.home) if args.home else keyword_ranker(chunks, args.depth)
            place = {(c["document"], c["chunk_index"]): c for c in chunks}
            build = time.perf_counter() - started
            whole = coverage_ceiling(chunks, parts)
            results = {False: [], True: []} if args.neighbours else {False: []}
            for query, wanted in zip(queries, parts):
                ranked = ranker(query["q"])
                ranked = list(returned_whole(ranked)) if ranked and "whole" in ranked[0] else ranked
                for neighbours in results:
                    chosen = list(with_neighbours(ranked, place)) if neighbours else ranked
                    results[neighbours].append([coverage(chosen, wanted, budget) for budget in args.budgets])
            with args.rows.open("a") as output:
                for neighbours, values in results.items():
                    record = {"data": name, "ranking": "meaning" if args.home else "keyword", "variant": variant, "neighbours": neighbours, "budgets": args.budgets, "types": [q["type"] for q in queries], "values": values}
                    output.write(json.dumps(record, ensure_ascii=False) + "\n")
                    means = " ".join(f"{b}:{m:.3f}" for b, m in zip(args.budgets, np.mean(values, axis=0)))
                    lengths = np.array([len(c["text"]) for c in chunks])
                    print(f"{name:5} {variant:36} {'+neighbours' if neighbours else '':11} {means} | chunks {len(chunks)} median {int(np.median(lengths))} max {lengths.max()} intact {whole:.3f} {build:.0f}s", flush=True)


def coverage_ceiling(chunks, parts):
    texts = defaultdict(list)
    for chunk in chunks:
        texts[chunk["document"]].append(flat(chunk["text"]))
    joined = {name: "\n".join(rows) for name, rows in texts.items()}
    return float(np.mean([np.mean([sum(len(s) for s in ss if s in joined.get(name, "")) / sum(map(len, ss)) for name, ss in wanted]) for wanted in parts]))


if __name__ == "__main__":
    main()
