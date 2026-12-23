# 정리함의 비슷한 기억 짝·기간 지난 기억·그대로 두기·완전 중복 자동 정리를 확인하는 시험 (docs/design.md §10.1)
import time

import numpy as np
import pytest
from starlette.testclient import TestClient

from gonlith.config import load_settings
from gonlith.semantic import SemanticIndex
from gonlith.service import MemoryService, ServiceError
from gonlith.watch import BackgroundWorker
from gonlith.web import create_web_app


class FakeMeaning:
    def __init__(self, service, scores):
        self.service, self.scores = service, scores

    def embed_pending(self, **_):
        return 0

    def pending(self):
        return []

    def candidates(self, *_):
        return []

    def progress(self):
        return {"indexed": 0, "total": 0}

    def close(self):
        pass

    def similarity(self, positions):
        order = sorted(positions, reverse=True)
        matrix = np.zeros((len(order), len(order)), dtype=np.float32)
        for row, left in enumerate(order):
            for column, right in enumerate(order):
                matrix[row, column] = 1.0 if left == right else self.scores.get(frozenset((left, right)), 0.1)
        return order, matrix, 0


def test_similarity_matches_a_plain_calculation_and_respects_the_token_budget(home):
    settings = load_settings(home)
    settings["semantic"]["scan_block_tokens"] = 3
    index = SemanticIndex(home, settings)
    random = np.random.default_rng(42)
    rows = [random.integers(-127, 128, size=(size, 8), dtype=np.int8) for size in (2, 5, 1, 4)]
    items = [{"kind": "memory", "position": n, "key": bytes([n]), "text": str(n)} for n in range(4)]
    index.set_items(items)
    index._cache = {item["key"]: row for item, row in zip(items, rows)}
    order, scores, skipped = index.similarity({0, 1, 2, 3})
    assert (order, skipped) == ([3, 2, 1, 0], 0)
    unit = [row / np.linalg.norm(row.astype(float), axis=1, keepdims=True) for row in rows]
    for row, left in enumerate(order):
        for column, right in enumerate(order):
            table = unit[left] @ unit[right].T
            assert scores[row, column] == pytest.approx((table.max(axis=1).mean() + table.max(axis=0).mean()) / 2, abs=1e-5)
    settings["tidy"]["max_tokens"] = 5
    assert index.similarity({0, 1, 2, 3})[0::2] == ([3, 2], 2)
    index.close()


@pytest.fixture
def settings(home):
    return load_settings(home)


@pytest.fixture
def service(home, settings):
    opened = MemoryService(home, settings, session="s1")
    yield opened
    opened.close()


def save(service, content, **overrides):
    fields = dict(category="fact", source="user_typed", client="test", writer="human")
    fields.update(overrides)
    return service.remember(content, **fields)["id"]


def meaning(service, monkeypatch, scores):
    fake = FakeMeaning(service, {frozenset(pair): score for pair, score in scores.items()})
    monkeypatch.setattr(service, "semantic_index", lambda: fake)


def pairs(service):
    return [(pair["older"]["id"], pair["newer"]["id"]) for pair in service.suggestions()["similar"]]


def test_only_mutually_nearest_pairs_above_the_threshold_are_shown(service, monkeypatch):
    a, b, c, d, e = (save(service, text) for text in ("가", "나", "다", "라", "마"))
    meaning(service, monkeypatch, {(a, b): 0.9, (b, c): 0.8, (d, e): 0.68})
    assert pairs(service) == [(a, b)]
    service.forget(a, client="test")
    assert pairs(service) == [(b, c)]


def test_the_later_edit_counts_as_the_recent_one(service, monkeypatch):
    a, b = save(service, "서울에 산다"), save(service, "부산에 산다")
    service.revise(a, content="대전에 산다")
    meaning(service, monkeypatch, {(a, b): 0.9})
    assert pairs(service) == [(b, a)]


def test_pairs_stay_within_a_space_except_for_shared_insights(service, settings, monkeypatch):
    a, b = save(service, "가"), save(service, "나", space="다른곳")
    c, d = save(service, "다", category="insight", space="여행"), save(service, "라", category="insight", space="출장")
    meaning(service, monkeypatch, {(a, b): 0.9, (c, d): 0.9})
    assert pairs(service) == [(c, d)]
    settings["insights"]["excluded_spaces"] = ["출장"]
    assert pairs(service) == []


def test_a_note_is_not_paired_with_what_it_was_made_from(service, monkeypatch):
    source = save(service, "핵심", category="insight", space="강릉")
    note = service.start_from_insights("여행", [source], space="강릉")["id"]
    meaning(service, monkeypatch, {(source, note): 0.95})
    assert pairs(service) == []


def test_keeping_both_hides_the_pair_until_a_text_changes(service, monkeypatch):
    a, b, c = save(service, "가"), save(service, "나"), save(service, "다")
    meaning(service, monkeypatch, {(a, b): 0.9, (b, c): 0.8})
    service.keep_suggestion(service.suggestions()["similar"][0]["key"])
    assert pairs(service) == [(b, c)]
    service.revise(a, content="가 바뀜")
    assert pairs(service) == [(b, a)]
    with pytest.raises(ServiceError):
        service.keep_suggestion("없는 제안")


def test_long_lists_are_capped_with_the_total(service, settings, monkeypatch):
    settings["tidy"]["show_limit"] = 1
    a, b, c, d = (save(service, text) for text in "가나다라")
    meaning(service, monkeypatch, {(a, b): 0.8, (c, d): 0.9})
    data = service.suggestions()
    assert [pair["older"]["id"] for pair in data["similar"]] == [c] and data["similar_total"] == 2


def test_merging_plain_memories_keeps_the_recent_kind_and_period(service):
    old = save(service, "회의는 화요일", tags=["회의"])
    new = save(service, "회의는 수요일", category="event", valid_from="2026-01-01", tags=["일정"])
    merged = service.get_memory(service.merge([old, new], "회의는 화요일에서 수요일로 바뀜")["id"])
    assert (merged["category"], merged["valid_from"], merged["tags"]) == ("event", "2026-01-01", ["일정", "회의"])
    assert service.unmerge(merged["id"])["restored"] == [old, new]


def test_expired_memories_are_suggested_and_can_be_kept(service):
    past = save(service, "헬스장 회원권", valid_to="2020-01-01")
    save(service, "정기권", valid_to="2999-01-01")
    save(service, "기한 없음")
    data = service.suggestions()
    assert [entry["item"]["id"] for entry in data["expired"]] == [past]
    assert data["meaning"]["enabled"] is False and data["similar"] == []
    service.keep_suggestion(data["expired"][0]["key"])
    assert service.suggestions()["expired"] == []
    service.revise(past, valid_to="2021-01-01")
    assert len(service.suggestions()["expired"]) == 1


def twins(service, **second):
    first, other = save(service, "같은 말", tags=["가"]), save(service, "다른 말", tags=["나"], **second)
    service.revise(other, content="같은  말")
    return first, other


def test_exact_duplicates_are_folded_into_one_and_undo_is_respected(service):
    first, other = twins(service)
    assert service.tidy_exact_duplicates() == [other]
    assert service.get_memory(first)["tags"] == ["가", "나"]
    service.restore(other)
    assert service.tidy_exact_duplicates() == []


def test_pinned_duplicates_survive(service):
    first, other = twins(service)
    service.revise(other, pinned=True)
    assert service.tidy_exact_duplicates() == [first]
    assert service.get_memory(other)["status"] == "active"


def test_two_pinned_duplicates_or_different_spaces_are_left_alone(service):
    first, other = twins(service)
    service.revise(first, pinned=True)
    service.revise(other, pinned=True)
    third, fourth = save(service, "셋"), save(service, "셋", space="다른곳")
    assert service.tidy_exact_duplicates() == []
    assert {service.get_memory(i)["status"] for i in (first, other, third, fourth)} == {"active"}


@pytest.mark.parametrize("enabled", [True, False])
def test_background_worker_folds_exact_duplicates_when_enabled(home, settings, service, enabled):
    settings["tidy"]["auto_exact_duplicates"] = enabled
    settings["watch"]["lease_ttl_seconds"] = 0.6
    _, other = twins(service)
    worker = BackgroundWorker(home, settings)
    worker.start()
    try:
        deadline = time.monotonic() + (10 if enabled else 1)
        while time.monotonic() < deadline and service.get_memory(other)["status"] == "active":
            time.sleep(0.05)
    finally:
        worker.stop()
    assert service.get_memory(other)["status"] == ("archived" if enabled else "active")


def test_web_flow_for_tidying(home, settings):
    app = create_web_app(home, settings, host="127.0.0.1", port=8765, extra_allowed_hosts=("testserver",))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/suggestions").status_code == 401
        client.get(f"/auth?token={app.state.launch_token}")
        client.post("/api/memories", json={"content": "끝난 일정", "valid_to": "2020-01-01"})
        key = client.get("/api/suggestions").json()["expired"][0]["key"]
        assert client.post("/api/suggestions/keep", json={"key": key}).json()["kept"] is True
        assert client.post("/api/suggestions/keep", json={"key": key}).status_code == 400
        assert client.get("/api/suggestions").json()["expired"] == []
