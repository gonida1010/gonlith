# 대화·대본 문서에서 로컬 AI로 기억할 만한 사실 후보를 뽑고, 사람이 고를 때까지 보관하는 파생 표 (docs/design.md §8.5)
import json
import re
import sqlite3
import urllib.request
from datetime import date
from pathlib import Path

from gonlith import entries

SCHEMA = """
CREATE TABLE IF NOT EXISTS fact_candidates (
    id INTEGER PRIMARY KEY,
    document INTEGER NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'saved', 'skipped')),
    model TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (document, content)
);
"""
REPLY_SCHEMA = {
    "type": "object",
    "properties": {"facts": {"type": "array", "items": {"type": "string"}}},
    "required": ["facts"],
    "additionalProperties": False,
}
GIVE_UP_AFTER = 2
TURN_START = re.compile(r"(?m)^(?=#{1,3} )")
SENT_ON = re.compile(r"### \[(\d{4}-\d{2}-\d{2})")


class FactsError(ValueError):
    pass


def is_conversation(document, settings):
    return document["converter"].startswith(tuple(settings["facts"]["converters"]))


def conversation_parts(markdown, max_chars):
    pieces = []
    for turn in TURN_START.split(markdown):
        while len(turn) > max_chars:
            ends = [turn.rfind(mark, 0, max_chars) + len(mark) for mark in ("\n", ". ", " ") if turn.find(mark, 0, max_chars) > 0]
            cut = max(ends, default=max_chars)
            pieces.append(turn[:cut])
            turn = turn[cut:]
        pieces.append(turn)
    parts = [[None, ""]]
    for piece in pieces:
        sent, new_chat = SENT_ON.match(piece), piece.startswith("## ")
        day = sent.group(1) if sent else None if new_chat else parts[-1][0]
        if new_chat or len(parts[-1][1]) + len(piece) > max_chars or parts[-1][0] not in (None, day):
            parts.append([day, ""])
        parts[-1][0] = day
        parts[-1][1] += piece
    return [(day, text.strip()) for day, text in parts if any(line.strip() and not line.startswith("#") for line in text.splitlines())]


def _request(settings, path, body=None):
    options = settings["local_ai"]
    data = None if body is None else json.dumps(body).encode("utf-8")
    request = urllib.request.Request(options["base_url"].rstrip("/") + path, data, {"Content-Type": "application/json"})
    timeout = options["timeout_seconds"] if body is not None else options["list_timeout_seconds"]
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.load(response)
    except (OSError, ValueError) as error:
        raise FactsError(f"the local AI at {options['base_url']} did not answer: {error}") from error


def installed_models(settings):
    try:
        return sorted(item["id"] for item in _request(settings, "/models")["data"])
    except (FactsError, KeyError, TypeError):
        return []


def facts_in(settings, model, part, day=None):
    options = settings["facts"]
    if day:
        part = f"{options['date_line'].format(date=day, weekday=date.fromisoformat(day).strftime('%A'))}\n\n{part}"
    body = {
        "model": model,
        "messages": [{"role": "user", "content": options["prompt"].replace("{conversation}", part)}],
        "temperature": 0.0,
        "max_tokens": options["max_tokens"],
        "reasoning_effort": settings["local_ai"]["reasoning_effort"],
        "response_format": {"type": "json_schema", "json_schema": {"name": "facts", "strict": True, "schema": REPLY_SCHEMA}},
    }
    reply = _request(settings, "/chat/completions", body)
    try:
        found = json.loads(reply["choices"][0]["message"]["content"])["facts"]
        return [f"[{day}] {' '.join(fact.split())}" if day else " ".join(fact.split()) for fact in found if fact.strip()]
    except (KeyError, IndexError, TypeError, ValueError, AttributeError) as error:
        raise FactsError(f"the local AI gave an unreadable answer: {error}") from error


class FactCandidates:
    def __init__(self, connection):
        self.connection = connection
        self.connection.executescript(SCHEMA)

    def add(self, document, facts, model):
        now = entries.now_timestamp()
        self.connection.executemany(
            "INSERT OR IGNORE INTO fact_candidates(document, content, model, created_at) VALUES (?, ?, ?, ?)",
            [(document, fact, model, now) for fact in facts],
        )

    def open(self):
        rows = self.connection.execute("SELECT id, document, content FROM fact_candidates WHERE status = 'open' ORDER BY document DESC, id")
        return [{"id": row[0], "document": row[1], "content": row[2]} for row in rows]

    def resolve(self, candidate_ids, status):
        self.connection.executemany(
            "UPDATE fact_candidates SET status = ? WHERE id = ? AND status = 'open'", [(status, number) for number in candidate_ids]
        )


def extract_facts(home, settings, document, markdown, model, *, progress=None):
    parts = conversation_parts(markdown, int(settings["facts"]["part_max_chars"]))
    storage = settings["storage"]
    connection = sqlite3.connect(Path(home) / storage["database_file"], timeout=storage["busy_timeout_seconds"], isolation_level=None)
    failed, found = 0, 0
    try:
        candidates = FactCandidates(connection)
        for number, (day, part) in enumerate(parts, 1):
            try:
                facts = facts_in(settings, model, part, day)
                candidates.add(document, facts, model)
                found += len(facts)
            except FactsError:
                failed += 1
                if failed == number == min(len(parts), GIVE_UP_AFTER):
                    raise
            if progress:
                progress(number, len(parts))
    finally:
        connection.close()
    return {"parts": len(parts), "failed": failed, "found": found}
