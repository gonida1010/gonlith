# 문서를 제목·문단·줄·문장 경계로만 나누어 검색용 조각을 만드는 규칙 (docs/design.md §8.2)
import re
from typing import NamedTuple

RULES_VERSION = "2"
HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
TABLE_RULE_RE = re.compile(r"^\|?\s*:?-+:?\s*(\|\s*:?-+:?\s*)*\|?$")
LIST_ITEM_RE = re.compile(r"^\s*(?:[-*+•]|\d+[.)])\s")
SENTENCE_END_RE = re.compile(r"[.!?。！？…][\"'”’)\]]*(?=\s|$)")
SECTION, PARAGRAPH, LINE, SENTENCE, WRAPPED, WORD = 5, 4, 3, 2, 1, 0


class Unit(NamedTuple):
    start: int
    end: int
    boundary: int
    path: tuple
    lead: str


def chunker_name(settings):
    config = settings["ingest"]
    return f"{RULES_VERSION}:{int(config['chunk_max_chars'])}:{int(bool(config['contextual_headers']))}"


def _units(markdown):
    units, stack, fence, table, offset, boundary, prose_open = [], [], None, None, 0, SECTION, False
    bare_heading = None

    def keep_bare_heading(next_level):
        if bare_heading is not None and next_level <= len(bare_heading.path):
            units.append(bare_heading)

    for line in markdown.splitlines(keepends=True):
        start, offset = offset, offset + len(line)
        body = line.rstrip()
        if not body:
            boundary, table, prose_open = max(boundary, PARAGRAPH), None, False
            continue
        mark = FENCE_RE.match(body)
        heading = HEADING_RE.match(body.strip()) if fence is None else None
        if heading:
            level = len(heading.group(1))
            stack = [entry for entry in stack if entry[0] < level]
            keep_bare_heading(len(stack) + 1)
            stack.append((level, heading.group(2)))
            bare_heading = Unit(start, start + len(body), SECTION, tuple(name for _, name in stack), "")
            boundary, table, prose_open = SECTION, None, False
            continue
        bare_heading = None
        path = tuple(name for _, name in stack)
        is_row = fence is None and body.lstrip().startswith("|")
        if fence is not None or mark or is_row:
            lead = ""
            if is_row:
                if table is None:
                    table = [body]
                elif len(table) == 1:
                    table.append(body if TABLE_RULE_RE.match(body.strip()) else "")
                elif table[1]:
                    lead = f"{table[0]}\n{table[1]}\n"
            units.append(Unit(start, start + len(body), boundary, path, lead))
            if mark and fence is None:
                fence = mark.group(1)
            elif mark and body.strip().startswith(fence) and not body.strip().strip(fence[0]):
                fence = None
            boundary, prose_open = LINE, False
            table = table if is_row else None
            continue
        table = None
        if prose_open and boundary == LINE and not LIST_ITEM_RE.match(body):
            boundary = WRAPPED
        ends = [match.end() for match in SENTENCE_END_RE.finditer(body)]
        prose_open = not ends or ends[-1] < len(body)
        cursor = 0
        for end in [*ends, len(body)]:
            if body[cursor:end].strip():
                begin = cursor + len(body[cursor:end]) - len(body[cursor:end].lstrip()) if cursor else 0
                units.append(Unit(start + begin, start + end, boundary, path, ""))
                boundary = SENTENCE
            cursor = end
        boundary = LINE
    keep_bare_heading(0)
    return units


def _split_long(unit, markdown, size):
    pieces, start, boundary = [], unit.start, unit.boundary
    while unit.end - start > size:
        cut = max(markdown.rfind(" ", start + 1, start + size + 1), markdown.rfind("\t", start + 1, start + size + 1))
        cut = cut if cut > start else start + size
        pieces.append(Unit(start, cut, boundary, unit.path, unit.lead))
        start, boundary = cut + (markdown[cut] in " \t"), WORD
    pieces.append(Unit(start, unit.end, boundary, unit.path, unit.lead))
    return pieces


def _pack(units, size):
    if units[-1].end - units[0].start <= size:
        return [units]
    strongest = max(unit.boundary for unit in units[1:])
    parts = [[units[0]]]
    for unit in units[1:]:
        if unit.boundary == strongest:
            parts.append([])
        parts[-1].append(unit)
    packed = []
    for part in parts:
        for group in _pack(part, size):
            if packed and group[-1].end - packed[-1][0].start <= size:
                packed[-1] = packed[-1] + group
            else:
                packed.append(group)
    return packed


def chunk_markdown(title, markdown, *, max_chars, contextual_headers=True):
    sections = []
    for unit in _units(markdown):
        if unit.boundary == SECTION or not sections:
            sections.append([])
        sections[-1].append(unit)
    chunks = []
    for section in sections:
        path = " > ".join([title, *[name for name in section[0].path if name != title]])
        prefix = f"[{path}]\n" if contextual_headers else ""
        size = max(max_chars - len(prefix), max_chars // 2)
        pieces = [piece for unit in section for piece in (_split_long(unit, markdown, size) if unit.end - unit.start > size else [unit])]
        for group in _pack(pieces, size):
            body = group[0].lead + markdown[group[0].start : group[-1].end]
            chunks.append({"chunk_index": len(chunks), "heading_path": path, "raw_text": body, "text": prefix + body})
    return chunks
