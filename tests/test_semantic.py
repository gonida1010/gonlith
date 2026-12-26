# 의미 검색의 모델 변환·설치 검증, 순위, 색인 대기 보완, 휴지통·수정 반영, 백그라운드 색인, 켜기·끄기를 확인하는 시험 (docs/design.md §9)
import hashlib
import json
import re
import shutil
import sqlite3
import time
from pathlib import Path

import numpy as np
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith import semantic
from gonlith.cli import app as cli_app
from gonlith.config import WEIGHTS_FILE, load_settings, semantic_installed, semantic_model_dir, semantic_removal_marker
from gonlith.service import MemoryService
from gonlith.setup import probe_stdio_server
from gonlith.watch import BackgroundWorker, create_backup, list_backups
from gonlith.web import create_web_app

CONCEPTS = (
    ("피해야", "음식", "땅콩", "알레르기", "allergic"),
    ("사는", "거주지", "마포구", "산다"),
    ("직업", "교사", "일한다"),
    ("자동차", "전기차", "몰고"),
)
MODEL_CACHE = Path(__file__).resolve().parent.parent / "eval" / ".cache" / "models"


class ConceptEncoder:
    calls = 0

    def __init__(self, *_args):
        pass

    def _vectors(self, text):
        rows = []
        for word in re.findall(r"\w+", text):
            vector = np.full(len(CONCEPTS) + 1, 0.01, dtype=np.float32)
            vector[next((i for i, names in enumerate(CONCEPTS) if any(n in word for n in names)), len(CONCEPTS))] = 1
            rows.append(vector / np.linalg.norm(vector))
        return np.stack(rows)

    def encode_query(self, text):
        return self._vectors(text)

    def encode_documents(self, texts):
        type(self).calls += len(texts)
        return [self._vectors(text) for text in texts]


@pytest.fixture
def settings(home):
    return load_settings(home)


@pytest.fixture
def enabled(home, settings, monkeypatch):
    monkeypatch.setattr(semantic, "Encoder", ConceptEncoder)
    monkeypatch.setattr(ConceptEncoder, "calls", 0)
    folder = semantic_model_dir(home, settings)
    folder.mkdir(parents=True)
    (folder / "weights.bin").write_bytes(b"fake")
    return folder


@pytest.fixture
def service(home, settings, enabled):
    opened = MemoryService(home, settings, session="semantic")
    yield opened
    opened.close()


def save(service, content, **overrides):
    return service.remember(content, **dict(dict(category="fact", source="conversation", client="test"), **overrides))["id"]


def ids(found):
    return [item["id"] for item in found["results"]]


def stored_vectors(home, settings):
    with sqlite3.connect(home / settings["semantic"]["database_file"]) as connection:
        return connection.execute("SELECT COUNT(*) FROM vectors").fetchone()[0]


def test_finds_a_memory_that_shares_no_words_with_the_question(service):
    save(service, "배우자는 초등학교 교사로 일한다")
    peanut = save(service, "땅콩 알레르기가 있다")
    save(service, "전기차를 몰고 있다")
    found = service.search("피해야 하는 음식", limit=3)
    assert ids(found)[0] == peanut
    assert found["ranking"] == "semantic"
    assert len(service.search("피해야 하는 음식", limit=1)["results"]) == 1


def test_without_a_model_search_stays_keyword_only_and_creates_no_vector_file(home, settings):
    service = MemoryService(home, settings, session="plain")
    try:
        save(service, "땅콩 알레르기가 있다")
        assert service.search("피해야 하는 음식", limit=3)["results"] == []
        assert service.search("땅콩", limit=3)["ranking"] == "keyword"
        assert service.status()["semantic"] == {"enabled": False}
        assert not (home / settings["semantic"]["database_file"]).exists()
    finally:
        service.close()


def test_revised_trashed_and_restored_memories_are_ranked_by_their_current_text(service, home, settings):
    target = save(service, "땅콩 알레르기가 있다")
    other = save(service, "마포구에 산다")
    assert ids(service.search("피해야 하는 음식", limit=2))[0] == target
    service.revise(target, content="전기차를 몰고 있다", client="test")
    found = service.search("자동차", limit=2)
    assert ids(found)[0] == target and found["results"][0]["content"] == "전기차를 몰고 있다"
    service.forget(target, client="test")
    assert ids(service.search("자동차", limit=2)) == [other]
    service.embed_pending()
    assert stored_vectors(home, settings) == 1
    service.restore(target)
    assert ids(service.search("자동차", limit=2))[0] == target


def test_spaces_kinds_and_valid_time_still_filter_semantic_results(service):
    personal = save(service, "땅콩 알레르기가 있다")
    hidden = save(service, "allergic to shrimp", space="project-x")
    expired = save(service, "음식 알레르기 검사 예정", valid_to="2025-01-01")
    document = service.ingest_bytes("guide.md", "# 안내\n\n땅콩 음식 주의".encode(), client="test")["id"]
    everything = ids(service.search("피해야 하는 음식", limit=10))
    assert hidden not in everything and {personal, document} <= set(everything)
    assert hidden in ids(service.search("피해야 하는 음식", spaces=["project-x"], limit=10))
    assert ids(service.search("피해야 하는 음식", limit=10, kinds=["document"])) == [document]
    dated = ids(service.search("피해야 하는 음식", limit=10, as_of="2026-01-01"))
    assert personal in dated and expired not in dated and document not in dated


def test_pinned_memory_wins_only_between_near_equal_matches(service):
    first = save(service, "땅콩 알레르기")
    pinned = save(service, "allergic 음식")
    unrelated = save(service, "마포구에 산다")
    service.revise(pinned, pinned=True, client="test")
    service.revise(unrelated, pinned=True, client="test")
    assert ids(service.search("피해야 하는 음식", limit=3)) == [pinned, first, unrelated]


def test_scores_are_cosines_and_pinning_adds_exactly_the_configured_margin(service, settings):
    memory = save(service, "땅콩 알레르기")
    before = service.search("땅콩 알레르기", limit=1)["results"][0]["score"]
    assert before == pytest.approx(1.0, abs=0.01)
    service.revise(memory, pinned=True, client="test")
    after = service.search("땅콩 알레르기", limit=1)["results"][0]["score"]
    assert after - before == pytest.approx(settings["semantic"]["pinned_margin"])


def test_the_best_match_survives_a_small_limit_wherever_it_is_stored(service, settings):
    settings["semantic"]["scan_block_tokens"] = 1
    for text in ("마포구에 산다", "땅콩 알레르기", "전기차를 몰고 있다"):
        save(service, text)
    service.embed_pending()
    best = service.semantic_index().candidates("피해야 하는 음식", 1, lambda item: True)
    assert [item["text"] for item, _ in best] == ["땅콩 알레르기"]


def test_long_text_is_split_into_windows_without_losing_tokens():
    class Tokens:
        def encode(self, text):
            return type("Encoding", (), {"ids": [0, *range(100, 100 + len(text)), 1]})()

    encoder = object.__new__(semantic.Encoder)
    encoder.tokenizer, encoder.document_prefix, encoder.window_tokens = Tokens(), 7, 10
    windows = encoder._windows("x" * 25)
    assert all(len(window) <= 10 and window[:2] == [0, 7] and window[-1] == 1 for window in windows)
    assert [token for window in windows for token in window[2:-1]] == list(range(100, 125))
    assert encoder._windows("") == [[0, 7, 1]]


def test_items_not_indexed_yet_are_still_found_by_keyword(home, settings, enabled):
    settings["semantic"]["search_budget_seconds"] = 0.0
    settings["semantic"]["embed_batch_chars"] = 1
    service = MemoryService(home, settings, session="partial")
    try:
        old = save(service, "계약서는 서랍에 있다")
        save(service, "마포구에 산다")
        save(service, "전기차를 몰고 있다")
        assert old in ids(service.search("계약서", limit=3))
        assert service.semantic_status() == {"enabled": True, "indexed": 1, "total": 3}
        service.search("계약서", limit=3)
        service.search("계약서", limit=3)
        assert service.semantic_status()["indexed"] == 3
        assert ids(service.search("계약서", limit=3)).count(old) == 1
    finally:
        service.close()


def test_vectors_are_reused_by_other_processes_and_stay_out_of_backups(service, home, settings):
    save(service, "땅콩 알레르기가 있다")
    service.embed_pending()
    assert ConceptEncoder.calls == 1
    second = MemoryService(home, settings, session="other")
    try:
        assert len(second.search("피해야 하는 음식", limit=1)["results"]) == 1
    finally:
        second.close()
    assert ConceptEncoder.calls == 1
    create_backup(home, service.store.connection, settings)
    with sqlite3.connect(home / settings["storage"]["backups_dir"] / list_backups(home, settings)[0]["name"]) as backup:
        assert "vectors" not in {row[0] for row in backup.execute("SELECT name FROM sqlite_master")}


def test_server_and_its_worker_can_create_the_vector_file_at_the_same_time(home, settings, enabled):
    for _ in range(4):
        (home / settings["semantic"]["database_file"]).unlink(missing_ok=True)
        assert probe_stdio_server(home)["ok"]


def test_background_worker_indexes_without_any_search_or_watched_folder(service, home, settings):
    settings["watch"]["lease_ttl_seconds"] = 0.6
    save(service, "땅콩 알레르기가 있다")
    worker = BackgroundWorker(home, settings)
    worker.start()
    try:
        for expected in (1, 2):
            deadline = time.monotonic() + 10
            while service.semantic_status()["indexed"] < expected and time.monotonic() < deadline:
                time.sleep(0.05)
            assert service.semantic_status()["indexed"] == expected
            save(service, f"마포구에 산다 {expected}")
    finally:
        worker.stop()


def test_management_search_ignores_documents_and_caps_semantic_results(service, settings):
    memory = save(service, "땅콩 알레르기가 있다")
    for index in range(settings["search"]["default_limit"] + 3):
        save(service, f"마포구에 산다 {index}")
    service.ingest_bytes("guide.md", "# 안내\n\n땅콩 음식 주의".encode(), client="test")
    listed = service.list_memories(query="피해야 하는 음식")["items"]
    assert listed[0]["id"] == memory
    assert len(listed) == settings["search"]["default_limit"]


def test_management_keyword_search_survives_matching_documents(home, settings):
    service = MemoryService(home, settings, session="plain")
    try:
        memory = save(service, "땅콩 알레르기가 있다")
        service.ingest_bytes("guide.md", "# 안내\n\n땅콩 주의".encode(), client="test")
        assert [item["id"] for item in service.list_memories(query="땅콩")["items"]] == [memory]
    finally:
        service.close()


def tiny_model(folder):
    source = folder / "tiny" / "r1"
    source.mkdir(parents=True)
    weights = np.array([[1.0, -2.0], [0.5, 0.25]], dtype=np.float32)
    raw = (weights.view("<u4") >> 16).astype("<u2").tobytes()
    header = json.dumps({"w": {"dtype": "BF16", "shape": [2, 2], "data_offsets": [0, len(raw)]}}).encode()
    (source / "model.safetensors").write_bytes(len(header).to_bytes(8, "little") + header + raw)
    rule = {"file": "model.safetensors", "tensor": "w", "transpose": True, "axis": 0}
    graph = b"graph"
    recipe = {
        "id": "tiny",
        "revision": "r1",
        "files": [
            {
                "path": "model.safetensors",
                "size": (source / "model.safetensors").stat().st_size,
                "sha256": hashlib.sha256((source / "model.safetensors").read_bytes()).hexdigest(),
            }
        ],
        "weights_bytes": 32,
        "weights": [dict(rule, kind="int8", offset=0, bytes=4), dict(rule, kind="int8_scale", offset=16, bytes=8)],
    }
    recipe["weights_sha256"] = semantic.build_weights(recipe, source, folder / "expected.bin")
    assets = folder / "assets"
    assets.mkdir()
    (assets / "graph.onnx").write_bytes(graph)
    return recipe, assets, weights


@pytest.fixture
def tiny(tmp_path_factory, settings, monkeypatch):
    folder = tmp_path_factory.mktemp("model")
    recipe, assets, weights = tiny_model(folder)
    monkeypatch.setattr(semantic, "load_recipe", lambda _settings: (recipe, assets))
    settings["semantic"]["base_url"] = folder.as_uri() + "/{id}/{revision}/{path}"
    return recipe, weights


def test_install_converts_official_weights_and_leaves_only_what_is_needed(home, settings, tiny):
    _, weights = tiny
    seen = []
    folder = semantic.install_model(home, settings, lambda done, total: seen.append((done, total)))
    data = (folder / "weights.bin").read_bytes()
    restored = np.frombuffer(data[:4], np.int8).reshape(2, 2) * np.frombuffer(data[16:24], np.float32)
    assert np.allclose(restored, weights.T, atol=np.abs(weights).max() / 127)
    assert seen[-1][0] == seen[-1][1] > 0
    assert sorted(p.name for p in folder.iterdir()) == ["graph.onnx", "weights.bin"]
    assert semantic_installed(home, settings)


@pytest.mark.parametrize("broken", ["download", "conversion"])
def test_a_checksum_mismatch_installs_nothing(home, settings, tiny, broken):
    recipe, _ = tiny
    if broken == "download":
        recipe["files"][0]["sha256"] = "0" * 64
    else:
        recipe["weights_sha256"] = "0" * 64
    with pytest.raises(semantic.SemanticError):
        semantic.install_model(home, settings)
    assert not semantic_installed(home, settings)
    assert list((home / settings["semantic"]["models_dir"]).iterdir()) == []


def test_turning_it_on_and_off_from_the_management_ui(home, settings, tiny, monkeypatch):
    monkeypatch.setattr(semantic, "Encoder", ConceptEncoder)
    settings["watch"]["background"] = False
    app = create_web_app(home, settings, host="127.0.0.1", port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.post("/api/semantic").status_code == 401
        client.get(f"/auth?token={app.state.launch_token}")
        assert client.get("/api/semantic").json()["enabled"] is False
        client.post("/api/memories", json={"content": "땅콩 알레르기가 있다"})
        assert client.post("/api/semantic").status_code == 202
        deadline = time.monotonic() + 10
        while client.get("/api/semantic").json()["install"]["running"] and time.monotonic() < deadline:
            time.sleep(0.02)
        assert client.get("/api/semantic").json()["enabled"] is True
        listed = client.get("/api/memories", params={"query": "피해야 하는 음식"}).json()
        assert "땅콩" in json.dumps(listed, ensure_ascii=False)
        assert client.delete("/api/semantic").json() == {"enabled": False}
        assert not (home / settings["semantic"]["database_file"]).exists()
        assert client.get("/api/status").json()["active"] == 1


def test_turning_it_off_works_while_another_program_holds_the_files(home, settings, tiny, monkeypatch):
    semantic.install_model(home, settings)
    database = home / settings["semantic"]["database_file"]
    database.write_bytes(b"vectors")
    folder = semantic_model_dir(home, settings)
    real_rmtree, real_unlink = shutil.rmtree, Path.unlink

    def busy_unlink(path, missing_ok=False):
        if path.name.startswith(database.name):
            raise PermissionError("in use")
        real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(semantic, "FILE_BUSY_ERRORS", (PermissionError,))
    monkeypatch.setattr(shutil, "rmtree", lambda path, **_: None if Path(path) == folder else real_rmtree(path, **_))
    monkeypatch.setattr(Path, "unlink", busy_unlink)
    semantic.remove_model(home, settings)
    assert (folder / WEIGHTS_FILE).is_file() and not semantic_installed(home, settings)
    with pytest.raises(semantic.SemanticError, match="still in use"):
        semantic.install_model(home, settings)
    monkeypatch.setattr(shutil, "rmtree", real_rmtree)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    MemoryService(home, settings, session="cleanup").close()
    worker = BackgroundWorker(home, settings)
    worker.start()
    deadline = time.monotonic() + 10
    while semantic_removal_marker(home, settings).exists() and time.monotonic() < deadline:
        time.sleep(0.02)
    worker.stop()
    assert not folder.exists() and not database.exists()
    semantic.install_model(home, settings)
    assert semantic_installed(home, settings)


def test_failed_install_is_reported_in_the_management_ui(home, settings, tiny):
    recipe, _ = tiny
    recipe["files"][0]["sha256"] = "0" * 64
    settings["watch"]["background"] = False
    app = create_web_app(home, settings, host="127.0.0.1", port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        client.get(f"/auth?token={app.state.launch_token}")
        client.post("/api/semantic")
        deadline = time.monotonic() + 10
        while client.get("/api/semantic").json()["install"]["running"] and time.monotonic() < deadline:
            time.sleep(0.02)
        state = client.get("/api/semantic").json()
        assert state["enabled"] is False and "checksum" in state["install"]["error"]


def test_real_model_end_to_end_through_the_cli(home):
    recipe, _ = semantic.load_recipe(load_settings(home))
    source = MODEL_CACHE / recipe["id"] / recipe["revision"]
    if not all((source / entry["path"]).is_file() for entry in recipe["files"]):
        pytest.skip("model files are not in eval/.cache (scripts/fetch_eval_datasets.py --registry eval/models.toml)")
    url = MODEL_CACHE.as_uri() + "/{id}/{revision}/{path}"
    (home / "config.toml").write_text(f'[semantic]\nbase_url = "{url}"\n', encoding="utf-8")
    service = MemoryService(home, load_settings(home), session="real")
    try:
        for text in ("배우자는 초등학교 교사로 일한다", "땅콩 알레르기가 있다", "The user's parents live in Daegu", "가" * 6000):
            save(service, text)
    finally:
        service.close()
    runner = CliRunner()
    assert "4 text(s) indexed" in runner.invoke(cli_app, ["semantic", "on"]).output
    assert runner.invoke(cli_app, ["semantic", "status"]).output.startswith("on: 4/4")
    for question, answer in (("피해야 하는 음식", "땅콩"), ("부모님 사시는 곳", "Daegu"), ("아내나 남편 직업", "교사")):
        assert answer in runner.invoke(cli_app, ["search", question, "--limit", "1"]).output
    service = MemoryService(home, load_settings(home), session="real")
    try:
        save(service, "배우자는 회사원이다")
        found = service.suggestions()["similar"]
        assert [(pair["older"]["content"], pair["newer"]["content"]) for pair in found] == [
            ("배우자는 초등학교 교사로 일한다", "배우자는 회사원이다")
        ]
    finally:
        service.close()
    assert runner.invoke(cli_app, ["semantic", "off"]).exit_code == 0
    assert runner.invoke(cli_app, ["semantic", "status"]).output.strip() == "off"
