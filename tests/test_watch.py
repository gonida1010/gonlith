# 감시 폴더(추가·변경·삭제 휴지통·순환 방지·원본 미복사), SQLite 리스 인계, 영속 작업 큐, 백그라운드 담당 자동 실행, VACUUM INTO 백업을 확인하는 시험 (docs/design.md §6, §8.4)
from datetime import datetime, timedelta, timezone
import os
import shutil
import sqlite3
import time

import anyio
from mcp import Client, StdioServerParameters
import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith.cli import app as cli_app
from gonlith.config import HOME_ENV, load_settings
from gonlith.service import MemoryService
from gonlith.watch import (
    WATCHER_ROLE,
    BackgroundWorker,
    JobQueue,
    WatchError,
    WatchManager,
    WorkerLease,
    backup_due,
    create_backup,
    list_backups,
)
from gonlith.web import create_web_app


def test_sqlite_lease_mutual_exclusion_and_stale_takeover_requeues_jobs(home):
    settings = load_settings(home)
    service = MemoryService(home, settings, session="lease-test")
    try:
        lease = WorkerLease(service.store.connection)
        queue = JobQueue(service.store.connection)

        ok1, took1 = lease.acquire("watcher", "worker-a", 30.0, now=1000.0)
        assert ok1 is True and took1 is False

        ok2, took2 = lease.acquire("watcher", "worker-b", 30.0, now=1010.0)
        assert ok2 is False and took2 is False

        job_id = queue.enqueue("backup", {})
        claimed = queue.claim_next("worker-a")
        assert claimed["id"] == job_id and claimed["attempts"] == 1

        ok3, took3 = lease.acquire("watcher", "worker-b", 30.0, now=1031.0)
        assert ok3 is True and took3 is True
        requeued = queue.requeue_stale_running()
        assert requeued == 1

        reclaimed = queue.claim_next("worker-b")
        assert reclaimed["id"] == job_id and reclaimed["attempts"] == 2
        queue.complete(job_id)
        assert queue.list_jobs(status="completed")[0]["id"] == job_id
        assert lease.release("watcher", "worker-b") is True
    finally:
        service.close()


def test_watch_folder_syncs_add_modify_delete_without_copying_blobs_and_blocks_mirror_loop(tmp_path, home):
    settings = load_settings(home)
    vault = tmp_path / "obsidian-vault"
    vault.mkdir()
    (vault / ".git").mkdir()
    (vault / ".git" / "ignored.md").write_text("무시할 파일", encoding="utf-8")
    note = vault / "architecture.md"
    note.write_text("# 아키텍처 메모\n\n초기 설계는 SQLite WAL을 사용한다.\n", encoding="utf-8")

    service = MemoryService(home, settings, session="watch-sync")
    try:
        manager = WatchManager(service)
        with pytest.raises(WatchError):
            manager.add_folder(home / "mirror")

        reg = manager.add_folder(vault, space="vault")
        assert reg["file_count"] == 1 and reg["estimated_ms"] >= 0

        first = manager.sync_folder(reg["id"])
        assert first["added"] == 1 and first["updated"] == 0 and first["deleted"] == 0
        assert not (home / "blobs").exists() or list((home / "blobs").iterdir()) == []
        assert len(service.search("아키텍처 WAL", spaces=["vault"], limit=5, kinds=["document"])["results"]) == 1

        note.write_text("# 아키텍처 메모\n\n개정 설계는 SQLite 리스와 백업을 사용한다.\n", encoding="utf-8")
        second = manager.sync_folder(reg["id"])
        assert second["added"] == 0 and second["updated"] == 1 and second["deleted"] == 0
        found_new = service.search("리스 백업", spaces=["vault"], limit=5, kinds=["document"])["results"]
        assert len(found_new) == 1
        assert service.search("WAL", spaces=["vault"], limit=5, kinds=["document"])["results"] == []

        note.unlink()
        third = manager.sync_folder(reg["id"])
        assert third["deleted"] == 1
        assert service.search("리스 백업", spaces=["vault"], limit=5, kinds=["document"])["results"] == []
        assert any(d["status"] == "archived" for d in service.state.documents.values())
    finally:
        service.close()


@pytest.fixture
def vault(tmp_path):
    folder = tmp_path / "vault"
    folder.mkdir()
    return folder


@pytest.fixture
def service(home):
    opened = MemoryService(home, load_settings(home), session="watch-test")
    yield opened
    opened.close()


@pytest.fixture
def manager(service):
    return WatchManager(service)


def found(service, query, space="vault"):
    return [r["id"] for r in service.search(query, spaces=[space], limit=5, kinds=["document"])["results"]]


def wait_until(condition, seconds=10.0):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.05)
    return False


def fast_settings(home, ttl=0.6):
    settings = load_settings(home)
    settings["watch"]["lease_ttl_seconds"] = ttl
    settings["watch"]["debounce_ms"] = 100
    return settings


def test_failed_update_keeps_the_previous_document_until_the_file_is_readable(vault, service, manager):
    note = vault / "plan.md"
    note.write_text("# 계획\n\n라일락 일정", encoding="utf-8")
    folder = manager.add_folder(vault, space="vault")["id"]
    manager.sync_folder(folder)

    note.write_text("", encoding="utf-8")
    for _ in range(3):
        failed = manager.sync_folder(folder)
    assert failed["updated"] == 0 and [e["file"] for e in failed["errors"]] == [str(note)]
    assert len(found(service, "라일락")) == 1
    assert len(service.problems_store.list_all()) == 1

    note.write_text("# 계획\n\n해바라기 일정", encoding="utf-8")
    assert manager.sync_folder(folder, full=False)["updated"] == 1
    assert found(service, "라일락") == [] and len(found(service, "해바라기")) == 1
    assert service.problems_store.list_all() == []


def test_background_pass_skips_unreadable_file_until_it_changes(vault, manager):
    (vault / "empty.md").write_text("", encoding="utf-8")
    folder = manager.add_folder(vault)["id"]
    assert len(manager.sync_folder(folder, full=False)["errors"]) == 1
    assert manager.sync_folder(folder, full=False)["errors"] == []
    assert len(manager.sync_folder(folder)["errors"]) == 1


def test_document_survives_while_another_file_has_the_same_content(vault, service, manager):
    text = "# 공유\n\n라일락 메모"
    (vault / "a.md").write_text(text, encoding="utf-8")
    (vault / "b.md").write_text(text, encoding="utf-8")
    folder = manager.add_folder(vault, space="vault")["id"]
    manager.sync_folder(folder)

    (vault / "a.md").unlink()
    assert manager.sync_folder(folder)["deleted"] == 1
    assert len(found(service, "라일락")) == 1
    (vault / "b.md").rename(vault / "c.md")
    manager.sync_folder(folder)
    assert len(found(service, "라일락")) == 1
    (vault / "c.md").unlink()
    manager.sync_folder(folder)
    assert found(service, "라일락") == []


def test_editing_one_of_two_identical_files_keeps_the_other(vault, service, manager):
    for name in ("a.md", "b.md"):
        (vault / name).write_text("# 공유\n\n라일락 메모", encoding="utf-8")
    folder = manager.add_folder(vault, space="vault")["id"]
    manager.sync_folder(folder)
    (vault / "a.md").write_text("# 공유\n\n해바라기 메모", encoding="utf-8")
    manager.sync_folder(folder)
    assert len(found(service, "라일락")) == 1 and len(found(service, "해바라기")) == 1


def test_document_the_user_uploaded_is_never_trashed_by_the_watcher(vault, service, manager):
    note = vault / "upload.md"
    note.write_text("# 직접 올림\n\n라일락 자료", encoding="utf-8")
    uploaded = service.ingest_bytes("upload.md", note.read_bytes(), space="vault", client="web")["id"]
    folder = manager.add_folder(vault, space="vault")["id"]
    manager.sync_folder(folder)
    note.unlink()
    assert manager.sync_folder(folder)["deleted"] == 1
    assert found(service, "라일락") == [uploaded]


def test_missing_folder_is_skipped_without_losing_documents(tmp_path, vault, service, manager):
    unplugged = tmp_path / "drive"
    unplugged.mkdir()
    (unplugged / "kept.md").write_text("# 외장\n\n라일락 원고", encoding="utf-8")
    missing = manager.add_folder(unplugged, space="vault")["id"]
    manager.sync_folder(missing)
    shutil.move(unplugged, tmp_path / "elsewhere")
    present = manager.add_folder(vault, space="vault")["id"]
    (vault / "new.md").write_text("# 내부\n\n해바라기 원고", encoding="utf-8")

    results = {r["folder_id"]: r for r in manager.sync_all()}
    assert "missing on disk" in results[missing]["error"]
    assert results[present]["added"] == 1
    assert len(found(service, "라일락")) == 1 and len(found(service, "해바라기")) == 1


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs directory permissions that block reading")
@pytest.mark.parametrize("locked", ["", "private"])
def test_unreadable_directory_is_not_mistaken_for_deleted_files(vault, service, manager, locked):
    (vault / "private").mkdir()
    (vault / "private" / "note.md").write_text("# 잠금\n\n라일락 비밀", encoding="utf-8")
    folder = manager.add_folder(vault, space="vault")["id"]
    manager.sync_folder(folder)
    target = vault / locked
    target.chmod(0)
    try:
        manager.sync_all()
        with pytest.raises(WatchError, match="cannot be read"):
            manager.add_folder(target)
    finally:
        target.chmod(0o755)
    assert len(found(service, "라일락")) == 1


def test_simultaneous_sync_of_one_folder_is_refused_not_duplicated(vault, service, manager):
    (vault / "a.md").write_text("# A\n\n라일락", encoding="utf-8")
    folder = manager.add_folder(vault, space="vault")["id"]
    assert manager.lease.acquire(f"sync:{folder}", "other", 30.0)[0]
    blocked = manager.sync_folder(folder)
    assert blocked["in_progress"] is True and blocked["added"] == 0
    manager.lease.release(f"sync:{folder}", "other")
    assert manager.sync_folder(folder)["added"] == 1


def test_idle_worker_keeps_its_lease_and_notices_new_folders_and_files(tmp_path, vault, home, service, manager):
    settings = fast_settings(home)
    worker = BackgroundWorker(home, settings, owner_id="first")
    standby = BackgroundWorker(home, settings, owner_id="second")
    worker.start()
    try:
        assert wait_until(lambda: manager.lease.holder(WATCHER_ROLE) is not None)
        standby.start()
        manager.add_folder(vault, space="vault")
        time.sleep(settings["watch"]["lease_ttl_seconds"] * 3)
        assert manager.lease.holder(WATCHER_ROLE)["owner_id"] == "first"
        (vault / "live.md").write_text("# 실시간\n\n라일락 감지", encoding="utf-8")
        assert wait_until(lambda: len(found(service, "라일락")) == 1)
        (vault / "live.md").write_text("# 실시간\n\n해바라기 감지", encoding="utf-8")
        assert wait_until(lambda: found(service, "라일락") == [] and len(found(service, "해바라기")) == 1)
        second = tmp_path / "second"
        second.mkdir()
        (second / "later.md").write_text("# 나중\n\n민들레 추가", encoding="utf-8")
        manager.add_folder(second, space="vault")
        assert wait_until(lambda: len(found(service, "민들레")) == 1)
        worker.stop()
        assert wait_until(lambda: (manager.lease.holder(WATCHER_ROLE) or {}).get("owner_id") == "second")
    finally:
        worker.stop()
        standby.stop()


def test_mcp_server_syncs_folders_and_backs_up_without_extra_commands(vault, home, service, manager):
    (vault / "auto.md").write_text("# 자동\n\n라일락 수집", encoding="utf-8")
    manager.add_folder(vault, space="vault")
    params = StdioServerParameters(
        command=shutil.which("gonlith"), args=["serve"], env={**os.environ, HOME_ENV: str(home)}
    )

    async def main():
        async with Client(params) as client:
            with anyio.fail_after(10):
                while True:
                    result = await client.call_tool("search", {"query": "라일락", "space": "vault"})
                    if result.structured_content["results"] and list_backups(home, service.settings):
                        return result.structured_content["results"]
                    await anyio.sleep(0.05)

    assert len(anyio.run(main)) == 1


def test_background_can_be_turned_off(vault, home, manager):
    settings = load_settings(home)
    settings["watch"]["background"] = False
    manager.add_folder(vault)
    with TestClient(create_web_app(home, settings, host="127.0.0.1", port=8765), base_url="http://127.0.0.1:8765"):
        time.sleep(0.2)
        assert manager.lease.holder(WATCHER_ROLE) is None


def test_backup_is_due_only_after_the_interval_and_only_when_something_changed(home, service):
    settings, connection = service.settings, service.store.connection
    tomorrow = datetime.now(timezone.utc) + timedelta(hours=settings["storage"]["backup_interval_hours"], minutes=1)
    assert backup_due(home, connection, settings) is False
    service.remember("첫 기억", category="fact", source="conversation", client="test")
    assert backup_due(home, connection, settings) is True
    create_backup(home, connection, settings)
    assert backup_due(home, connection, settings, now=tomorrow) is False
    service.remember("둘째 기억", category="fact", source="conversation", client="test")
    assert backup_due(home, connection, settings) is False
    assert backup_due(home, connection, settings, now=tomorrow) is True
    disabled = {**settings, "storage": {**settings["storage"], "backup_interval_hours": 0}}
    assert backup_due(home, connection, disabled, now=tomorrow) is False


def test_unverifiable_backup_is_discarded_and_good_backups_stay(home, service):
    service.remember("보존할 기억", category="fact", source="conversation", client="test")
    good = create_backup(home, service.store.connection, service.settings)["name"]
    raw = sqlite3.connect(home / service.settings["storage"]["database_file"], isolation_level=None)
    raw.execute("UPDATE contents SET content = x'00' WHERE position = 1")
    raw.close()
    with pytest.raises(WatchError):
        create_backup(home, service.store.connection, service.settings)
    assert [p.name for p in (home / service.settings["storage"]["backups_dir"]).iterdir()] == [good]


def test_vacuum_into_backup_rotation_cli_and_web_api(tmp_path, home):
    settings = load_settings(home)
    settings["storage"]["backup_keep_count"] = 2
    vault = tmp_path / "web-vault"
    vault.mkdir()
    (vault / "doc.md").write_text("# 웹 감시 문서\n\n웹 API로 등록한 폴더.\n", encoding="utf-8")

    service = MemoryService(home, settings, session="bk-test")
    try:
        service.remember("백업 대상 기억", category="fact", source="conversation", client="test")
        for _ in range(3):
            out = create_backup(home, service.store.connection, settings)
            assert out["verified_ok"] is True and out["entries"] >= 2
            time.sleep(0.01)
        assert len(list_backups(home, settings)) == 2
    finally:
        service.close()

    runner = CliRunner()
    bk_cli = runner.invoke(cli_app, ["backup", "--json"])
    assert bk_cli.exit_code == 0 and '"verified_ok": true' in bk_cli.stdout
    add_cli = runner.invoke(cli_app, ["watch", "add", str(vault), "--json"])
    assert add_cli.exit_code == 0 and '"added": 1' in add_cli.stdout
    sync_cli = runner.invoke(cli_app, ["watch", "sync", "--json"])
    assert sync_cli.exit_code == 0 and '"unchanged": 1' in sync_cli.stdout

    app = create_web_app(home, settings, host="127.0.0.1", port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get(f"/auth?token={app.state.launch_token}").status_code == 200
        listed = client.get("/api/watch-folders").json()
        assert len(listed["folders"]) == 1 and len(listed["backups"]) >= 1
        bk_web = client.post("/api/backups")
        assert bk_web.status_code == 201 and bk_web.json()["verified_ok"] is True
