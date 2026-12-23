# 로컬 AI가 MCP로 기억을 저장할 때 찾기용 낱말을 스스로 채우는지, 저장 뒤 따로 만든 낱말·의미 검색과 견주어 다른 말로도 찾아지는지 재는 스크립트 (docs/design.md §9)
import argparse
import json
import re
import tempfile
import tomllib
import urllib.error
from pathlib import Path

import anyio
import numpy as np

from gonlith.config import load_settings, semantic_model_dir
from gonlith.semantic import Encoder, load_recipe
from gonlith.service import MemoryService
from local_agent_eval import run_session
from measure_memory_labels import label

ROOT = Path(__file__).resolve().parent.parent
HANGUL = re.compile("[가-힣]")


def as_list(value):
    return [value] if isinstance(value, str) else value or []


def by_language(score):
    def scored(saved, cases, *rest):
        result = {}
        for language in ("ko", "en"):
            chosen = [n for n, case in enumerate(cases) if (case["group"] == "english") == (language == "en")]
            result[language] = score([saved[n] for n in chosen], [cases[n] for n in chosen], *rest)
        return result

    return scored


@by_language
def first_correct(saved, cases, words_of):
    correct = 0
    with tempfile.TemporaryDirectory() as home:
        service = MemoryService(Path(home), load_settings(Path(home)), session="measure")
        owner = {}
        for number, calls in enumerate(saved):
            for call in calls:
                outcome = service.remember(
                    call["content"],
                    category="fact",
                    tags=[tag for item in as_list(call.get("tags")) for tag in item.split(",")],
                    search_words=words_of(call),
                    source="conversation",
                    client="measure",
                )
                owner[outcome["id"]] = number
        for number, case in enumerate(cases):
            found = service.search(case["ask"], limit=1)["results"]
            correct += bool(found) and owner[found[0]["id"]] == number
        service.close()
    return correct


@by_language
def meaning_correct(saved, cases, encoder):
    owners = [number for number, calls in enumerate(saved) for _ in calls]
    rows = [row.astype(np.float32) for row in encoder.encode_documents([call["content"] for calls in saved for call in calls])]
    correct = 0
    for number, case in enumerate(cases):
        query = encoder.encode_query(case["ask"]).astype(np.float32)
        best = int(np.argmax([float((row @ query.T).max(axis=0).sum()) for row in rows]))
        correct += owners[best] == number
    return correct


def keyword_scores(saved, cases):
    return (
        f"keyword first result correct: no words {first_correct(saved, cases, lambda call: [])}, "
        f"chatting AI {first_correct(saved, cases, lambda call: as_list(call.get('search_words')))}, "
        f"separate step {first_correct(saved, cases, lambda call: call['separate'])}"
    )


async def save_all(config, texts, cases):
    saved, rejected, failed = [], 0, 0
    for case in cases:
        with tempfile.TemporaryDirectory() as home:
            lines = [f"{key} = {json.dumps(value, ensure_ascii=False)}" for key, value in texts.items()]
            (Path(home) / "config.toml").write_text("\n".join(["[server]", *lines, ""]), encoding="utf-8")
            try:
                calls = (await run_session(config, Path(home), case["say"]))["calls"]
            except* urllib.error.HTTPError:
                calls, failed = [], failed + 1
        tried = [call for call in calls if call["tool"] == "remember"]
        rejected += sum(call["is_error"] for call in tried)
        saved.append([call["arguments"] for call in tried if not call["is_error"]])
    return saved, rejected, failed


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--model", help="let this model save every case and write separate words afterwards")
    parser.add_argument("--rows", type=Path, required=True, help="one saved-memory file per model")
    parser.add_argument("--home", type=Path, help="only score the saved memories again, also with this data folder's semantic model")
    args = parser.parse_args()
    plan = tomllib.loads((ROOT / "eval/search_words_use.toml").read_text())
    cases = plan["case"]
    if args.home:
        settings = load_settings(args.home)
        encoder = Encoder(semantic_model_dir(args.home, settings), load_recipe(settings)[0], settings)
        for row in map(json.loads, args.rows.read_text().splitlines()):
            print(f"{args.rows.stem:28} {row['variant']:16} {keyword_scores(row['saved'], cases)} | meaning, content only {meaning_correct(row['saved'], cases, encoder)}", flush=True)
        return
    config = tomllib.loads((ROOT / "eval/local_agent.toml").read_text()) | {"model": args.model, "request_timeout_seconds": 300}
    label_config = tomllib.loads((ROOT / "eval/memory_labels.toml").read_text())
    with args.rows.open("w") as output:
        for variant, texts in plan["variants"].items():
            saved, rejected, failed = anyio.run(save_all, config, texts, cases)
            missing = 0
            for call in (call for calls in saved for call in calls):
                try:
                    call["separate"] = label(label_config, args.model, [call["content"]])[0]["ask"]
                except (ValueError, KeyError, urllib.error.HTTPError):
                    call["separate"], missing = [], missing + 1
            output.write(json.dumps({"variant": variant, "saved": saved}, ensure_ascii=False) + "\n")
            output.flush()
            korean = [call for calls in saved for call in calls if HANGUL.search(call["content"])]
            foreign = {}
            for key in ("tags", "search_words", "separate"):
                words = [word for call in korean for word in as_list(call.get(key))]
                foreign[key] = round(sum(not HANGUL.search(word) for word in words) / max(len(words), 1), 2)
            print(
                f"{args.model:22} {variant:16} saved {sum(map(bool, saved))}/{len(cases)} rejected {rejected} server errors {failed} separate failed {missing} | "
                f"not Korean on Korean memories {foreign} | {keyword_scores(saved, cases)}",
                flush=True,
            )


if __name__ == "__main__":
    main()
