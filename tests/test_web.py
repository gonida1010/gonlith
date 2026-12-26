# 로컬 관리 화면 Starlette 앱의 보안(Host·Origin·일회용 토큰 쿠키)과 검색·보기·편집·휴지통·복구·이력·되돌리기·AI가 아는 나 흐름을 확인하는 시험 (docs/design.md §12.1)
import re
import socket

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith.cli import _open_listener
from gonlith.cli import app as cli_app
from gonlith.config import load_settings
from gonlith.service import MemoryService
from gonlith.web import create_web_app


@pytest.fixture
def web_client(home):
    settings = load_settings(home)
    app = create_web_app(home, settings, host="127.0.0.1", port=8765, extra_allowed_hosts=("testserver",))
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        yield client, app


def test_security_rejects_bad_host_origin_and_reused_launch_token(web_client):
    client, app = web_client
    assert client.get("/", headers={"host": "evil.example"}).status_code == 403
    assert client.get("/").status_code == 401
    assert client.get("/api/status").status_code == 401
    assert client.get("/auth?token=wrong").status_code == 403

    token = app.state.launch_token
    auth = client.get(f"/auth?token={token}", follow_redirects=False)
    assert auth.status_code == 303
    assert "httponly" in auth.headers["set-cookie"].lower()
    assert "samesite=strict" in auth.headers["set-cookie"].lower()
    assert client.get(f"/auth?token={token}", follow_redirects=False).status_code == 403

    csrf = client.post(
        "/api/memories",
        json={"content": "cross origin"},
        headers={"origin": "https://evil.example"},
    )
    assert csrf.status_code == 403


def test_full_management_ui_workflow_over_http(web_client):
    client, app = web_client
    assert client.get(f"/auth?token={app.state.launch_token}").status_code == 200
    page = client.get("/")
    assert page.status_code == 200
    assert "AI가 아는 나" in page.text and "What AI knows" in page.text
    assert all(jargon not in page.text for jargon in ("Merkle", "DSSE", "WAL"))

    created = client.post(
        "/api/memories",
        json={"content": "사용자는 다크 로스트 커피를 좋아한다", "category": "preference", "tags": ["커피"]},
    )
    assert created.status_code == 201
    mid = created.json()["id"]

    about = client.get("/api/about-me").json()
    assert about["categories"]["preference"][0]["id"] == mid

    searched = client.get("/api/memories", params={"query": "커피", "category": "preference"}).json()
    assert [item["id"] for item in searched["items"]] == [mid]

    revised = client.patch(
        f"/api/memories/{mid}",
        json={"content": "사용자는 산미 없는 다크 로스트를 좋아한다", "pinned": True, "reason": "clarify"},
    )
    assert revised.status_code == 200 and revised.json()["version"] == 2
    rev_event = revised.json()["event_position"]

    detail = client.get(f"/api/memories/{mid}").json()
    assert detail["pinned"] is True and len(detail["versions"]) == 2
    assert detail["versions"][0]["diff"]

    reverted = client.post(f"/api/memories/{mid}/revert", json={"version_position": mid})
    assert reverted.status_code == 200 and reverted.json()["version"] == 3
    assert client.get(f"/api/memories/{mid}").json()["content"] == "사용자는 다크 로스트 커피를 좋아한다"

    archived = client.post(f"/api/memories/{mid}/archive", json={"reason": "cleanup"})
    assert archived.status_code == 200
    trash = client.get("/api/memories", params={"status": "archived"}).json()
    assert [item["id"] for item in trash["items"]] == [mid]

    restored = client.post(f"/api/memories/{mid}/restore", json={"reason": "needed"})
    assert restored.status_code == 200
    assert client.get("/api/memories", params={"status": "archived"}).json()["items"] == []

    hist = client.get("/api/history").json()
    assert any(ev["position"] == rev_event and ev["kind"] == "revise" for ev in hist["events"])

    undone = client.post(f"/api/history/{archived.json()['event_position']}/undo")
    assert undone.status_code == 400
    undo_restore = client.post(f"/api/history/{restored.json()['event_position']}/undo")
    assert undo_restore.status_code == 200 and undo_restore.json()["action"] == "archive"
    assert client.get("/api/status").json()["integrity_ok"] is True


def test_cli_search_and_undo_commands(home):
    settings = load_settings(home)
    service = MemoryService(home, settings, session="cli-seed")
    saved = service.remember("CLI 검색과 되돌리기 시험", category="fact", source="conversation", client="test")
    archived = service.forget(saved["id"], client="test")
    service.close()

    runner = CliRunner()
    undone = runner.invoke(cli_app, ["undo", str(archived["event_position"]), "--json"])
    assert undone.exit_code == 0 and '"action": "restore"' in undone.stdout
    found = runner.invoke(cli_app, ["search", "되돌리기", "--json"])
    assert found.exit_code == 0 and "CLI 검색과 되돌리기 시험" in found.stdout


def test_language_and_theme_are_remembered_and_wrong_values_refused(web_client, home):
    client, app = web_client
    assert client.put("/api/preferences", json={"locale": "en"}).status_code == 401
    client.get(f"/auth?token={app.state.launch_token}")
    assert '{"locale": "auto", "theme": "auto"}' in client.get("/").text
    assert client.put("/api/preferences", json={"locale": "en"}).json() == {"locale": "en", "theme": "auto"}
    assert client.put("/api/preferences", json={"theme": "dark"}).json() == {"locale": "en", "theme": "dark"}
    for wrong in ({"locale": "xx"}, {"color": "red"}, {}, ["en"]):
        assert client.put("/api/preferences", json=wrong).status_code == 400
    assert '{"locale": "en", "theme": "dark"}' in client.get("/").text
    (home / "preferences.json").write_text('{"locale": "</script>", "theme": "light"}', encoding="utf-8")
    assert '{"locale": "auto", "theme": "light"}' in client.get("/").text
    (home / "preferences.json").write_text("broken", encoding="utf-8")
    assert '{"locale": "auto", "theme": "auto"}' in client.get("/").text


def test_both_languages_have_every_text_the_screen_uses():
    from importlib.resources import files

    from gonlith.web import load_i18n

    texts = load_i18n()
    page = files("gonlith.ui").joinpath("app.html").read_text(encoding="utf-8")
    used = set(re.findall(r'\bt\(\s*"([a-z_]+)"', page))
    tabs = {tab for tab in re.findall(r"^  ([a-z]+): render|, ([a-z]+): render|^const VIEWS = {\\n  ([a-z]+)", page, re.M) for tab in tab if tab}
    used |= {f"{kind}_{tab}" for tab in tabs for kind in ("tab", "sub")}
    assert len(used) > 80 and len(tabs) == 9
    assert set(texts["ko"]) == set(texts["en"]) and used <= set(texts["ko"])
    for key in used:
        assert set(re.findall(r"{\w+}", texts["ko"][key])) == set(re.findall(r"{\w+}", texts["en"][key])), key


@pytest.mark.parametrize("address", ["127.0.0.1", "0.0.0.0"])
def test_busy_default_port_falls_back_to_a_free_one_but_a_requested_port_is_refused(home, capsys, address):
    with socket.create_server((address, 0)) as other:
        busy = other.getsockname()[1]
        web = {**load_settings(home)["web"], "port": busy}
        with _open_listener(web, None) as listener:
            assert listener.getsockname()[1] != busy
        assert str(busy) in capsys.readouterr().out
        refused = CliRunner().invoke(cli_app, ["--port", str(busy), "--no-browser"])
        assert refused.exit_code == 1 and f"port {busy} cannot be used" in refused.stderr
    with _open_listener(web, None) as listener:
        assert listener.getsockname()[1] == busy
    assert capsys.readouterr().out == ""


def test_two_screens_on_different_ports_do_not_sign_each_other_out(home):
    names = set()
    for port in (8765, 8766):
        app = create_web_app(home, load_settings(home), host="127.0.0.1", port=port)
        with TestClient(app, base_url=f"http://127.0.0.1:{port}") as client:
            client.get(f"/auth?token={app.state.launch_token}")
            assert client.get("/api/status").status_code == 200
            names |= set(client.cookies.keys())
    assert len(names) == 2
