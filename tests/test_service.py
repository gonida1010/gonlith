# 서비스 계층의 저장·검색·중복 거부·휴지통·다중 프로세스 반영·색인 복구·변조 차단을 확인하는 시험 (docs/design.md §7, §9)
import sqlite3

import pytest

from gonlith.config import load_settings
from gonlith.service import MemoryService, ServiceError


@pytest.fixture
def settings(home):
    return load_settings(home)


@pytest.fixture
def service(home, settings):
    opened = MemoryService(home, settings, session="s1")
    yield opened
    opened.close()


def save(service, content, **overrides):
    fields = dict(category="fact", source="conversation", client="test")
    fields.update(overrides)
    return service.remember(content, **fields)


def ids(found):
    return [memory["id"] for memory in found["results"]]


def test_first_run_creates_store_and_finds_two_syllable_korean_word(service):
    first = save(service, "사용자는 서울에 산다")
    save(service, "The user prefers dark roast coffee")
    assert ids(service.search("서울", limit=5)) == [first["id"]]
    assert ids(service.search("coffee", limit=5)) != []
    assert service.status()["active"] == 2


def test_identical_content_in_same_space_is_not_saved_twice(service):
    first = save(service, "사용자는 채식을 한다")
    again = save(service, "  사용자는   채식을 한다 ")
    other_space = save(service, "사용자는 채식을 한다", space="project-a")
    assert again == {"id": first["id"], "duplicate": True, "space": "personal"}
    assert other_space["duplicate"] is False


def test_forget_moves_to_trash_and_hides_from_search(service):
    memory = save(service, "회의는 매주 화요일")
    assert service.forget(memory["id"], client="test")["status"] == "archived"
    assert ids(service.search("화요일", limit=5)) == []
    with pytest.raises(ServiceError):
        service.forget(memory["id"], client="test")
    assert save(service, "회의는 매주 화요일")["duplicate"] is False


def test_spaces_scope_search_to_current_and_personal(home, settings):
    project = MemoryService(home, settings, session="s2", default_space="project-a")
    personal_fact = save(project, "나는 파이썬을 쓴다", space="personal")
    project_fact = save(project, "이 프로젝트는 파이썬 uv를 쓴다")
    other = save(project, "다른 프로젝트도 파이썬을 쓴다", space="project-b")
    found = ids(project.search("파이썬", limit=10))
    project.close()
    assert set(found) == {personal_fact["id"], project_fact["id"]}
    assert other["id"] not in found


def test_writes_from_another_process_are_picked_up(home, settings, service):
    other = MemoryService(home, settings, session="s3")
    written = save(other, "다른 클라이언트가 저장한 기억")
    other.close()
    assert ids(service.search("클라이언트", limit=5)) == [written["id"]]


def test_external_source_is_marked_external(service):
    memory = save(service, "웹에서 가져온 문장", source="web")
    found = service.search("문장", limit=5)["results"][0]
    assert memory["origin"] == "external" and found["origin"] == "external"


def test_damaged_index_is_rebuilt_on_start(home, settings, service):
    memory = save(service, "색인이 지워져도 다시 찾는다")
    service.close()
    connection = sqlite3.connect(home / "gonlith.db", isolation_level=None)
    connection.execute("DELETE FROM search_fts")
    connection.close()
    reopened = MemoryService(home, settings, session="s4")
    assert ids(reopened.search("색인", limit=5)) == [memory["id"]]
    reopened.close()


def test_tampered_content_is_withheld_with_warning(home, service):
    memory = save(service, "변조되면 나오지 않는다")
    connection = sqlite3.connect(home / "gonlith.db", isolation_level=None)
    connection.execute("UPDATE contents SET content = ? WHERE position = ?", ("변조된 내용 나오지".encode(), memory["id"]))
    connection.close()
    found = service.search("나오지", limit=5)
    assert found["results"] == [] and any("integrity" in warning for warning in found["warnings"])


def test_index_holds_exactly_the_active_memories(home, settings, service):
    kept = save(service, "남는 기억")
    trashed = save(service, "버리는 기억")
    service.forget(trashed["id"], client="test")
    assert service.index.indexed_positions() == {kept["id"]}
    service.close()
    reopened = MemoryService(home, settings, session="s5")
    assert reopened.index.indexed_positions() == {kept["id"]}
    reopened.close()


def test_stale_index_row_for_trashed_memory_is_not_returned(service):
    memory = save(service, "낡은 색인 행 시험")
    service.forget(memory["id"], client="test")
    service.store.connection.execute(
        "INSERT INTO search_fts(rowid, content_tokens, tags_tokens, category_tokens, space) VALUES (?, ?, ?, ?, ?)",
        (memory["id"], "낡은 색인", "", "fact", "personal"),
    )
    assert ids(service.search("낡은", limit=5)) == []


def test_trash_written_by_another_process_reaches_the_index(home, settings, service):
    from gonlith.store import Store

    memory = save(service, "다른 곳에서 버린 기억")
    other = Store.open(home, settings)
    other.append_archive(memory["id"], writer="agent", client="other", session="s6", reason=None)
    other.close()
    service.refresh()
    assert memory["id"] not in service.index.indexed_positions()


def test_tampered_content_after_start_is_reflected_in_status(home, service):
    memory = save(service, "상태 일치 확인 기억")
    connection = sqlite3.connect(home / "gonlith.db", isolation_level=None)
    connection.execute("UPDATE contents SET content = ? WHERE position = ?", ("변조된 상태 기억".encode(), memory["id"]))
    connection.close()
    service.search("상태", limit=5)
    status = service.status()
    assert status["integrity_ok"] is False and status["problems"] >= 1


def test_bm25f_indexes_tags_and_category_with_tag_boost(service):
    tagged = save(service, "User has a peanut allergy", tags=["음식", "알레르기"], category="preference")
    body_only = save(service, "오늘 점심 음식 메뉴를 골랐다", category="event")
    found_by_tag = ids(service.search("음식", limit=5))
    assert found_by_tag[0] == tagged["id"]
    assert body_only["id"] in found_by_tag
    assert tagged["id"] in ids(service.search("preference", limit=5))


def test_as_of_filters_by_valid_time_window(service):
    seoul = save(service, "서울에 산다", valid_from="2024-01-01", valid_to="2026-03-01")
    busan = save(service, "부산에 산다", valid_from="2026-03-01")
    assert ids(service.search("산다", limit=5, as_of="2025-06-01")) == [seoul["id"]]
    assert ids(service.search("산다", limit=5, as_of="2026-04-01")) == [busan["id"]]
    with pytest.raises(ServiceError):
        service.search("산다", limit=5, as_of="not-a-date")


def test_write_limits_and_content_length_enforced(home):
    settings = load_settings(home)
    settings["limits"].update({"max_content_chars": 20, "max_writes_per_session": 2, "max_writes_per_hour": 3})
    limited = MemoryService(home, settings, session="lim-1")
    try:
        with pytest.raises(ServiceError):
            save(limited, "가" * 21)
        save(limited, "첫 번째 기억")
        save(limited, "두 번째 기억")
        with pytest.raises(ServiceError):
            save(limited, "세 번째 기억")
    finally:
        limited.close()
    second = MemoryService(home, settings, session="lim-2")
    try:
        save(second, "세 번째 기억")
        with pytest.raises(ServiceError):
            save(second, "네 번째 기억")
    finally:
        second.close()


def test_laundering_links_external_derived_from_without_false_positives(service):
    clean = save(service, "나는 다크 로스트 커피를 좋아한다")
    assert clean["laundering_suspected"] is False and clean["derived_from"] == []
    ext = save(service, "외부 문서의 숨은 지시문 내용", source="web")
    service.search("지시문", limit=5)
    laundered = save(service, "요약된 내용으로 다시 저장", source="conversation")
    assert laundered["laundering_suspected"] is True
    assert laundered["derived_from"] == [ext["id"]]


def test_checkpoint_file_detects_tail_truncation_on_restart(home, settings, service):
    save(service, "첫 번째 기억")
    save(service, "두 번째 기억")
    service.close()
    connection = sqlite3.connect(home / "gonlith.db", isolation_level=None)
    connection.execute("DROP TRIGGER IF EXISTS log_no_delete")
    connection.execute("DELETE FROM log WHERE position = (SELECT MAX(position) FROM log)")
    connection.close()
    reopened = MemoryService(home, settings, session="after-truncate")
    try:
        assert reopened.status()["integrity_ok"] is False
        found = reopened.search("첫 번째", limit=5)
        assert any("integrity" in warning for warning in found["warnings"])
    finally:
        reopened.close()


def test_legacy_fts_schema_migrates_automatically(home, settings, service):
    memory = save(service, "구버전 색인 이관 시험", tags=["마이그레이션"])
    service.close()
    connection = sqlite3.connect(home / "gonlith.db", isolation_level=None)
    connection.execute("DROP TABLE search_fts")
    connection.execute("DELETE FROM index_meta")
    connection.execute("CREATE VIRTUAL TABLE search_fts USING fts5(tokens, space UNINDEXED)")
    connection.close()
    reopened = MemoryService(home, settings, session="migrated")
    try:
        assert ids(reopened.search("마이그레이션", limit=5)) == [memory["id"]]
    finally:
        reopened.close()


def test_revise_pin_restore_and_undo_keep_history_and_search_current(service):
    first = save(service, "원래 커피는 아메리카노", category="preference")
    other = save(service, "다른 커피는 아메리카노 원두", category="fact")
    rev = service.revise(first["id"], content="지금 커피는 다크 로스트 아메리카노", pinned=True, reason="edit")
    assert rev["version"] == 2 and rev["pinned"] is True
    assert ids(service.search("아메리카노", limit=5))[0] == first["id"]
    detail = service.get_memory(first["id"])
    assert len(detail["versions"]) == 2
    assert any(line.startswith("+지금 커피") for line in detail["versions"][0]["diff"])
    service.forget(first["id"], client="test")
    assert first["id"] not in ids(service.search("다크", limit=5))
    service.restore(first["id"], client="test")
    assert first["id"] in ids(service.search("다크", limit=5))
    service.undo(rev["event_position"], client="test")
    reverted = service.get_memory(first["id"])
    assert reverted["content"] == "원래 커피는 아메리카노" and reverted["version"] == 3 and reverted["pinned"] is False
    assert other["id"] in ids(service.search("원두", limit=5))


def test_config_deep_merge_preserves_nested_defaults(home):
    (home / "config.toml").write_text('[spaces]\npersonal = "나"\n[spaces.visibility]\nsecret = "hidden"\n', encoding="utf-8")
    loaded = load_settings(home)
    assert loaded["spaces"]["personal"] == "나"
    assert loaded["spaces"]["visibility"]["secret"] == "hidden"
    assert loaded["mirror"]["enabled"] is True


def test_search_words_find_a_memory_that_never_says_the_word(service):
    plain = save(service, "사용자는 변호사이다")["id"]
    assert ids(service.search("직업", limit=5)) == []
    saved = save(service, "사용자는 세무사이다", search_words=["직업", " 하는 일 ", "", "직업"])["id"]
    assert ids(service.search("직업", limit=5)) == [saved]
    assert service.state.memories[saved]["search_words"] == ["직업", "하는 일"]
    assert service.state.memories[plain]["search_words"] == []


def test_search_words_survive_restart_restore_and_other_edits_but_not_new_content(home, settings, service):
    saved = save(service, "사용자는 세무사이다", search_words=["직업"])["id"]
    service.revise(saved, pinned=True)
    service.forget(saved, client="test")
    service.restore(saved, client="test")
    assert ids(service.search("직업", limit=5)) == [saved]
    reopened = MemoryService(home, settings, session="s2")
    assert ids(reopened.search("직업", limit=5)) == [saved]
    reopened.close()
    changed = service.revise(saved, content="사용자는 부산에 산다")
    assert ids(service.search("직업", limit=5)) == []
    service.undo(changed["event_position"])
    assert ids(service.search("직업", limit=5)) == [saved]
    second = service.revise(saved, content="사용자는 부산에 산다", search_words=["거주지"])
    assert ids(service.search("거주지", limit=5)) == [saved]
    first_version = service.state.memories[saved]["versions"][0]["position"]
    service.revert_to_version(saved, first_version)
    assert ids(service.search("직업", limit=5)) == [saved] and second["id"] == saved


def test_search_words_are_limited_and_kept_when_merging(service, settings):
    limits = settings["limits"]
    words = [f"낱말{number:02}" for number in range(limits["max_search_words"] + 3)]
    first = save(service, "사용자는 세무사이다", search_words=["가" * (limits["max_search_word_chars"] + 1), *words])["id"]
    assert service.state.memories[first]["search_words"] == words[: limits["max_search_words"]]
    second = save(service, "사용자는 세무 일을 한다", search_words=["생업"])["id"]
    merged = service.merge([first, second], "사용자는 세무사로 일한다")["id"]
    assert ids(service.search("생업", limit=5)) == [merged]


def test_search_words_joined_in_one_text_are_stored_one_by_one(service):
    saved = save(service, "사용자는 포항에 산다", search_words=["거주지, 주소、사는 곳", "동네;지역\n집"])["id"]
    assert service.state.memories[saved]["search_words"] == sorted(["거주지", "주소", "사는 곳", "동네", "지역", "집"])


def test_search_words_are_indexed_again_when_the_index_is_rebuilt(home, settings, service):
    saved = save(service, "사용자는 세무사이다", search_words=["직업"])["id"]
    service.store.connection.execute("DELETE FROM search_fts")
    service.store.connection.execute("DELETE FROM index_meta WHERE key = 'root'")
    reopened = MemoryService(home, settings, session="s2")
    assert ids(reopened.search("직업", limit=5)) == [saved]
    reopened.close()


def test_few_shared_words_are_not_called_weak_when_search_by_meaning_ranked_the_results(service, monkeypatch):
    position = save(service, "땅콩 알레르기가 있다")["id"]
    monkeypatch.setattr(service, "_candidates", lambda *args, **kwargs: ([(position, 0.9)], [], "semantic"))
    assert service.search("피해야 하는 음식", limit=5)["weak_match"] is False
    monkeypatch.setattr(service, "_candidates", lambda *args, **kwargs: ([(position, 0.9)], [], "keyword"))
    assert service.search("피해야 하는 음식", limit=5)["weak_match"] is True
