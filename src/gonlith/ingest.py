# 문서 수집기: 파일·웹(SSRF 차단) 수집, md/txt/pdf/docx/HTML→Markdown 변환, 스캔 PDF 감지(docling 유도), Contextual Chunking, 원본 해시 보관 (docs/design.md §8.2, §8.3)
from datetime import datetime, timezone
import hashlib
import io
import ipaddress
import json
import mimetypes
import os
from pathlib import Path
import re
import shutil
import socket
import subprocess
import tempfile
from urllib.parse import urlparse
import urllib.request

from gonlith import entries

HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*$")
HTML_TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
SRT_TIME_RE = re.compile(r"^(\d{2}:\d{2}:\d{2})[,.]\d{3}\s*-->\s*(\d{2}:\d{2}:\d{2})[,.]\d{3}")
VTT_VOICE_RE = re.compile(r"<v(?:\.[^>\s]+)?\s+([^>]+)>", re.IGNORECASE)
INLINE_TAG_RE = re.compile(r"<[^>]+>")
AUDIO_EXTENSIONS = frozenset({".wav", ".mp3", ".m4a", ".flac", ".ogg", ".webm"})
CER_STRIP_RE = re.compile(r"[\s\.,!\?;:\-\"'()\[\]{}]+")
PROBLEMS_SCHEMA = """
CREATE TABLE IF NOT EXISTS ingest_problems (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_uri TEXT NOT NULL,
    reason TEXT NOT NULL,
    needs_ocr INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


class IngestError(ValueError):
    pass


def sha256_hex(data):
    return hashlib.sha256(data).hexdigest()


def is_url(source):
    parsed = urlparse(str(source).strip())
    return parsed.scheme.lower() in ("http", "https") and bool(parsed.netloc)


def is_audio_source(source_uri, media_type=None):
    ext = Path(urlparse(source_uri).path if is_url(source_uri) else source_uri).suffix.lower()
    if ext in AUDIO_EXTENSIONS:
        return True
    return bool(media_type and media_type.startswith("audio/"))


def compute_cer(reference, hypothesis):
    ref = CER_STRIP_RE.sub("", reference.strip())
    hyp = CER_STRIP_RE.sub("", hypothesis.strip())
    if not ref:
        return 0.0 if not hyp else 1.0
    prev = list(range(len(hyp) + 1))
    for i, rc in enumerate(ref, start=1):
        curr = [i] + [0] * len(hyp)
        for j, hc in enumerate(hyp, start=1):
            cost = 0 if rc == hc else 1
            curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
        prev = curr
    return round(prev[-1] / len(ref), 4)


def _check_host_not_private(hostname):
    if not hostname:
        raise IngestError("URL must include a hostname")
    try:
        infos = socket.getaddrinfo(hostname, None, type=socket.SOCK_STREAM)
    except OSError as error:
        raise IngestError(f"cannot resolve hostname {hostname!r}: {error}") from error
    if not infos:
        raise IngestError(f"hostname {hostname!r} resolved to no addresses")
    for info in infos:
        ip_text = info[4][0].split("%")[0]
        addr = ipaddress.ip_address(ip_text)
        if (
            addr.is_private
            or addr.is_loopback
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_reserved
            or addr.is_unspecified
        ):
            raise IngestError(f"blocked private or non-public address {ip_text} for host {hostname!r}")


def validate_url(url, *, block_private_networks=True):
    parsed = urlparse(url.strip())
    scheme = parsed.scheme.lower()
    if scheme not in ("http", "https"):
        raise IngestError(f"only http and https URLs are allowed, got {scheme!r}")
    if not parsed.hostname:
        raise IngestError("URL is missing a hostname")
    if block_private_networks:
        _check_host_not_private(parsed.hostname)
    return parsed


def fetch_url(url, settings):
    ingest_cfg = settings["ingest"]
    block_private = bool(ingest_cfg["block_private_networks"])
    validate_url(url, block_private_networks=block_private)
    max_bytes = int(ingest_cfg["web_max_bytes"])
    timeout = float(ingest_cfg["web_timeout_seconds"])

    class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):
            validate_url(newurl, block_private_networks=block_private)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(SafeRedirectHandler)
    request = urllib.request.Request(url, headers={"User-Agent": "Gonlith/0.1 (+https://github.com/gonida1010/gonlith)"})
    try:
        with opener.open(request, timeout=timeout) as response:
            final_url = response.geturl()
            validate_url(final_url, block_private_networks=block_private)
            chunks = []
            total = 0
            while True:
                piece = response.read(65536)
                if not piece:
                    break
                total += len(piece)
                if total > max_bytes:
                    raise IngestError(f"web page exceeds max size ({max_bytes} bytes)")
                chunks.append(piece)
            content_type = response.headers.get_content_type() or "text/html"
            return b"".join(chunks), content_type, final_url
    except IngestError:
        raise
    except Exception as error:
        raise IngestError(f"failed to fetch URL {url!r}: {error}") from error


def store_blob(home, settings, raw_bytes):
    digest = sha256_hex(raw_bytes)
    blobs_dir = Path(home) / settings["ingest"]["blobs_dir"]
    blobs_dir.mkdir(parents=True, exist_ok=True)
    target = blobs_dir / digest
    if not target.is_file():
        fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=blobs_dir)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(raw_bytes)
            os.replace(tmp_name, target)
        except BaseException:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
    return digest, target


def _first_markdown_heading(text):
    for line in text.splitlines():
        match = HEADING_RE.match(line.strip())
        if match:
            return match.group(2).strip()
    return None


def _html_title(html_text):
    match = HTML_TITLE_RE.search(html_text)
    if not match:
        return None
    return re.sub(r"\s+", " ", match.group(1)).strip() or None


def _convert_pdf_with_docling(raw_bytes, filename, docling_command):
    executable = shutil.which(docling_command)
    if not executable:
        raise IngestError(
            f"docling command {docling_command!r} was not found; install docling in a separate environment or set ingest.docling_command"
        )
    with tempfile.TemporaryDirectory() as td:
        in_path = Path(td) / (Path(filename).name or "document.pdf")
        out_dir = Path(td) / "out"
        out_dir.mkdir()
        in_path.write_bytes(raw_bytes)
        proc = subprocess.run(
            [executable, str(in_path), "--to", "md", "--output", str(out_dir)],
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        if proc.returncode != 0:
            raise IngestError(f"docling failed: {(proc.stderr or proc.stdout).strip()}")
        md_files = sorted(out_dir.glob("*.md"))
        if not md_files:
            raise IngestError("docling produced no markdown output")
        return md_files[0].read_text(encoding="utf-8")


def _extract_pdf(raw_bytes, filename, settings, *, use_ocr=False):
    if use_ocr:
        markdown = _convert_pdf_with_docling(raw_bytes, filename, settings["ingest"]["docling_command"])
        return {
            "markdown": markdown.strip(),
            "title": _first_markdown_heading(markdown) or Path(filename).stem or "document",
            "converter": "docling",
            "media_type": "application/pdf",
            "needs_ocr": False,
            "page_count": None,
            "chars_per_page": None,
        }
    import pypdf

    reader = pypdf.PdfReader(io.BytesIO(raw_bytes))
    pages = []
    for index, page in enumerate(reader.pages, start=1):
        text = (page.extract_text() or "").strip()
        if text:
            pages.append(f"## Page {index}\n\n{text}")
    page_count = max(len(reader.pages), 1)
    total_chars = sum(len(p) for p in pages)
    chars_per_page = round(total_chars / page_count, 2)
    threshold = float(settings["ingest"]["pdf_min_chars_per_page"])
    needs_ocr = chars_per_page < threshold
    meta_title = getattr(reader.metadata, "title", None) if reader.metadata else None
    title = (meta_title.strip() if isinstance(meta_title, str) and meta_title.strip() else None) or Path(filename).stem or "document"
    markdown = "\n\n".join(pages).strip()
    return {
        "markdown": markdown,
        "title": title,
        "converter": f"pypdf:{pypdf.__version__}",
        "media_type": "application/pdf",
        "needs_ocr": needs_ocr,
        "page_count": page_count,
        "chars_per_page": chars_per_page,
    }


def _extract_office(raw_bytes, filename, media_type):
    from importlib.metadata import version as pkg_version
    from markitdown import MarkItDown

    ext = Path(filename).suffix.lower() or ".docx"
    converter = MarkItDown()
    with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
        tmp.write(raw_bytes)
        tmp_path = Path(tmp.name)
    try:
        result = converter.convert(str(tmp_path))
    finally:
        if tmp_path.exists():
            tmp_path.unlink()
    markdown = (result.text_content or "").strip()
    title = _first_markdown_heading(markdown) or Path(filename).stem or "document"
    return {
        "markdown": markdown,
        "title": title,
        "converter": f"markitdown:{pkg_version('markitdown')}",
        "media_type": media_type,
        "needs_ocr": False,
        "page_count": None,
        "chars_per_page": None,
    }


def _extract_html(raw_bytes, source_uri):
    import trafilatura

    html_text = raw_bytes.decode("utf-8", errors="replace")
    extracted = trafilatura.extract(html_text, output_format="markdown", include_tables=True, include_links=False)
    if not extracted or not extracted.strip():
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(html_text, "html.parser")
        for tag in soup(["script", "style", "noscript"]):
            tag.decompose()
        extracted = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())
    title = _html_title(html_text) or _first_markdown_heading(extracted or "") or urlparse(source_uri).netloc or Path(source_uri).stem or "webpage"
    return {
        "markdown": (extracted or "").strip(),
        "title": title,
        "converter": f"trafilatura:{trafilatura.__version__}",
        "media_type": "text/html",
        "needs_ocr": False,
        "page_count": None,
        "chars_per_page": None,
    }


def _clean_cue_text(raw_lines):
    joined = " ".join(line.strip() for line in raw_lines if line.strip())
    voice_match = VTT_VOICE_RE.search(joined)
    speaker = voice_match.group(1).strip() if voice_match else None
    cleaned = INLINE_TAG_RE.sub("", joined).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    if speaker and cleaned and not cleaned.startswith(f"{speaker}:"):
        return f"**{speaker}:** {cleaned}"
    return cleaned


def _extract_subtitle_cues(text, *, is_vtt=False):
    blocks = re.split(r"\r?\n\s*\r?\n", text.lstrip("\ufeff").strip())
    lines = []
    for block in blocks:
        raw_lines = [line.rstrip() for line in block.splitlines() if line.strip()]
        if not raw_lines:
            continue
        first = raw_lines[0].strip()
        if is_vtt and (first.startswith("WEBVTT") or first.startswith("NOTE") or first.startswith("STYLE")):
            continue
        time_idx = next((idx for idx, line in enumerate(raw_lines) if SRT_TIME_RE.match(line.strip())), None)
        if time_idx is None:
            continue
        match = SRT_TIME_RE.match(raw_lines[time_idx].strip())
        timestamp = match.group(1)
        body = _clean_cue_text(raw_lines[time_idx + 1 :])
        if body:
            lines.append(f"- [{timestamp}] {body}")
    return "\n".join(lines).strip()


def _extract_srt(raw_bytes, filename):
    text = raw_bytes.decode("utf-8", errors="replace")
    body = _extract_subtitle_cues(text, is_vtt=False)
    title = Path(filename).stem or "transcript"
    markdown = f"# {title}\n\n{body}".strip() if body else ""
    return {
        "markdown": markdown,
        "title": title,
        "converter": "srt",
        "media_type": "application/x-subrip",
        "needs_ocr": False,
        "page_count": None,
        "chars_per_page": None,
    }


def _extract_vtt(raw_bytes, filename):
    text = raw_bytes.decode("utf-8", errors="replace")
    body = _extract_subtitle_cues(text, is_vtt=True)
    title = Path(filename).stem or "transcript"
    markdown = f"# {title}\n\n{body}".strip() if body else ""
    return {
        "markdown": markdown,
        "title": title,
        "converter": "vtt",
        "media_type": "text/vtt",
        "needs_ocr": False,
        "page_count": None,
        "chars_per_page": None,
    }


def _format_epoch(ts):
    if isinstance(ts, (int, float)) and ts > 0:
        return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%d %H:%M")
    if isinstance(ts, str) and ts.strip():
        return ts.strip()[:16].replace("T", " ")
    return ""


def _parse_chatgpt_conversation(conv):
    mapping = conv.get("mapping")
    if not isinstance(mapping, dict):
        return None
    title = (conv.get("title") or "Untitled Conversation").strip()
    turns = []
    for node in mapping.values():
        msg = node.get("message") if isinstance(node, dict) else None
        if not isinstance(msg, dict):
            continue
        author = msg.get("author") or {}
        role = author.get("role") or "unknown"
        if role == "system":
            continue
        content = msg.get("content") or {}
        parts = content.get("parts") if isinstance(content, dict) else None
        if isinstance(parts, list):
            text = "\n".join(str(p).strip() for p in parts if isinstance(p, str) and p.strip())
        elif isinstance(content.get("text"), str):
            text = content["text"].strip()
        else:
            text = ""
        if text:
            turns.append((msg.get("create_time") or 0, role, text))
    turns.sort(key=lambda item: item[0])
    if not turns:
        return None
    lines = [f"## {title}", ""]
    for ts, role, text in turns:
        stamp = _format_epoch(ts)
        prefix = f"[{stamp}] " if stamp else ""
        lines.append(f"### {prefix}{role}")
        lines.append("")
        lines.append(text)
        lines.append("")
    return "\n".join(lines).strip()


def _parse_claude_conversation(conv):
    messages = conv.get("chat_messages")
    if not isinstance(messages, list):
        return None
    title = (conv.get("name") or "Untitled Conversation").strip()
    lines = [f"## {title}", ""]
    count = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        sender = msg.get("sender") or msg.get("role") or "unknown"
        text = msg.get("text")
        if not isinstance(text, str) or not text.strip():
            blocks = msg.get("content")
            if isinstance(blocks, list):
                text = "\n".join(
                    b.get("text", "").strip()
                    for b in blocks
                    if isinstance(b, dict) and isinstance(b.get("text"), str) and b.get("text", "").strip()
                )
            else:
                text = ""
        text = text.strip()
        if not text:
            continue
        stamp = _format_epoch(msg.get("created_at"))
        prefix = f"[{stamp}] " if stamp else ""
        lines.append(f"### {prefix}{sender}")
        lines.append("")
        lines.append(text)
        lines.append("")
        count += 1
    return "\n".join(lines).strip() if count else None


def _parse_generic_chat(obj):
    messages = obj.get("messages")
    if not isinstance(messages, list):
        return None
    title = (obj.get("title") or obj.get("name") or "Conversation").strip()
    lines = [f"## {title}", ""]
    count = 0
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        role = msg.get("role") or msg.get("speaker") or msg.get("sender") or "unknown"
        text = msg.get("content") if isinstance(msg.get("content"), str) else msg.get("text", "")
        text = text.strip() if isinstance(text, str) else ""
        if not text:
            continue
        lines.append(f"### {role}")
        lines.append("")
        lines.append(text)
        lines.append("")
        count += 1
    return "\n".join(lines).strip() if count else None


def _extract_chat_export_json(raw_bytes, filename):
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise IngestError(f"invalid JSON chat export: {error}") from error
    items = data if isinstance(data, list) else [data]
    sections = []
    detected_kind = None
    for item in items:
        if not isinstance(item, dict):
            continue
        if "mapping" in item:
            parsed = _parse_chatgpt_conversation(item)
            if parsed:
                detected_kind = detected_kind or "chatgpt"
                sections.append(parsed)
        elif "chat_messages" in item:
            parsed = _parse_claude_conversation(item)
            if parsed:
                detected_kind = detected_kind or "claude"
                sections.append(parsed)
        elif "messages" in item:
            parsed = _parse_generic_chat(item)
            if parsed:
                detected_kind = detected_kind or "generic"
                sections.append(parsed)
    if not sections:
        raise IngestError("unsupported JSON structure (expected ChatGPT, Claude, or messages chat export)")
    title = Path(filename).stem or "chat-export"
    markdown = f"# {title}\n\n" + "\n\n".join(sections)
    return {
        "markdown": markdown.strip(),
        "title": title,
        "converter": f"chat_export:{detected_kind}",
        "media_type": "application/json",
        "needs_ocr": False,
        "page_count": None,
        "chars_per_page": None,
    }


def _extract_audio(raw_bytes, filename, settings):
    voice_cfg = settings["voice"]
    command = voice_cfg["asr_command"]
    model_path = voice_cfg["asr_model_path"]
    language = voice_cfg["language"]
    executable = shutil.which(command)
    if not executable:
        raise IngestError(
            f"local ASR command {command!r} was not found; install whisper.cpp (whisper-cli) and configure voice.asr_command/voice.asr_model_path"
        )
    if not model_path or not Path(model_path).expanduser().is_file():
        raise IngestError(
            f"voice.asr_model_path {model_path!r} does not exist; set a local whisper.cpp GGML model path in config.toml"
        )
    ext = Path(filename).suffix.lower() or ".wav"
    with tempfile.TemporaryDirectory() as td:
        in_path = Path(td) / (Path(filename).name or f"audio{ext}")
        out_prefix = Path(td) / "transcript"
        in_path.write_bytes(raw_bytes)
        proc = subprocess.run(
            [executable, "-m", str(Path(model_path).expanduser()), "-l", language, "-f", str(in_path), "-osrt", "-of", str(out_prefix)],
            capture_output=True,
            text=True,
            timeout=600,
            check=False,
        )
        if proc.returncode != 0:
            raise IngestError(f"local ASR failed: {(proc.stderr or proc.stdout).strip()}")
        srt_path = Path(f"{out_prefix}.srt")
        if srt_path.is_file():
            parsed = _extract_srt(srt_path.read_bytes(), filename)
            markdown = parsed["markdown"]
        else:
            raw_text = (proc.stdout or "").strip()
            title = Path(filename).stem or "audio-transcript"
            markdown = f"# {title}\n\n{raw_text}".strip() if raw_text else ""
    title = Path(filename).stem or "audio-transcript"
    return {
        "markdown": markdown,
        "title": title,
        "converter": "whisper.cpp",
        "media_type": f"audio/{ext.lstrip('.')}",
        "needs_ocr": False,
        "page_count": None,
        "chars_per_page": None,
    }


def extract_markdown(raw_bytes, source_uri, settings, *, media_type=None, use_ocr=False):
    ext = Path(urlparse(source_uri).path if is_url(source_uri) else source_uri).suffix.lower()
    guessed = media_type or mimetypes.guess_type(source_uri)[0] or "application/octet-stream"
    if ext == ".srt" or guessed == "application/x-subrip":
        return _extract_srt(raw_bytes, source_uri)
    if ext == ".vtt" or guessed == "text/vtt":
        return _extract_vtt(raw_bytes, source_uri)
    if ext == ".json" or guessed == "application/json":
        return _extract_chat_export_json(raw_bytes, source_uri)
    if is_audio_source(source_uri, guessed):
        return _extract_audio(raw_bytes, source_uri, settings)
    if ext in (".md", ".markdown", ".txt") or guessed in ("text/markdown", "text/plain"):
        text = raw_bytes.decode("utf-8", errors="replace").strip()
        title = _first_markdown_heading(text) or Path(source_uri).stem or "document"
        return {
            "markdown": text,
            "title": title,
            "converter": "plain",
            "media_type": "text/markdown" if ext in (".md", ".markdown") else "text/plain",
            "needs_ocr": False,
            "page_count": None,
            "chars_per_page": None,
        }
    if ext == ".pdf" or guessed == "application/pdf":
        return _extract_pdf(raw_bytes, source_uri, settings, use_ocr=use_ocr)
    if ext in (".docx", ".pptx", ".xlsx") or "officedocument" in guessed:
        return _extract_office(raw_bytes, source_uri, guessed)
    if ext in (".html", ".htm") or "html" in guessed or is_url(source_uri):
        return _extract_html(raw_bytes, source_uri)
    raise IngestError(f"unsupported document format: {ext or guessed}")


def _split_text_segments(text, max_chars, overlap_chars):
    if len(text) <= max_chars:
        return [text]
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    segments, current = [], ""
    for para in paragraphs:
        if len(para) > max_chars:
            if current:
                segments.append(current)
                current = ""
            step = max(1, max_chars - overlap_chars)
            for start in range(0, len(para), step):
                piece = para[start : start + max_chars].strip()
                if piece:
                    segments.append(piece)
                if start + max_chars >= len(para):
                    break
            continue
        candidate = f"{current}\n\n{para}" if current else para
        if len(candidate) <= max_chars:
            current = candidate
        else:
            if current:
                segments.append(current)
            tail = current[-overlap_chars:].strip() if overlap_chars and current else ""
            current = f"{tail}\n\n{para}".strip() if tail and len(tail) + len(para) + 2 <= max_chars else para
    if current:
        segments.append(current)
    return segments


def chunk_markdown(title, markdown, *, max_chars=1200, overlap_chars=150, contextual_headers=True):
    sections = []
    heading_stack = []
    buf = []

    def flush():
        body = "\n".join(buf).strip()
        buf.clear()
        if not body:
            return
        path_parts = [title, *[h for _, h in heading_stack if h != title]]
        sections.append((" > ".join(path_parts), body))

    for line in markdown.splitlines():
        match = HEADING_RE.match(line.strip())
        if match:
            flush()
            level = len(match.group(1))
            heading = match.group(2).strip()
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, heading))
        else:
            buf.append(line)
    flush()

    if not sections and markdown.strip():
        sections.append((title, markdown.strip()))

    chunks = []
    for heading_path, body in sections:
        prefix = f"[{heading_path}]\n" if contextual_headers else ""
        budget = max(200, max_chars - len(prefix))
        for seg in _split_text_segments(body, budget, min(overlap_chars, budget // 3)):
            chunks.append(
                {
                    "chunk_index": len(chunks),
                    "heading_path": heading_path,
                    "raw_text": seg,
                    "text": f"{prefix}{seg}",
                }
            )
    return chunks


class IngestProblemStore:
    def __init__(self, connection):
        self.connection = connection
        self.connection.executescript(PROBLEMS_SCHEMA)

    def record(self, source_uri, reason, *, needs_ocr=False):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute(
                "INSERT INTO ingest_problems(source_uri, reason, needs_ocr, created_at) VALUES (?, ?, ?, ?)",
                (source_uri, reason, 1 if needs_ocr else 0, entries.now_timestamp()),
            )
            problem_id = cursor.lastrowid
            cursor.execute("COMMIT")
            return problem_id
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def list_all(self):
        rows = self.connection.execute(
            "SELECT id, source_uri, reason, needs_ocr, created_at FROM ingest_problems ORDER BY id DESC"
        ).fetchall()
        return [
            {
                "id": row[0],
                "source_uri": row[1],
                "reason": row[2],
                "needs_ocr": bool(row[3]),
                "created_at": row[4],
            }
            for row in rows
        ]

    def clear(self, source_uri):
        if self.connection.execute("SELECT 1 FROM ingest_problems WHERE source_uri = ?", (source_uri,)).fetchone() is None:
            return
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM ingest_problems WHERE source_uri = ?", (source_uri,))
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise

    def resolve(self, problem_id):
        cursor = self.connection.cursor()
        cursor.execute("BEGIN IMMEDIATE")
        try:
            cursor.execute("DELETE FROM ingest_problems WHERE id = ?", (problem_id,))
            cursor.execute("COMMIT")
        except BaseException:
            cursor.execute("ROLLBACK")
            raise
