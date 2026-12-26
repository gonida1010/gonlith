# 클라이언트 자동 탐지·백업 후 설정 연결/해제·프로젝트 공간 자동 채움·doctor 라이브 진단을 확인하는 시험 (docs/design.md §11.2, §11.4)
import json
from pathlib import Path
import sys

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith.cli import app as cli_app
from gonlith.config import load_settings
from gonlith.setup import SetupError, connect_client, detect_clients, disconnect_client, load_clients_catalog, resolve_gonlith_command, run_doctor
from gonlith.web import create_web_app


def test_clients_catalog_has_sources_and_verified_date():
    catalog = load_clients_catalog()
    assert catalog["verified_date"] >= "2026-12-04"
    expected = {"claude_desktop", "claude_code", "cursor", "vscode", "gemini_cli", "antigravity", "lm_studio"}
    assert expected <= set(catalog["clients"])
    for spec in catalog["clients"].values():
        assert spec["source_url"].startswith("https://")
        assert spec["locality"] in ("local", "external")


def test_detect_connect_backup_and_disconnect_preserve_existing_servers(tmp_path, home):
    settings = load_settings(home)
    fake_home = tmp_path / "user"
    claude_cfg = fake_home / "Library" / "Application Support" / "Claude" / "claude_desktop_config.json"
    claude_cfg.parent.mkdir(parents=True)
    claude_cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "/bin/echo"}}}), encoding="utf-8")

    detected = {c["id"]: c for c in detect_clients(settings, platform_name="darwin", user_home=fake_home)}
    assert detected["claude_desktop"]["detected"] is True
    assert detected["claude_desktop"]["connected"] is False

    preview = connect_client(
        "claude_desktop", settings, platform_name="darwin", user_home=fake_home, executable_override="/opt/bin/gonlith", dry_run=True
    )
    assert preview["dry_run"] is True and preview["backup_path"] is None
    assert "gonlith" not in json.loads(claude_cfg.read_text(encoding="utf-8"))["mcpServers"]

    connected = connect_client(
        "claude_desktop", settings, platform_name="darwin", user_home=fake_home, executable_override="/opt/bin/gonlith"
    )
    assert connected["connected"] is True and Path(connected["backup_path"]).is_file()
    saved = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert "other" in saved["mcpServers"] and "gonlith" in saved["mcpServers"]
    assert Path(saved["mcpServers"]["gonlith"]["command"]).is_absolute()
    assert saved["mcpServers"]["gonlith"]["args"] == ["serve"]

    disconnected = disconnect_client("claude_desktop", settings, platform_name="darwin", user_home=fake_home)
    assert disconnected["removed"] is True
    after = json.loads(claude_cfg.read_text(encoding="utf-8"))
    assert "other" in after["mcpServers"] and "gonlith" not in after["mcpServers"]


def test_project_scope_sets_folder_space_and_vscode_uses_servers_key(tmp_path, home):
    settings = load_settings(home)
    project = tmp_path / "my-cool-project"
    project.mkdir()

    cc = connect_client("claude_code", settings, project_dir=project, executable_override="/opt/bin/gonlith")
    cc_data = json.loads((project / ".mcp.json").read_text(encoding="utf-8"))
    assert cc["root_key"] == "mcpServers"
    assert cc_data["mcpServers"]["gonlith"]["env"]["GONLITH_SPACE"] == "my-cool-project"

    vs = connect_client("vscode", settings, project_dir=project, executable_override="/opt/bin/gonlith")
    vs_data = json.loads((project / ".vscode" / "mcp.json").read_text(encoding="utf-8"))
    assert vs["root_key"] == "servers"
    assert vs_data["servers"]["gonlith"]["type"] == "stdio"
    assert vs_data["servers"]["gonlith"]["env"]["GONLITH_SPACE"] == "my-cool-project"


def test_corrupt_json_config_is_rejected_without_overwriting(tmp_path, home):
    settings = load_settings(home)
    fake_home = tmp_path / "user"
    cursor_cfg = fake_home / ".cursor" / "mcp.json"
    cursor_cfg.parent.mkdir(parents=True)
    cursor_cfg.write_text("{broken json", encoding="utf-8")
    with pytest.raises(SetupError):
        connect_client("cursor", settings, platform_name="darwin", user_home=fake_home)
    assert cursor_cfg.read_text(encoding="utf-8") == "{broken json"


def test_doctor_runs_live_stdio_probe_and_cli_reports_ok(home):
    settings = load_settings(home)
    report = run_doctor(home, settings, live=True)
    assert report["ok"] is True
    assert report["probe"]["ok"] is True
    assert report["probe"]["tool_count"] >= 4
    assert report["probe"]["startup_and_probe_ms"] >= 0

    runner = CliRunner()
    cli_res = runner.invoke(cli_app, ["doctor", "--json"])
    assert cli_res.exit_code == 0 and '"ok": true' in cli_res.stdout


def test_web_clients_endpoints_connect_disconnect_and_doctor(tmp_path, home):
    settings = load_settings(home)
    fake_home = tmp_path / "web-user"
    (fake_home / ".lmstudio").mkdir(parents=True)
    app = create_web_app(home, settings, host="127.0.0.1", port=8765, user_home=fake_home)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get(f"/auth?token={app.state.launch_token}").status_code == 200
        listed = client.get("/api/clients").json()["clients"]
        lm = next(c for c in listed if c["id"] == "lm_studio")
        assert lm["detected"] is True and lm["connected"] is False and lm["locality"] == "local"

        conn = client.post("/api/clients/lm_studio/connect")
        assert conn.status_code == 200 and conn.json()["connected"] is True
        assert (fake_home / ".lmstudio" / "mcp.json").is_file()

        disc = client.post("/api/clients/lm_studio/disconnect")
        assert disc.status_code == 200 and disc.json()["removed"] is True

        doc = client.get("/api/doctor")
        assert doc.status_code == 200 and doc.json()["ok"] is True


def _fake_program(folder):
    folder.mkdir(parents=True)
    program = folder / ("gonlith.exe" if sys.platform == "win32" else "gonlith")
    program.write_text("", encoding="utf-8")
    program.chmod(0o755)
    return program


def test_connects_the_running_program_not_another_one_on_path(tmp_path, monkeypatch):
    running = _fake_program(tmp_path / "running" / "bin")
    other = _fake_program(tmp_path / "other" / "bin")
    base = tmp_path / "base" / "python"
    base.parent.mkdir()
    base.write_text("", encoding="utf-8")
    (running.parent / "python").symlink_to(base)
    monkeypatch.setattr(sys, "executable", str(running.parent / "python"))
    monkeypatch.setenv("PATH", str(other.parent))
    monkeypatch.delenv("UV", raising=False)
    assert resolve_gonlith_command() == (str(running), ["serve"])
    running.unlink()
    found, args = resolve_gonlith_command()
    assert Path(found) == other and args == ["serve"]
    other.unlink()
    with pytest.raises(SetupError):
        resolve_gonlith_command()


def test_one_off_uvx_run_is_not_connected_by_its_cache_path(tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    cached = _fake_program(cache / "archive-v0" / "abc" / "bin")
    (cache / "CACHEDIR.TAG").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(cached.parent / "python"))
    monkeypatch.setenv("UV", "/opt/uv")
    assert resolve_gonlith_command() == ("/opt/uv", ["tool", "run", "gonlith", "serve"])
    monkeypatch.delenv("UV")
    assert resolve_gonlith_command() == (str(cached), ["serve"])
    monkeypatch.setenv("UV", "/opt/uv")
    project = _fake_program(tmp_path / "project" / ".venv" / "bin")
    (project.parents[1] / "CACHEDIR.TAG").write_text("", encoding="utf-8")
    monkeypatch.setattr(sys, "executable", str(project.parent / "python"))
    assert resolve_gonlith_command() == (str(project), ["serve"])


def test_antigravity_is_not_mistaken_for_gemini_cli(tmp_path, home, monkeypatch):
    monkeypatch.setattr("gonlith.setup.shutil.which", lambda name: None)
    settings = load_settings(home)
    fake_home = tmp_path / "user"
    config = fake_home / ".gemini" / "config" / "mcp_config.json"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"mcpServers": {"other": {"command": "/bin/echo"}}}), encoding="utf-8")

    found = {c["id"]: c for c in detect_clients(settings, platform_name="darwin", user_home=fake_home)}
    assert found["antigravity"]["detected"] is True and found["gemini_cli"]["detected"] is False
    connect_client("antigravity", settings, platform_name="darwin", user_home=fake_home, executable_override="/opt/bin/gonlith")
    assert set(json.loads(config.read_text(encoding="utf-8"))["mcpServers"]) == {"other", "gonlith"}
    assert not (fake_home / ".gemini" / "settings.json").exists()
