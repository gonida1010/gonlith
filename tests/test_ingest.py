# 문서 수집(md·txt·pdf·docx·HTML·URL SSRF 방어), 스캔 PDF 감지, Contextual Chunking A/B, MCP ingest·Tasks, 웹 업로드를 확인하는 시험 (docs/design.md §8)
import io
import os
import sys
import zipfile

import anyio
from mcp import Client
from pypdf import PdfWriter
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith.cli import app as cli_app
from gonlith.config import load_settings
from gonlith.chunking import chunk_markdown
from gonlith.ingest import IngestError, validate_url
from gonlith.server import build_server
from gonlith.service import MemoryService, ServiceError
from gonlith.web import create_web_app


def _make_blank_pdf_bytes():
    writer = PdfWriter()
    writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _make_text_pdf_bytes(text):
    content = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode("latin-1")
    objects = [
        b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n",
        b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n",
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n",
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n",
        f"5 0 obj << /Length {len(content)} >> stream\n".encode("ascii") + content + b"\nendstream endobj\n",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii"))
    return bytes(out)


def _make_minimal_docx_bytes(paragraph_text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            "[Content_Types].xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>",
        )
        zf.writestr(
            "_rels/.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>",
        )
        zf.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            f"<w:body><w:p><w:r><w:t>{paragraph_text}</w:t></w:r></w:p></w:body></w:document>",
        )
    return buf.getvalue()


def test_contextual_chunking_preserves_heading_hierarchy():
    md = "# 설계 문서\n\n## 검색 전략\n\n### 한국어 처리\n\n2-gram과 BM25F 가중치를 결합한다.\n\n## 저장소\n\nSQLite WAL 모드를 사용한다.\n"
    chunks = chunk_markdown("설계 문서", md, max_chars=200, contextual_headers=True)
    assert len(chunks) == 2
    assert chunks[0]["heading_path"] == "설계 문서 > 검색 전략 > 한국어 처리"
    assert chunks[0]["text"].startswith("[설계 문서 > 검색 전략 > 한국어 처리]\n")
    assert chunks[1]["heading_path"] == "설계 문서 > 저장소"


def test_ssrf_blocks_private_loopback_and_non_http_urls():
    for bad in ("file:///etc/passwd", "ftp://example.com/a.txt", "http://127.0.0.1:8765/", "http://169.254.169.254/latest/meta-data/"):
        with pytest.raises(IngestError):
            validate_url(bad, block_private_networks=True)


def test_ingest_md_pdf_docx_html_search_mirror_and_laundering(tmp_path, home):
    settings = load_settings(home)
    service = MemoryService(home, settings, session="ing-1")
    try:
        md_file = tmp_path / "rag_guide.md"
        md_file.write_text("# 한국어 RAG 가이드\n\n## 평가 방법\n\nBelebele과 Ko-StrategyQA로 Recall@5를 측정한다.\n", encoding="utf-8")
        md_out = service.ingest_file(md_file, tags=["RAG"])
        assert md_out["duplicate"] is False and md_out["chunks"] >= 1
        assert (home / "blobs" / md_out["raw_hash"]).is_file()
        assert service.ingest_file(md_file)["duplicate"] is True

        txt_pdf = tmp_path / "sample.pdf"
        txt_pdf.write_bytes(_make_text_pdf_bytes("Gonlith PDF retrieval benchmark document with sufficient text density for parsing"))
        pdf_out = service.ingest_file(txt_pdf)
        assert pdf_out["needs_ocr"] is False and pdf_out["converter"].startswith("pypdf:")

        scan_pdf = tmp_path / "scanned.pdf"
        scan_pdf.write_bytes(_make_blank_pdf_bytes())
        with pytest.raises(ServiceError) as exc:
            service.ingest_file(scan_pdf)
        assert "docling" in str(exc.value).lower()
        assert any(p["needs_ocr"] for p in service.problems_store.list_all())

        docx_file = tmp_path / "meeting.docx"
        docx_file.write_bytes(_make_minimal_docx_bytes("분기 제품 로드맵 결정 사항은 MCP Apps 우선 적용이다."))
        docx_out = service.ingest_file(docx_file)
        assert docx_out["converter"].startswith("markitdown:")

        html_file = tmp_path / "article.html"
        html_file.write_text(
            "<html><head><title>웹 기사</title></head><body><article><h1>웹 기사</h1><p>트래필라투라 본문 추출 시험 문장입니다.</p></article></body></html>",
            encoding="utf-8",
        )
        html_out = service.ingest_file(html_file)
        assert html_out["converter"].startswith("trafilatura:")

        found_doc = service.search("한국어 RAG 평가", limit=5, kinds=["document"])
        assert found_doc["results"][0]["id"] == md_out["id"]
        assert found_doc["results"][0]["origin"] == "external"

        laundered = service.remember("RAG 평가는 Belebele을 쓴다", category="fact", source="conversation", client="agent")
        assert laundered["laundering_suspected"] is True and md_out["id"] in laundered["derived_from"]

        mirrored_docs = list((home / "mirror" / "personal" / "documents").glob("*.md"))
        assert len(mirrored_docs) == 4

        service.forget(md_out["id"], client="web-ui")
        assert service.search("Belebele", limit=5, kinds=["document"])["results"] == []
        service.restore(md_out["id"], client="web-ui")
        assert service.search("Belebele", limit=5, kinds=["document"])["results"][0]["id"] == md_out["id"]
    finally:
        service.close()


def test_mcp_ingest_tool_cli_add_and_web_upload(tmp_path, home):
    settings = load_settings(home)
    note = tmp_path / "cli_doc.md"
    note.write_text("# CLI 수집 문서\n\nCLI에서 바로 색인된 내용입니다.\n", encoding="utf-8")

    runner = CliRunner()
    added = runner.invoke(cli_app, ["add", str(note), "--json"])
    assert added.exit_code == 0 and '"chunks": 1' in added.stdout

    service = MemoryService(home, settings, session="mcp-ing")
    server = build_server(service, settings)
    try:
        async def steps():
            async with Client(server) as client:
                file2 = tmp_path / "mcp_doc.txt"
                file2.write_text("MCP ingest 도구로 넣은 문서입니다.", encoding="utf-8")
                ing = await client.call_tool("ingest", {"source": str(file2)})
                found = await client.call_tool("search", {"query": "MCP ingest", "kinds": ["document"]})
                return ing, found

        ing, found = anyio.run(steps)
        assert not ing.is_error and ing.structured_content["chunks"] == 1
        assert found.structured_content["results"][0]["origin"] == "external"
        assert "<<external-data" in "\n".join(b.text for b in found.content)
    finally:
        service.close()

    app = create_web_app(home, settings, host="127.0.0.1", port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get(f"/auth?token={app.state.launch_token}").status_code == 200
        up = client.post("/api/documents/upload?filename=dragged.md", content="# 드래그 문서\n\n웹에서 올린 자료".encode("utf-8"))
        assert up.status_code == 201 and up.json()["chunks"] == 1
        docs = client.get("/api/documents").json()
        assert len(docs["documents"]) == 3


def test_mcp_tasks_extension_exposes_task_lifecycle(tmp_path, home):
    from gonlith.server import GonlithTasksExtension

    settings = load_settings(home)
    service = MemoryService(home, settings, session="tasks-test")
    try:
        ext = GonlithTasksExtension(service.store.connection)
        task = ext.create_task("ingesting")
        ext.finish_task(task.task_id, "completed", {"id": 1, "chunks": 2}, status_message="completed")
        bindings = {b.method: b for b in ext.methods()}
        assert set(bindings) == {"tasks/get", "tasks/list", "tasks/result", "tasks/cancel"}

        async def check():
            listed = await bindings["tasks/list"].handler(None, bindings["tasks/list"].params_type())
            got = await bindings["tasks/get"].handler(None, bindings["tasks/get"].params_type(task_id=task.task_id))
            cancelled = await bindings["tasks/cancel"].handler(
                None, bindings["tasks/cancel"].params_type(task_id=task.task_id)
            )
            return listed, got, cancelled

        listed, got, cancelled = anyio.run(check)
        assert any(t.task_id == task.task_id for t in listed.tasks)
        assert got.status == "completed"
        assert cancelled.status == "cancelled"
    finally:
        service.close()


def test_transcript_srt_vtt_and_ai_chat_exports_ingest_and_search(tmp_path, home):
    import json
    from gonlith.ingest import compute_cer

    settings = load_settings(home)
    service = MemoryService(home, settings, session="voice-1")
    try:
        srt = tmp_path / "meeting.srt"
        srt.write_text(
            "1\n00:00:01,000 --> 00:00:04,000\n김팀장: 다음 주 배포는 수요일로 확정합니다.\n\n"
            "2\n00:00:05,000 --> 00:00:08,000\n이개발: <i>롤백 절차</i>도 문서화하겠습니다.\n",
            encoding="utf-8",
        )
        srt_out = service.ingest_file(srt)
        assert srt_out["converter"] == "srt" and srt_out["chunks"] >= 1

        vtt = tmp_path / "standup.vtt"
        vtt.write_text(
            "WEBVTT\n\nNOTE ignore this comment\n\n"
            "00:00:02.000 --> 00:00:06.000 align:start\n<v 박기획>검색 화면에 필터를 추가합시다.</v>\n",
            encoding="utf-8",
        )
        vtt_out = service.ingest_file(vtt)
        assert vtt_out["converter"] == "vtt"

        chatgpt_json = tmp_path / "chatgpt_export.json"
        chatgpt_json.write_text(
            json.dumps(
                [
                    {
                        "title": "PostgreSQL 인덱스 논의",
                        "mapping": {
                            "n1": {
                                "message": {
                                    "author": {"role": "user"},
                                    "create_time": 1764000000,
                                    "content": {"parts": ["부분 인덱스 장점이 뭐야?"]},
                                }
                            },
                            "n2": {
                                "message": {
                                    "author": {"role": "assistant"},
                                    "create_time": 1764000010,
                                    "content": {"parts": ["조건부 행만 색인해 디스크와 쓰기 비용을 줄입니다."]},
                                }
                            },
                        },
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cg_out = service.ingest_file(chatgpt_json)
        assert cg_out["converter"] == "chat_export:chatgpt"

        claude_json = tmp_path / "claude_export.json"
        claude_json.write_text(
            json.dumps(
                [
                    {
                        "name": "로컬 백업 전략",
                        "chat_messages": [
                            {"sender": "human", "text": "SQLite 백업은 어떻게 해?", "created_at": "2026-12-01T10:00:00Z"},
                            {"sender": "assistant", "text": "VACUUM INTO로 온라인 스냅샷을 만듭니다.", "created_at": "2026-12-01T10:00:05Z"},
                        ],
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        cl_out = service.ingest_file(claude_json)
        assert cl_out["converter"] == "chat_export:claude"

        assert service.search("수요일 롤백", limit=5, kinds=["document"])["results"][0]["id"] == srt_out["id"]
        assert service.search("박기획 필터", limit=5, kinds=["document"])["results"][0]["id"] == vtt_out["id"]
        assert service.search("부분 인덱스", limit=5, kinds=["document"])["results"][0]["id"] == cg_out["id"]
        assert service.search("VACUUM 스냅샷", limit=5, kinds=["document"])["results"][0]["id"] == cl_out["id"]

        assert compute_cer("안녕하세요 반갑습니다", "안녕하세요 반갑습니다") == 0.0
        assert 0.0 < compute_cer("안녕하세요 반갑습니다", "안녕하세요 반갑습니당") < 0.2
    finally:
        service.close()


def test_audio_ingest_uses_local_asr_adapter_and_does_not_keep_audio_blob_by_default(tmp_path, home):
    script = tmp_path / "fake_whisper.py"
    script.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "out = sys.argv[sys.argv.index('-of') + 1]\n"
        "text = '1\\n00:00:00,000 --> 00:00:03,000\\n음성 메모: 내일 오후 세 시 치과 예약.\\n'\n"
        "Path(out + '.srt').write_text(text, encoding='utf-8')\n"
        "sys.stdout.buffer.write(text.encode('utf-8'))\n",
        encoding="utf-8",
    )
    if os.name == "nt":
        fake_asr = tmp_path / "fake-whisper.cmd"
        fake_asr.write_text(f'@"{sys.executable}" "{script}" %*\n', encoding="utf-8")
    else:
        fake_asr = tmp_path / "fake-whisper"
        fake_asr.write_text(f'#!/bin/sh\nexec "{sys.executable}" "{script}" "$@"\n', encoding="utf-8")
        fake_asr.chmod(0o755)
    fake_model = tmp_path / "ggml-dummy.bin"
    fake_model.write_bytes(b"model")
    audio_file = tmp_path / "memo.wav"
    audio_file.write_bytes(b"RIFF\x00\x00\x00\x00WAVEfmt ")

    settings = load_settings(home)
    settings["voice"]["asr_command"] = str(fake_asr)
    settings["voice"]["asr_model_path"] = str(fake_model)
    service = MemoryService(home, settings, session="voice-2")
    try:
        out = service.ingest_file(audio_file)
        assert out["converter"] == "whisper.cpp"
        assert not (home / "blobs" / out["raw_hash"]).exists()
        assert service.search("치과 예약", limit=5, kinds=["document"])["results"][0]["id"] == out["id"]

        kept = service.ingest_bytes("memo2.wav", b"RIFF\x01\x00\x00\x00WAVEfmt ", keep_audio=True)
        assert (home / "blobs" / kept["raw_hash"]).is_file()
    finally:
        service.close()
