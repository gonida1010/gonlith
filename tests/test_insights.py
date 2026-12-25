# 핵심 모음의 저장·주제별 보기·공간을 넘는 검색·합치기와 되돌리기·새로 시작하기·MCP와 웹 경로를 확인하는 시험 (docs/design.md §7.5)

import anyio
import pytest
from mcp import Client
from starlette.testclient import TestClient

from gonlith.config import load_settings
from gonlith.server import build_server
from gonlith.service import MemoryService, ServiceError
from gonlith.web import create_web_app


@pytest.fixture
def settings(home):
    return load_settings(home)


@pytest.fixture
def service(home, settings):
    opened = MemoryService(home, settings, session="s1", default_space="새일")
    yield opened
    opened.close()


def insight(service, content, *, space="여행", tags=(), **overrides):
    fields = dict(category="insight", source="user_typed", client="test", writer="human")
    fields.update(overrides)
    return service.remember(content, space=space, tags=list(tags), **fields)["id"]


def ids(items):
    return [item["id"] for item in items]


def test_insights_are_grouped_by_topic_across_spaces(service):
    seat = insight(service, "통로 쪽 자리가 편했다", tags=["여행", "아이"])
    quote = insight(service, "견적은 세 군데 받는다", space="이사", tags=["이사"])
    sleep = insight(service, "화면을 끄면 빨리 잔다", space="육아", tags=["아이"])
    service.remember("사용자는 서울에 산다", category="fact", source="user_typed", client="test", writer="human")
    data = service.insights()
    assert ids(data["items"]) == [sleep, quote, seat]
    assert data["topics"] == [{"topic": "아이", "count": 2}, {"topic": "여행", "count": 1}, {"topic": "이사", "count": 1}]


def test_search_adds_insights_from_other_spaces_without_displacing_own_results(service, settings):
    own = [
        service.remember(f"렌터카 예약 메모 {n}", category="fact", source="user_typed", client="test", writer="human")["id"]
        for n in range(2)
    ]
    shared = [insight(service, f"렌터카 예약 렌터카 예약 핵심 {n}") for n in range(settings["insights"]["shared_extra"] + 2)]
    found = ids(service.search("렌터카 예약", limit=len(own))["results"])
    assert set(own) <= set(found)
    assert set(found) - set(own) <= set(shared)
    assert set(found) - set(own)
    wide = set(ids(service.search("렌터카 예약", limit=20)["results"]))
    assert set(own) <= wide and wide - set(own) <= set(shared)
    assert len(wide - set(own)) == settings["insights"]["shared_extra"]
    assert set(ids(service.search("렌터카 예약", limit=10, share_insights=False)["results"])) == set(own)


def test_other_memories_are_not_shared_between_spaces(service):
    service.remember("주차장 요금표", category="fact", space="여행", source="user_typed", client="test", writer="human")
    assert service.search("주차장 요금표", limit=10)["results"] == []


def test_management_search_stays_inside_the_chosen_space(service):
    insight(service, "렌터카는 공항 밖이 싸다")
    insight(service, "렌터카 반납은 일찍", space="새일")
    assert {item["space"] for item in service.list_memories(space="새일", query="렌터카")["items"]} == {"새일"}


@pytest.mark.parametrize("how", ["excluded", "hidden", "local_only"])
def test_private_spaces_never_share_insights(service, settings, how):
    secret = insight(service, "렌터카 비밀 할인 번호", space="비공개", tags=["여행"])
    if how == "excluded":
        settings["insights"]["excluded_spaces"] = ["비공개"]
    else:
        settings["spaces"]["visibility"]["비공개"] = how
    assert secret not in ids(service.search("렌터카 할인", limit=10)["results"])
    assert secret not in ids(service.related_insights("여행 렌터카")["items"])
    assert secret in ids(service.insights()["items"])


def test_related_insights_preselect_only_tag_matches_and_the_best_hit(service):
    tagged = insight(service, "통로 쪽 자리가 편했다", tags=["여행"])
    best = insight(service, "숙소 예약은 숙소 후기부터 본다", tags=["예약법"])
    weaker = insight(service, "회식 장소는 예약이 필수라서 미리 여러 군데에 전화해 둔다", space="회사", tags=["모임"])
    items = {item["id"]: item for item in service.related_insights("숙소 예약 여행")["items"]}
    assert items[tagged]["tag_match"] and items[tagged]["suggested"]
    assert items[best]["suggested"] and not items[best]["tag_match"]
    assert not items[weaker]["suggested"]
    with pytest.raises(ServiceError):
        service.related_insights("  ")


def test_starting_something_new_writes_a_note_that_ai_profile_shows(service):
    seat = insight(service, "통로 쪽 자리가 편했다\n아이와 함께일 때만", tags=["여행"])
    car = insight(service, "렌터카는 공항 밖이 싸다", tags=["여행"])
    outcome = service.start_from_insights("강릉 여행", [car, seat], space="강릉", locale="ko")
    note = service.get_memory(outcome["id"])
    assert note["space"] == "강릉" and note["derived_from"] == [seat, car]
    assert note["content"] == f"[시작 노트] 강릉 여행\n- 통로 쪽 자리가 편했다 (#{seat})\n- 렌터카는 공항 밖이 싸다 (#{car})"
    assert outcome["id"] in [m["id"] for items in service.profile("강릉")["categories"].values() for m in items]
    assert service.get_memory(seat)["version"] == 1
    assert service.insights()["briefs"][0]["stale_sources"] == []
    service.revise(seat, content="창가 쪽 자리가 편했다")
    assert ids(service.insights()["briefs"][0]["stale_sources"]) == [seat]
    service.forget(car, client="test")
    assert ids(service.insights()["briefs"][0]["stale_sources"]) == [seat, car]


def test_start_requires_active_insights(service):
    fact = service.remember("사실", category="fact", source="user_typed", client="test", writer="human")["id"]
    chosen = insight(service, "핵심")
    for topic, picked, space in (("주제", [fact], "a"), ("주제", [], "a"), (" ", [chosen], "a"), ("주제", [chosen], " ")):
        with pytest.raises(ServiceError):
            service.start_from_insights(topic, picked, space=space)


def test_merge_keeps_sources_and_can_be_undone(service):
    first = insight(service, "예약은 두 달 전에", tags=["여행"])
    second = insight(service, "성수기 예약은 일찍", space="출장", tags=["출장"])
    service.revise(second, pinned=True)
    outcome = service.merge([second, first], "예약은 두 달 전, 성수기는 더 일찍")
    merged = service.get_memory(outcome["id"])
    assert outcome["merged_from"] == [first, second]
    assert merged["derived_from"] == [first, second] and merged["tags"] == ["여행", "출장"] and merged["pinned"]
    assert merged["space"] == "여행"
    assert ids(service.insights()["items"]) == [outcome["id"]]
    assert service.unmerge(outcome["id"]) == {"id": outcome["id"], "restored": [first, second], "archived": True}
    assert set(ids(service.insights()["items"])) == {first, second}
    with pytest.raises(ServiceError):
        service.unmerge(outcome["id"])


def test_undo_from_history_reverses_the_whole_merge(service):
    first, second = insight(service, "하나"), insight(service, "둘")
    merged = service.merge([first, second], "하나와 둘")["id"]
    assert service.undo(merged)["action"] == "unmerge"
    assert set(ids(service.insights()["items"])) == {first, second}


def test_merge_into_the_text_of_one_member_keeps_that_member(service):
    first, second = insight(service, "예약은 두 달 전에"), insight(service, "예약은 일찍")
    outcome = service.merge([first, second], "예약은 두 달 전에")
    assert outcome == {"id": first, "merged_from": [second]}
    assert service.unmerge(first) == {"id": first, "restored": [second], "archived": False}
    assert set(ids(service.insights()["items"])) == {first, second}


def test_merge_rejects_text_already_saved_elsewhere_without_touching_members(service):
    first, second = insight(service, "하나"), insight(service, "둘")
    insight(service, "이미 있는 말")
    with pytest.raises(ServiceError):
        service.merge([first, second], "이미 있는 말")
    with pytest.raises(ServiceError):
        service.merge([first], "하나뿐")
    assert len(service.insights()["items"]) == 3


def test_external_warning_survives_merge_and_start(service):
    own, web = insight(service, "직접 겪은 것"), insight(service, "웹에서 본 것", source="web")
    started = service.start_from_insights("주제", [own, web], space="새공간")
    assert service.get_memory(started["id"])["origin"] == "external"
    merged = service.merge([own, web], "합친 것")
    assert service.get_memory(merged["id"])["origin"] == "external"


def test_insights_show_the_document_they_came_from(service):
    document = service.ingest_bytes("guide.md", "# 안내\n\n본문 내용".encode(), space="여행")["id"]
    found = insight(service, "안내에서 얻은 핵심", derived_from=[document])
    source = next(item for item in service.insights()["items"] if item["id"] == found)["sources"][0]
    assert (source["id"], source["kind"], source["status"]) == (document, "document", "active")
    assert "본문 내용" in service.get_document(document)["content"]
    with pytest.raises(ServiceError):
        service.get_document(found)


def test_connected_ai_can_save_insights_and_the_app_can_manage_them(service, settings):
    async def main():
        async with Client(build_server(service, settings)) as client:
            saved = await client.call_tool("remember", {"content": "핵심 하나", "category": "insight", "tags": ["주제"]})
            other = await client.call_tool("remember", {"content": "핵심 둘", "category": "insight"})
            pair = [saved.structured_content["id"], other.structured_content["id"]]
            prompt = await client.get_prompt("save-insights", {"space": "새일"})
            related = await client.call_tool("ui_related_insights", {"topic": "핵심 주제"})
            started = await client.call_tool("ui_start_insights", {"topic": "주제", "ids": pair, "space": "새일"})
            merged = await client.call_tool("ui_merge", {"ids": pair, "content": "핵심 하나와 둘"})
            listed = await client.call_tool("ui_insights", {})
            undone = await client.call_tool("ui_unmerge", {"id": merged.structured_content["id"]})
            missing = await client.call_tool("ui_document", {"id": pair[0]})
            return pair, prompt, related, started, merged, listed, undone, missing

    pair, prompt, related, started, merged, listed, undone, missing = anyio.run(main)
    assert "insight" in prompt.messages[0].content.text and "새일" in prompt.messages[0].content.text
    assert set(ids(related.structured_content["items"])) == set(pair)
    assert not started.is_error
    assert ids(listed.structured_content["items"]) == [merged.structured_content["id"]]
    assert undone.structured_content["restored"] == pair
    assert missing.is_error


def test_web_flow_for_takeaways(home, settings):
    app = create_web_app(home, settings, host="127.0.0.1", port=8765, extra_allowed_hosts=("testserver",))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get("/api/insights").status_code == 401
        assert client.post("/api/memories/merge", json={}).status_code == 401
        client.get(f"/auth?token={app.state.launch_token}")
        made = [
            client.post("/api/memories", json={"content": text, "category": "insight", "space": "여행", "tags": ["여행"]}).json()["id"]
            for text in ("통로 자리가 편했다", "렌터카는 공항 밖")
        ]
        related = client.get("/api/insights/related", params={"topic": "부산 여행"}).json()
        assert [item["suggested"] for item in related["items"]] == [True, True]
        assert client.get("/api/insights/related").status_code == 400
        assert client.post("/api/insights/start", json={"topic": "부산 여행", "ids": made}).status_code == 400
        started = client.post("/api/insights/start", json={"topic": "부산 여행", "ids": made, "space": "부산"})
        assert started.status_code == 201
        merged = client.post("/api/memories/merge", json={"ids": made, "content": "자리와 차"}).json()
        assert client.get("/api/insights").json()["items"][0]["merged_from"] == made
        assert client.post(f"/api/memories/{merged['id']}/unmerge").json()["restored"] == made
        assert client.get("/api/documents/999").status_code == 400


def test_interface_texts_exist_in_both_languages(settings):
    from gonlith.web import load_i18n

    texts = load_i18n()
    assert set(texts["ko"]) == set(texts["en"])
    assert set(settings["memory"]["categories"]) == set(texts["ko"]["categories"]) == set(texts["en"]["categories"])
