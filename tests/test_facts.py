# 대화에서 사실 후보를 뽑아 정리함에서 골라 저장하는 흐름을 가짜 로컬 AI 서버로 확인하는 시험 (docs/design.md §8.5)
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest
from starlette.testclient import TestClient

from gonlith.config import load_settings
from gonlith.facts import FactsError, conversation_parts, extract_facts, installed_models
from gonlith.service import MemoryService, ServiceError
from gonlith.web import create_web_app

CHAT = {"title": "여행", "messages": [{"role": "user", "content": "나 5월에 부산 가"}, {"role": "assistant", "content": "밀면을 추천해요"}]}


@pytest.fixture
def ai(home):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def _send(self, status, body):
            data = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self):
            self._send(200, {"data": [{"id": "small"}, {"id": "big"}]})

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            self.server.asked.append(body)
            answer = self.server.answers.pop(0) if self.server.answers else self.server.default
            self._send(500 if answer is None else 200, {"choices": [{"message": {"content": answer}}]})

    server = HTTPServer(("127.0.0.1", 0), Handler)
    server.asked, server.answers = [], []
    server.default = json.dumps({"facts": ["사용자는 5월에 부산에 간다.", " AI는 밀면을\n추천했다. ", ""]}, ensure_ascii=False)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    home.mkdir(parents=True, exist_ok=True)
    (home / "config.toml").write_text(f'[local_ai]\nbase_url = "http://127.0.0.1:{server.server_port}/v1"\n', encoding="utf-8")
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def service(ai, home):
    opened = MemoryService(home, load_settings(home), session="test")
    yield opened
    opened.close()


def add_chat(service, name="trip.json"):
    return service.ingest_bytes(name, json.dumps(CHAT, ensure_ascii=False).encode())["id"]


def extract(service, document, **options):
    return extract_facts(service.home, service.settings, document, service.conversation(document)["content"], "small", **options)


def waiting(service):
    return [fact["content"] for group in service.suggestions()["facts"] for fact in group["facts"]]


def test_parts_keep_every_character_and_never_mix_two_conversations():
    text = "# 내보내기\n\n## 첫째\n\n### user\n\n" + "가나 다라. " * 60 + "\n\n### assistant\n\n네\n\n## 둘째\n\n### user\n\n" + "마" * 450
    parts = [part for _, part in conversation_parts(text, 200)]
    assert all(len(part) <= 200 for part in parts)
    assert "".join("".join(parts).split()).endswith("마" * 450) and "".join(parts).count("가나") == 60
    assert not any("첫째" in part and "둘째" in part for part in parts)
    assert len(conversation_parts("## 첫째\n\n가\n\n## 둘째\n\n나", 200)) == 2
    assert conversation_parts("# 제목만\n\n## 빈 대화", 200) == []


def test_facts_carry_the_day_of_the_conversation(service, ai):
    turn = "### [{}] user\n\n{}\n\n"
    text = "## 가\n\n" + turn.format("2026-12-10 09:00", "하나") + turn.format("2026-12-10 10:00", "둘") + turn.format("2026-12-11 09:00", "셋" * 250)
    text += "## 나\n\n### user\n\n날짜 없음"
    parts = conversation_parts(text, 200)
    assert [day for day, _ in parts] == ["2026-12-10", "2026-12-11", "2026-12-11", None]
    assert "하나" in parts[0][1] and "둘" in parts[0][1]
    document = service.ingest_bytes("dated.json", json.dumps({"name": "생신", "chat_messages": [{"sender": "human", "text": "어제 생신", "created_at": "2026-12-10T09:00:00Z"}]}).encode())["id"]
    extract(service, document)
    assert waiting(service)[0] == "[2026-12-10] 사용자는 5월에 부산에 간다."
    assert "2026-12-10, a Thursday" in ai.asked[0]["messages"][0]["content"]


def test_nothing_is_saved_until_the_user_chooses(service, ai):
    document = add_chat(service)
    assert extract(service, document) == {"parts": 1, "failed": 0, "found": 2}
    assert ai.asked[0]["model"] == "small" and "나 5월에 부산 가" in ai.asked[0]["messages"][0]["content"]
    assert waiting(service) == ["사용자는 5월에 부산에 간다.", "AI는 밀면을 추천했다."]
    assert not service.state.memories

    group = service.suggestions()["facts"][0]
    outcome = service.resolve_facts(document, [group["facts"][0]["id"]])
    memory = service.state.memories[outcome["saved"][0]]
    assert outcome["skipped"] == 1 and len(service.state.memories) == 1
    assert memory["derived_from"] == [document] and memory["origin"] == "external" and memory["writer"] == "human"
    assert waiting(service) == []
    with pytest.raises(ServiceError):
        service.resolve_facts(document, [group["facts"][1]["id"]])


def test_reading_again_does_not_bring_back_handled_facts(service):
    document = add_chat(service)
    extract(service, document)
    service.resolve_facts(document, [])
    extract(service, document)
    assert waiting(service) == [] and not service.state.memories


def test_facts_of_a_trashed_conversation_are_hidden_and_plain_notes_are_refused(service):
    document = add_chat(service)
    extract(service, document)
    service.forget(document, client="test")
    assert waiting(service) == []
    note = service.ingest_bytes("note.md", "# 메모\n\n내용".encode())["id"]
    assert service.history()["events"][0]["preview"] == "메모"
    for refused in (document, note):
        with pytest.raises(ServiceError):
            service.conversation(refused)


def test_a_failed_part_is_counted_and_a_dead_ai_stops_early(service, ai):
    service.settings["facts"]["part_max_chars"] = 30
    document = add_chat(service)
    seen = []
    ai.answers = ["not json"]
    result = extract(service, document, progress=lambda done, total: seen.append((done, total)))
    assert result["failed"] == 1 and result["parts"] == len(seen) > 1 and waiting(service)
    ai.default, ai.asked[:] = None, []
    with pytest.raises(FactsError):
        extract(service, document)
    assert len(ai.asked) == 2


def test_models_are_listed_and_a_missing_ai_gives_an_empty_list(service, ai):
    assert installed_models(service.settings) == ["big", "small"]
    service.settings["local_ai"]["base_url"] = "http://127.0.0.1:9/v1"
    assert installed_models(service.settings) == []


def test_whole_flow_over_http(ai, home):
    app = create_web_app(home, load_settings(home), host="127.0.0.1", port=8765, extra_allowed_hosts=("testserver",))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/facts").status_code == 401
        client.get(f"/auth?token={app.state.launch_token}")
        body = json.dumps(CHAT, ensure_ascii=False).encode()
        document = client.post("/api/documents/upload?filename=trip.json", content=body).json()["id"]
        assert client.get("/api/documents").json()["documents"][0]["conversation"] is True
        assert client.get("/api/facts?models=1").json()["models"] == ["big", "small"]
        assert client.post(f"/api/documents/{document}/facts", json={"model": ""}).status_code == 400
        assert client.post(f"/api/documents/{document}/facts", json={"model": "small"}).status_code == 202
        for _ in range(100):
            run = client.get("/api/facts").json()["run"]
            if not run["running"]:
                break
            time.sleep(0.05)
        assert run["error"] is None and run["found"] == 2 and run["document"] == document
        facts = client.get("/api/suggestions").json()["facts"][0]["facts"]
        saved = client.post(f"/api/documents/{document}/facts/resolve", json={"ids": [facts[0]["id"]]}).json()
        assert len(saved["saved"]) == 1 and client.get("/api/suggestions").json()["facts"] == []
        ai.default = None
        client.post(f"/api/documents/{document}/facts", json={"model": "small"})
        for _ in range(100):
            run = client.get("/api/facts").json()["run"]
            if not run["running"]:
                break
            time.sleep(0.05)
        assert "did not answer" in run["error"]
