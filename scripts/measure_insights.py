# "새로 시작하기"가 일반인·개발자·학생 장면에서 관련 핵심을 얼마나 찾고 무엇을 미리 체크해야 하는지 재는 스크립트 (docs/design.md §7.5)
import argparse
import json
import shutil
import sys
import tempfile
from pathlib import Path

from gonlith.config import load_settings
from gonlith.service import MemoryService


def rate(hit, total):
    return round(hit / total, 3) if total else None


def summarize(rows, k):
    found = sum(len(set(row["ranked"][:k]) & row["relevant"]) / len(row["relevant"]) for row in rows)
    report = {f"recall@{k}": rate(found, len(rows)), "returned": rate(sum(len(row["ranked"]) for row in rows), len(rows))}
    for rule in rows[0]["checked"]:
        checked = sum(len(row["checked"][rule]) for row in rows)
        right = sum(len(row["checked"][rule] & row["relevant"]) for row in rows)
        report[f"checked:{rule}"] = {
            "precision": rate(right, checked),
            "recall": rate(right, sum(len(row["relevant"]) for row in rows)),
        }
    return report


def measure(scenes, home, settings, ratios, tops):
    service = MemoryService(home, settings, session="measure")
    names = {}
    for item in scenes["insights"]:
        saved = service.remember(
            item["content"], category=settings["insights"]["category"], space=item["space"], tags=item["tags"],
            source="user_typed", client="measure", writer="human",
        )
        names[saved["id"]] = item["id"]
    service.embed_pending()
    rows = []
    for topic in scenes["topics"]:
        items = service.related_insights(topic["q"])["items"]
        scored = service.search(topic["q"], limit=settings["insights"]["related_limit"], kinds=["memory"], only_insights=True)
        scores = {names[memory["id"]]: memory["score"] for memory in scored["results"]}
        best = max(scores.values(), default=0.0)
        tagged = {names[item["id"]] for item in items if item["tag_match"]}
        checked = {"all": {names[item["id"]] for item in items}, "tag": tagged}
        for ratio in ratios:
            checked[f"tag or score>={ratio}*best"] = tagged | {name for name, score in scores.items() if score >= ratio * best}
        for top in tops:
            checked[f"tag or top{top}"] = tagged | set(list(scores)[:top])
        rows.append(
            {
                "topic": topic["q"], "group": topic["group"], "relevant": set(topic["relevant"]),
                "ranked": [names[item["id"]] for item in items], "checked": checked, "ranking": scored["ranking"],
            }
        )
    service.close()
    return rows


def interference(scenes, memories, home, settings, k):
    service = MemoryService(home, settings, session="measure")
    names = {}
    for item in memories["memories"]:
        saved = service.remember(
            item["content"], category=settings["memory"]["default_category"], space=item["space"],
            source="user_typed", client="measure", writer="human",
        )
        names[saved["id"]] = item["id"]
    for item in scenes["insights"]:
        service.remember(
            item["content"], category=settings["insights"]["category"], space=item["space"], tags=item["tags"],
            source="user_typed", client="measure", writer="human",
        )
    service.embed_pending()
    spaces = sorted({item["space"] for item in memories["memories"]})
    queries = [query for query in memories["queries"] if query["relevant"]]
    report = {}
    for shared in (False, True):
        hits, foreign = 0.0, 0
        for query in queries:
            found = service.search(query["q"], spaces=spaces, limit=k, share_insights=shared)["results"]
            top = [names.get(memory["id"]) for memory in found]
            hits += len(set(top) & set(query["relevant"])) / min(len(query["relevant"]), k)
            foreign += top.count(None)
        report["shared" if shared else "own only"] = {
            f"recall@{k}": rate(hits, len(queries)), "insights per query": rate(foreign, len(queries)),
        }
    service.close()
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--scenes", type=Path, default=Path("eval/insight_scenes_v1.json"))
    parser.add_argument("--models", type=Path, help="models folder of an installed semantic model")
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--ratios", type=float, nargs="*", default=[0.7, 0.8, 0.9])
    parser.add_argument("--tops", type=int, nargs="*", default=[1, 2, 3])
    parser.add_argument("--rows", action="store_true")
    parser.add_argument("--memories", type=Path, help="memory set used to check that shared insights do not disturb normal search")
    args = parser.parse_args()
    scenes = json.loads(args.scenes.read_text())
    disturbance = None
    with tempfile.TemporaryDirectory() as folder, tempfile.TemporaryDirectory() as second:
        home = Path(folder)
        settings = load_settings(home)
        if args.models:
            shutil.copytree(args.models, home / settings["semantic"]["models_dir"])
        if args.memories:
            if args.models:
                shutil.copytree(args.models, Path(second) / settings["semantic"]["models_dir"])
            disturbance = interference(scenes, json.loads(args.memories.read_text()), Path(second), settings, args.k)
        rows = measure(scenes, home, settings, args.ratios, args.tops)
    report = {"scenes": scenes["version"], "ranking": rows[0]["ranking"], "all": summarize(rows, args.k)}
    for group in sorted({row["group"] for row in rows}):
        report[group] = {f"recall@{args.k}": summarize([row for row in rows if row["group"] == group], args.k)[f"recall@{args.k}"]}
    if disturbance:
        report["normal search"] = disturbance
    if args.rows:
        report["rows"] = [{"topic": r["topic"], "relevant": sorted(r["relevant"]), "ranked": r["ranked"]} for r in rows]
    json.dump(report, sys.stdout, ensure_ascii=False, indent=1)
    print()


if __name__ == "__main__":
    main()
