# 문서 수집(md·txt·pdf·docx·HTML·URL SSRF 방어), 스캔 PDF 감지, Contextual Chunking A/B, MCP ingest·Tasks, 웹 업로드를 확인하는 시험 (docs/design.md §8)
import io
import zipfile

import anyio
from mcp import Client
from pypdf import PdfWriter
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith.cli import app as cli_app
from gonlith.config import load_settings
from gonlith.ingest import IngestError, chunk_markdown, validate_url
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
    chunks = chunk_markdown("설계 문서", md, max_chars=200, overlap_chars=20, contextual_headers=True)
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
