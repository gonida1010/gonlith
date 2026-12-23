# Gonlith 로그 항목의 정규 인코딩·엄격 판독·DSSE PAE 봉투·종류별 필드 검증 (docs/format.md §2–§3)
import hashlib
import json
import re
from datetime import date, datetime, timezone

ENTRY_TYPE = "application/vnd.gonlith.entry.v1+json"
PAE_PREFIX = b"DSSEv1 "
ORIGIN_PREFIX = "gonlith.invalid/"
ORIGIN_RANDOM_BYTES = 16
SALT_BYTES = 16
WRITERS = ("agent", "human")
SOURCES = ("conversation", "tool_output", "web", "file", "user_typed", "unknown")
TIMESTAMP_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
DATE_FORMAT = "%Y-%m-%d"

TIMESTAMP_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z")
DATE_PATTERN = re.compile(r"\d{4}-\d{2}-\d{2}")
HEX32_PATTERN = re.compile(r"[0-9a-f]{64}")
ORIGIN_PATTERN = re.compile(re.escape(ORIGIN_PREFIX) + r"[0-9a-f]{%d}" % (ORIGIN_RANDOM_BYTES * 2))
DECIMAL_PATTERN = re.compile(rb"0|[1-9][0-9]*")

GENESIS_FIELDS = frozenset({"kind", "origin", "created_at"})
MEMORY_FIELDS = frozenset(
    {
        "kind",
        "space",
        "category",
        "content_hash",
        "valid_from",
        "valid_to",
        "recorded_at",
        "writer",
        "client",
        "session",
        "source",
        "derived_from",
        "tags",
    }
)
ARCHIVE_FIELDS = frozenset({"kind", "target", "recorded_at", "writer", "client", "session", "reason"})
REVISE_FIELDS = frozenset(
    {
        "kind",
        "target",
        "space",
        "category",
        "content_hash",
        "valid_from",
        "valid_to",
        "tags",
        "pinned",
        "recorded_at",
        "writer",
        "client",
        "session",
        "reason",
    }
)
RESTORE_FIELDS = frozenset({"kind", "target", "recorded_at", "writer", "client", "session", "reason"})
DOCUMENT_SOURCE_KINDS = ("file", "url", "upload")
DOCUMENT_FIELDS = frozenset(
    {
        "kind",
        "space",
        "title",
        "source_kind",
        "source_uri",
        "media_type",
        "raw_hash",
        "content_hash",
        "converter",
        "tags",
        "recorded_at",
        "writer",
        "client",
        "session",
    }
)
OPTIONAL_FIELDS = frozenset({"search_words"})
EXTERNAL_SOURCES = frozenset({"tool_output", "web", "file"})


class EntryError(ValueError):
    pass


def encode_body(body):
    try:
        text = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        return text.encode("utf-8")
    except (TypeError, ValueError, UnicodeEncodeError) as error:
        raise EntryError(f"cannot encode body: {error}") from error


def _reject_number(token):
    raise EntryError(f"non-integer number {token!r}")


def decode_body(raw):
    try:
        body = json.loads(
            raw.decode("utf-8"),
            parse_float=_reject_number,
            parse_constant=_reject_number,
        )
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise EntryError(f"invalid JSON body: {error}") from error
    if not isinstance(body, dict):
        raise EntryError("body must be a JSON object")
    if encode_body(body) != raw:
        raise EntryError("body is not in canonical encoding")
    return body


def wrap(body):
    payload = encode_body(body)
    entry_type = ENTRY_TYPE.encode("ascii")
    return b"%s%d %s %d %s" % (PAE_PREFIX, len(entry_type), entry_type, len(payload), payload)


def _take_length(data, start):
    end = data.find(b" ", start)
    if end < 0 or not DECIMAL_PATTERN.fullmatch(data[start:end]):
        raise EntryError("malformed PAE length")
    return int(data[start:end]), end + 1


def unwrap(entry):
    if not entry.startswith(PAE_PREFIX):
        raise EntryError("missing DSSEv1 prefix")
    type_length, cursor = _take_length(entry, len(PAE_PREFIX))
    entry_type = entry[cursor : cursor + type_length]
    cursor += type_length
    if len(entry_type) != type_length or entry[cursor : cursor + 1] != b" ":
        raise EntryError("malformed PAE type")
    body_length, cursor = _take_length(entry, cursor + 1)
    payload = entry[cursor:]
    if len(payload) != body_length:
        raise EntryError("PAE body length mismatch")
    if entry_type != ENTRY_TYPE.encode("ascii"):
        raise EntryError(f"unknown entry type {entry_type!r}")
    return decode_body(payload)


def now_timestamp():
    return datetime.now(timezone.utc).strftime(TIMESTAMP_FORMAT)


def _is_timestamp(value):
    if not isinstance(value, str) or not TIMESTAMP_PATTERN.fullmatch(value):
        return False
    try:
        datetime.strptime(value, TIMESTAMP_FORMAT)
    except ValueError:
        return False
    return True


def _is_date(value):
    if not isinstance(value, str) or not DATE_PATTERN.fullmatch(value):
        return False
    try:
        date.fromisoformat(value)
    except ValueError:
        return False
    return True


def _is_nonempty_text(value):
    return isinstance(value, str) and value != ""


def _is_position(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _require_fields(body, fields, optional=frozenset()):
    if set(body) - optional != fields:
        missing = sorted(fields - set(body))
        unknown = sorted(set(body) - fields - optional)
        raise EntryError(f"field mismatch: missing {missing}, unknown {unknown}")


def _validate_genesis(body):
    _require_fields(body, GENESIS_FIELDS)
    if not isinstance(body["origin"], str) or not ORIGIN_PATTERN.fullmatch(body["origin"]):
        raise EntryError("invalid origin")
    if not _is_timestamp(body["created_at"]):
        raise EntryError("invalid created_at")


def is_valid_instant(value):
    return _is_date(value) or _is_timestamp(value)


def instant_matches_window(as_of, valid_from, valid_to):
    if valid_from is not None:
        if _is_date(as_of) and _is_timestamp(valid_from):
            if as_of < valid_from[:10]:
                return False
        elif _is_timestamp(as_of) and _is_date(valid_from):
            if as_of < f"{valid_from}T00:00:00.000000Z":
                return False
        elif as_of < valid_from:
            return False
    if valid_to is not None:
        if _is_date(as_of) and _is_timestamp(valid_to):
            if as_of >= valid_to[:10]:
                return False
        elif _is_timestamp(as_of) and _is_date(valid_to):
            if as_of >= f"{valid_to}T00:00:00.000000Z":
                return False
        elif as_of >= valid_to:
            return False
    return True


def _validate_valid_time(valid_from, valid_to):
    for value in (valid_from, valid_to):
        if value is not None and not is_valid_instant(value):
            raise EntryError(f"invalid valid time {value!r}")
    if valid_from is not None and valid_to is not None:
        if _is_date(valid_from) != _is_date(valid_to):
            raise EntryError("valid_from and valid_to must use the same format")
        if not valid_from < valid_to:
            raise EntryError("valid_from must be before valid_to")


def _validate_search_words(body):
    if "search_words" not in body:
        return
    words = body["search_words"]
    if not isinstance(words, list) or not words or not all(_is_nonempty_text(word) for word in words) or words != sorted(set(words)):
        raise EntryError("search_words must be a non-empty sorted list of unique non-empty strings")


def _validate_memory(body, position):
    _require_fields(body, MEMORY_FIELDS, OPTIONAL_FIELDS)
    _validate_search_words(body)
    for name in ("space", "category"):
        if not _is_nonempty_text(body[name]):
            raise EntryError(f"{name} must be a non-empty string")
    if not isinstance(body["content_hash"], str) or not HEX32_PATTERN.fullmatch(body["content_hash"]):
        raise EntryError("content_hash must be 64 lowercase hex characters")
    _validate_valid_time(body["valid_from"], body["valid_to"])
    _validate_actor(body)
    if body["source"] not in SOURCES:
        raise EntryError("invalid source")
    derived = body["derived_from"]
    if not isinstance(derived, list) or not all(_is_position(item) for item in derived):
        raise EntryError("derived_from must be a list of positions")
    if derived != sorted(set(derived)) or (derived and derived[-1] >= position):
        raise EntryError("derived_from must be ascending, unique, and earlier than this entry")
    tags = body["tags"]
    if not isinstance(tags, list) or not all(_is_nonempty_text(tag) for tag in tags) or tags != sorted(set(tags)):
        raise EntryError("tags must be a sorted list of unique non-empty strings")


def _validate_actor(body):
    if not _is_timestamp(body["recorded_at"]):
        raise EntryError("invalid recorded_at")
    if body["writer"] not in WRITERS:
        raise EntryError("invalid writer")
    if body["client"] is not None and not isinstance(body["client"], str):
        raise EntryError("client must be a string or null")
    if not _is_nonempty_text(body["session"]):
        raise EntryError("session must be a non-empty string")


def _validate_archive(body, position):
    _require_fields(body, ARCHIVE_FIELDS)
    _validate_actor(body)
    if not _is_position(body["target"]) or not 0 < body["target"] < position:
        raise EntryError("archive target must be an earlier entry")
    if body["reason"] is not None and not isinstance(body["reason"], str):
        raise EntryError("reason must be a string or null")


def _validate_revise(body, position):
    _require_fields(body, REVISE_FIELDS, OPTIONAL_FIELDS)
    _validate_search_words(body)
    if not _is_position(body["target"]) or not 0 < body["target"] < position:
        raise EntryError("revise target must be an earlier entry")
    for name in ("space", "category"):
        if not _is_nonempty_text(body[name]):
            raise EntryError(f"{name} must be a non-empty string")
    if not isinstance(body["content_hash"], str) or not HEX32_PATTERN.fullmatch(body["content_hash"]):
        raise EntryError("content_hash must be 64 lowercase hex characters")
    _validate_valid_time(body["valid_from"], body["valid_to"])
    tags = body["tags"]
    if not isinstance(tags, list) or not all(_is_nonempty_text(tag) for tag in tags) or tags != sorted(set(tags)):
        raise EntryError("tags must be a sorted list of unique non-empty strings")
    if not isinstance(body["pinned"], bool):
        raise EntryError("pinned must be a boolean")
    _validate_actor(body)
    if body["reason"] is not None and not isinstance(body["reason"], str):
        raise EntryError("reason must be a string or null")


def _validate_restore(body, position):
    _require_fields(body, RESTORE_FIELDS)
    _validate_actor(body)
    if not _is_position(body["target"]) or not 0 < body["target"] < position:
        raise EntryError("restore target must be an earlier entry")
    if body["reason"] is not None and not isinstance(body["reason"], str):
        raise EntryError("reason must be a string or null")


def _validate_document(body):
    _require_fields(body, DOCUMENT_FIELDS)
    for name in ("space", "title", "source_uri", "media_type", "converter"):
        if not _is_nonempty_text(body[name]):
            raise EntryError(f"{name} must be a non-empty string")
    if body["source_kind"] not in DOCUMENT_SOURCE_KINDS:
        raise EntryError("invalid source_kind")
    for hash_field in ("raw_hash", "content_hash"):
        if not isinstance(body[hash_field], str) or not HEX32_PATTERN.fullmatch(body[hash_field]):
            raise EntryError(f"{hash_field} must be 64 lowercase hex characters")
    tags = body["tags"]
    if not isinstance(tags, list) or not all(_is_nonempty_text(tag) for tag in tags) or tags != sorted(set(tags)):
        raise EntryError("tags must be a sorted list of unique non-empty strings")
    _validate_actor(body)


def validate(body, position):
    kind = body.get("kind")
    if position == 0:
        if kind != "genesis":
            raise EntryError("position 0 must be genesis")
        _validate_genesis(body)
    elif kind == "memory":
        _validate_memory(body, position)
    elif kind == "archive":
        _validate_archive(body, position)
    elif kind == "revise":
        _validate_revise(body, position)
    elif kind == "restore":
        _validate_restore(body, position)
    elif kind == "document":
        _validate_document(body)
    else:
        raise EntryError(f"unknown or misplaced kind {kind!r}")


def content_hash(salt, content):
    return hashlib.sha256(salt + content).hexdigest()


def genesis_body(origin, created_at):
    return {"kind": "genesis", "origin": origin, "created_at": created_at}


def origin_of(source):
    return "external" if source in EXTERNAL_SOURCES else "own"


def _with_search_words(body, words):
    return body | {"search_words": sorted(set(words))} if words else body


def memory_body(
    *, space, category, digest, valid_from, valid_to, recorded_at, writer, client, session, source, derived_from, tags, search_words=()
):
    body = {
        "kind": "memory",
        "space": space,
        "category": category,
        "content_hash": digest,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "recorded_at": recorded_at,
        "writer": writer,
        "client": client,
        "session": session,
        "source": source,
        "derived_from": list(derived_from),
        "tags": sorted(set(tags)),
    }
    return _with_search_words(body, search_words)


def archive_body(*, target, recorded_at, writer, client, session, reason):
    return {
        "kind": "archive",
        "target": target,
        "recorded_at": recorded_at,
        "writer": writer,
        "client": client,
        "session": session,
        "reason": reason,
    }


def revise_body(
    *,
    target,
    space,
    category,
    digest,
    valid_from,
    valid_to,
    tags,
    pinned,
    recorded_at,
    writer,
    client,
    session,
    reason,
    search_words=(),
):
    body = {
        "kind": "revise",
        "target": target,
        "space": space,
        "category": category,
        "content_hash": digest,
        "valid_from": valid_from,
        "valid_to": valid_to,
        "tags": sorted(set(tags)),
        "pinned": bool(pinned),
        "recorded_at": recorded_at,
        "writer": writer,
        "client": client,
        "session": session,
        "reason": reason,
    }
    return _with_search_words(body, search_words)


def restore_body(*, target, recorded_at, writer, client, session, reason):
    return {
        "kind": "restore",
        "target": target,
        "recorded_at": recorded_at,
        "writer": writer,
        "client": client,
        "session": session,
        "reason": reason,
    }


def document_body(
    *,
    space,
    title,
    source_kind,
    source_uri,
    media_type,
    raw_hash,
    digest,
    converter,
    tags,
    recorded_at,
    writer,
    client,
    session,
):
    return {
        "kind": "document",
        "space": space,
        "title": title,
        "source_kind": source_kind,
        "source_uri": source_uri,
        "media_type": media_type,
        "raw_hash": raw_hash,
        "content_hash": digest,
        "converter": converter,
        "tags": sorted(set(tags)),
        "recorded_at": recorded_at,
        "writer": writer,
        "client": client,
        "session": session,
    }
