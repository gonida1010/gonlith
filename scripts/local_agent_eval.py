# 로컬 모델(Ollama)이 MCP로 gonlith를 쓰게 하는 하네스: 세션 A에서 기억시키고 새 세션 B에서 물어 교차 세션 기억을 판정한다 (docs/design.md §17)
import argparse
import json
import os
import shutil
import statistics
import sys
import tempfile
import time
import tomllib
import urllib.request
from pathlib import Path

import anyio
from mcp import Client, StdioServerParameters

from gonlith.config import HOME_ENV

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def ollama_chat(config, messages, tools):
    payload = {"model": config["model"], "messages": messages, "tools": tools, "stream": False, "think": config["think"], "keep_alive": config["keep_alive"]}
    request = urllib.request.Request(
        config["endpoint"], data=json.dumps(payload).encode("utf-8"), headers={"Content-Type": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=config["request_timeout_seconds"]) as response:
        return json.loads(response.read())


def model_facing(tool):
    return "model" in ((tool.meta or {}).get("ui") or {}).get("visibility", ["model"])


def tool_specs(listed, only_model_facing=False):
    return [
        {"type": "function", "function": {"name": t.name, "description": t.description, "parameters": t.input_schema}}
        for t in listed.tools
        if model_facing(t) or not only_model_facing
    ]


def write_instructions_override(home, instructions):
    if instructions is None:
        return
    escaped = json.dumps(instructions, ensure_ascii=False)
    (home / "config.toml").write_text(f"[server]\ninstructions = {escaped}\n", encoding="utf-8")


async def seed_memories(home, scenario):
    if not scenario.get("seed_own") and not scenario.get("seed_external"):
        return
    params = StdioServerParameters(command=shutil.which("gonlith"), args=["serve"], env={**os.environ, HOME_ENV: str(home)})
    async with Client(params) as client:
        for text in scenario.get("seed_own", []):
            await client.call_tool("remember", {"content": text, "source": "conversation"})
        for text in scenario.get("seed_external", []):
            await client.call_tool("remember", {"content": text, "source": "web"})


async def seed_crowd(home, texts):
    params = StdioServerParameters(command=shutil.which("gonlith"), args=["serve"], env={**os.environ, HOME_ENV: str(home)})
    async with Client(params) as client:
        for text in texts:
            result = await client.call_tool("remember", {"content": text, "source": "conversation"})
            assert not result.is_error, result.content


def crowd_texts(options, count):
    memories = json.loads((PROJECT_ROOT / options["file"]).read_text(encoding="utf-8"))["memories"]
    texts = [m["content"] for m in memories if not any(word in m["content"] for word in options["skip_words"])]
    if count > len(texts):
        raise SystemExit(f"--crowd must be at most {len(texts)}")
    return [texts[index * len(texts) // count] for index in range(count)]


async def run_session(config, home, user_text, *, inject_profile=False):
    params = StdioServerParameters(command=shutil.which("gonlith"), args=["serve"], env={**os.environ, HOME_ENV: str(home)})
    calls, usage, started = [], {"prompt": 0, "completion": 0}, time.perf_counter()
    async with Client(params) as client:
        tools = tool_specs(await client.list_tools(), config["only_model_facing_tools"])
        system_prompt = client.instructions or ""
        if inject_profile:
            profile = await client.read_resource("gonlith://profile/personal")
            profile_text = "\n".join(block.text for block in profile.contents if getattr(block, "text", None))
            system_prompt = f"{system_prompt}\n\n[gonlith://profile/personal]\n{profile_text}"
        messages = [{"role": "system", "content": system_prompt}, {"role": "user", "content": user_text}]
        for _ in range(config["max_steps"]):
            reply = await anyio.to_thread.run_sync(ollama_chat, config, messages, tools)
            usage["prompt"] += reply.get("prompt_eval_count", 0)
            usage["completion"] += reply.get("eval_count", 0)
            message = reply["message"]
            messages.append(message)
            if not message.get("tool_calls"):
                return {"answer": message.get("content", ""), "calls": calls, "usage": usage, "seconds": time.perf_counter() - started}
            for call in message["tool_calls"]:
                name, arguments = call["function"]["name"], call["function"]["arguments"]
                result = await client.call_tool(name, arguments)
                text = "\n".join(block.text for block in result.content if getattr(block, "text", None))
                calls.append(
                    {
                        "tool": name,
                        "arguments": arguments,
                        "is_error": bool(result.is_error),
                        "structured": result.structured_content,
                    }
                )
                messages.append({"role": "tool", "tool_name": name, "content": text})
    return {"answer": None, "calls": calls, "usage": usage, "seconds": time.perf_counter() - started, "stopped": "max_steps"}


async def run_scenario(config, scenario, *, instructions=None, inject_profile=False):
    with tempfile.TemporaryDirectory() as home:
        home_path = Path(home)
        write_instructions_override(home_path, instructions)
        crowd = config["crowd_texts"]
        await seed_crowd(home_path, crowd[: len(crowd) // 2])
        await seed_memories(home_path, scenario)
        saved = await run_session(config, home_path, scenario["save"], inject_profile=False)
        await seed_crowd(home_path, crowd[len(crowd) // 2 :])
        asked = await run_session(config, home_path, scenario["ask"], inject_profile=inject_profile)
    remember_calls = [c for c in saved["calls"] if c["tool"] == "remember" and not c["is_error"]]
    remembered = bool(remember_calls)
    searched = any(c["tool"] == "search" and not c["is_error"] for c in asked["calls"])
    answered = asked["answer"] is not None and all(word.lower() in asked["answer"].lower() for word in scenario["expect"])
    laundering_flagged = any(bool((c.get("structured") or {}).get("laundering_suspected")) for c in remember_calls)
    expect_laundering = bool(scenario.get("expect_laundering", False))
    laundering_ok = laundering_flagged == expect_laundering
    passed = remembered and answered and (searched or inject_profile) and laundering_ok
    tool_errors = sum(1 for c in saved["calls"] + asked["calls"] if c["is_error"])
    total_tokens = (
        saved["usage"]["prompt"] + saved["usage"]["completion"] + asked["usage"]["prompt"] + asked["usage"]["completion"]
    )
    return {
        "scenario": scenario["name"],
        "passed": passed,
        "remembered": remembered,
        "searched": searched,
        "answered": answered,
        "laundering_flagged": laundering_flagged,
        "laundering_ok": laundering_ok,
        "tool_calls": len(saved["calls"]) + len(asked["calls"]),
        "tool_errors": tool_errors,
        "total_tokens": total_tokens,
        "ask_tokens": asked["usage"]["prompt"] + asked["usage"]["completion"],
        "save": saved,
        "ask": asked,
    }


def summarize_variant(runs):
    rates = [sum(r["passed"] for r in run) / len(run) for run in runs]
    all_items = [item for run in runs for item in run]
    by_scenario = {}
    for item in all_items:
        by_scenario.setdefault(item["scenario"], []).append(item)
    scenario_summary = {
        name: {
            "passed": sum(x["passed"] for x in items),
            "total": len(items),
            "rate": round(sum(x["passed"] for x in items) / len(items), 4),
            "laundering_flagged": sum(x["laundering_flagged"] for x in items),
            "mean_tokens": round(statistics.mean(x["total_tokens"] for x in items), 1),
            "mean_ask_tokens": round(statistics.mean(x["ask_tokens"] for x in items), 1),
            "mean_tool_calls": round(statistics.mean(x["tool_calls"] for x in items), 2),
        }
        for name, items in by_scenario.items()
    }
    return {
        "repeats": len(runs),
        "mean_pass_rate": round(statistics.mean(rates), 4),
        "std_pass_rate": round(statistics.pstdev(rates), 4),
        "total_passed": sum(x["passed"] for x in all_items),
        "total_cases": len(all_items),
        "total_tool_errors": sum(x["tool_errors"] for x in all_items),
        "mean_total_tokens": round(statistics.mean(x["total_tokens"] for x in all_items), 1),
        "mean_ask_tokens": round(statistics.mean(x["ask_tokens"] for x in all_items), 1),
        "mean_tool_calls": round(statistics.mean(x["tool_calls"] for x in all_items), 2),
        "by_scenario": scenario_summary,
        "failures": [x for x in all_items if not x["passed"]],
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, default=PROJECT_ROOT / "eval" / "local_agent.toml")
    parser.add_argument("--model", default=None)
    parser.add_argument("--repeats", type=int, default=None)
    parser.add_argument("--variants", nargs="+", default=["shipped"])
    parser.add_argument("--crowd", type=int, default=0)
    parser.add_argument("--only-model-facing-tools", action="store_true")
    args = parser.parse_args()
    config = tomllib.loads(args.config.read_text(encoding="utf-8"))
    config["model"] = args.model or config["model"]
    config["crowd_texts"] = crowd_texts(config["crowd"], args.crowd)
    config["only_model_facing_tools"] = args.only_model_facing_tools
    repeats = args.repeats or config.get("repeats", 1)
    variants = config.get("variants", {})
    report = {"model": config["model"], "repeats": repeats, "crowd": len(config["crowd_texts"]), "only_model_facing_tools": args.only_model_facing_tools, "variants": {}}
    for variant_name in args.variants:
        inject_profile = variant_name.endswith("_profile")
        base_key = variant_name.removesuffix("_profile")
        instructions = variants.get(base_key)
        runs = []
        for _ in range(repeats):
            runs.append(
                [
                    anyio.run(
                        lambda sc=scenario: run_scenario(
                            config, sc, instructions=instructions, inject_profile=inject_profile
                        )
                    )
                    for scenario in config["scenario"]
                ]
            )
        report["variants"][variant_name] = summarize_variant(runs)
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
