# 감시 폴더(추가·변경·삭제 휴지통·순환 방지·원본 미복사), SQLite 리스 인계, 영속 작업 큐, watchfiles 라이브 감지, VACUUM INTO 백업을 확인하는 시험 (docs/design.md §6, §8.4)
import threading
import time

import pytest
from starlette.testclient import TestClient
from typer.testing import CliRunner

from gonlith.cli import app as cli_app
from gonlith.config import load_settings
from gonlith.service import MemoryService
from gonlith.watch import JobQueue, WatchError, WatchManager, WorkerLease, create_backup, list_backups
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


def test_live_watchfiles_detects_new_and_updated_files(tmp_path, home):
    settings = load_settings(home)
    settings["watch"]["debounce_ms"] = 100
    vault = tmp_path / "live-vault"
    vault.mkdir()
    stop_event = threading.Event()
    errors = []

    def runner():
        svc = MemoryService(home, settings, session="live-worker")
        try:
            mgr = WatchManager(svc)
            mgr.add_folder(vault, space="live")
            mgr.watch_live("live-owner", stop_event=stop_event)
        except Exception as err:
            errors.append(err)
        finally:
            svc.close()

    thread = threading.Thread(target=runner, daemon=True)
    thread.start()
    time.sleep(0.35)
    t0 = time.perf_counter()
    (vault / "realtime.md").write_text("# 실시간 감지\n\nwatchfiles가 즉시 색인합니다.\n", encoding="utf-8")

    found_ms = None
    deadline = time.perf_counter() + 5.0
    while time.perf_counter() < deadline:
        check = MemoryService(home, settings, session="live-reader")
        try:
            hits = check.search("실시간 감지", spaces=["live"], limit=5, kinds=["document"])["results"]
            if hits:
                found_ms = (time.perf_counter() - t0) * 1000
                break
        finally:
            check.close()
        time.sleep(0.1)

    stop_event.set()
    thread.join(timeout=5.0)
    assert not errors
    assert found_ms is not None and found_ms < 5000.0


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
    assert sync_cli.exit_code == 0 and '"acquired": true' in sync_cli.stdout

    app = create_web_app(home, settings, host="127.0.0.1", port=8765)
    with TestClient(app, base_url="http://127.0.0.1:8765") as client:
        assert client.get(f"/auth?token={app.state.launch_token}").status_code == 200
        listed = client.get("/api/watch-folders").json()
        assert len(listed["folders"]) == 1 and len(listed["backups"]) >= 1
        bk_web = client.post("/api/backups")
        assert bk_web.status_code == 201 and bk_web.json()["verified_ok"] is True
