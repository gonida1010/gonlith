# Markdown 거울 폴더의 자동 생성·분류 배치·front matter·수동 편집 수집함 보관·휴지통 제거·hidden 공간 차단·순환 경로 방지를 확인하는 시험 (docs/design.md §7.4)
import os

from gonlith import mirror, verify
from gonlith.config import load_settings
from gonlith.mirror import is_inside_mirror
from gonlith.service import MemoryService


def test_mirror_generates_front_matter_and_tracks_revise_trash_restore(home):
    settings = load_settings(home)
    service = MemoryService(home, settings, session="m1")
    try:
        saved = service.remember(
            "다크 로스트 커피 선호",
            category="preference",
            source="conversation",
            client="claude",
            tags=["커피"],
        )
        mirror_file = home / "mirror" / "personal" / "preference.md"
        assert mirror_file.is_file()
        text = mirror_file.read_text(encoding="utf-8")
        assert 'generated_by: "gonlith"' in text
        assert f"ids: [{saved['id']}]" in text
        assert 'origins: ["own"]' in text
        assert settings["mirror"]["header_notice"] in text
        assert "다크 로스트 커피 선호" in text

        service.revise(saved["id"], content="산미 없는 다크 로스트 선호", category="fact", pinned=True, client="web-ui")
        assert not mirror_file.exists()
        fact_file = home / "mirror" / "personal" / "fact.md"
        assert fact_file.is_file()
        revised_text = fact_file.read_text(encoding="utf-8")
        assert "산미 없는 다크 로스트 선호" in revised_text and "pinned" in revised_text

        service.forget(saved["id"], client="web-ui")
        assert not fact_file.exists()

        service.restore(saved["id"], client="web-ui")
        assert fact_file.is_file() and "산미 없는 다크 로스트 선호" in fact_file.read_text(encoding="utf-8")
    finally:
        service.close()


def test_manual_edit_in_mirror_is_preserved_in_inbox_before_overwrite(home):
    settings = load_settings(home)
    service = MemoryService(home, settings, session="m2")
    try:
        saved = service.remember("원래 기억 내용", category="fact", source="conversation", client="test")
        mirror_file = home / "mirror" / "personal" / "fact.md"
        manual_text = mirror_file.read_text(encoding="utf-8") + "\n사용자가 직접 적은 메모\n"
        mirror_file.write_text(manual_text, encoding="utf-8")

        service.remember("새로 추가된 기억", category="fact", source="conversation", client="test")
        inbox_files = list((home / "inbox").rglob("fact.md"))
        assert len(inbox_files) == 1
        assert "사용자가 직접 적은 메모" in inbox_files[0].read_text(encoding="utf-8")
        refreshed = mirror_file.read_text(encoding="utf-8")
        assert "원래 기억 내용" in refreshed and "새로 추가된 기억" in refreshed
        assert "사용자가 직접 적은 메모" not in refreshed
        assert saved["id"] == 1
    finally:
        service.close()


def test_hidden_space_never_leaks_to_mirror_and_loop_guard_detects_overlap(home):
    settings = load_settings(home)
    settings["spaces"]["visibility"] = {"secret-diary": "hidden"}
    service = MemoryService(home, settings, session="m3")
    try:
        service.remember("비밀 공간 개인 기록", space="secret-diary", category="note", source="conversation", client="test")
        service.remember("일반 공간 기록", space="personal", category="fact", source="conversation", client="test")
        mirror_root = home / "mirror"
        all_files = [p.relative_to(mirror_root).as_posix() for p in mirror_root.rglob("*.md")]
        assert all_files == ["personal/fact.md"]
        assert not any("secret-diary" in path for path in all_files)
        assert is_inside_mirror(mirror_root / "personal", mirror_root) is True
        assert is_inside_mirror(home, mirror_root) is True
        assert is_inside_mirror(home / "notes", mirror_root) is False
    finally:
        service.close()


def test_mirror_is_independent_of_search_index_and_blocks_path_traversal(home):
    settings = load_settings(home)
    service = MemoryService(home, settings, session="m4")
    try:
        service.remember("경로 탈출 차단 시험", space="../outside", category="fact", source="conversation", client="test")
        assert not (home / "outside").exists()
        mirrored = list((home / "mirror").rglob("*.md"))
        assert len(mirrored) == 1
        assert mirrored[0].resolve().is_relative_to((home / "mirror").resolve())
        service.store.connection.execute("DELETE FROM search_fts")
        assert "경로 탈출 차단 시험" in mirrored[0].read_text(encoding="utf-8")
    finally:
        service.close()


def test_files_held_open_by_another_program_on_windows_do_not_stop_saving(home, monkeypatch):
    settings = load_settings(home)
    real_replace = os.replace

    def busy(*_paths):
        raise PermissionError("in use")

    monkeypatch.setattr(mirror, "FILE_BUSY_ERRORS", (PermissionError,))
    monkeypatch.setattr(verify, "FILE_BUSY_ERRORS", (PermissionError,))
    service = MemoryService(home, settings, session="m5")
    try:
        service.remember("첫 기억", category="fact", source="conversation", client="test")
        monkeypatch.setattr(os, "replace", busy)
        service.remember("파일이 잠긴 동안의 기억", category="fact", source="conversation", client="test")
        monkeypatch.setattr(verify, "load_checkpoint", busy)
        service.refresh()
        assert service.status()["integrity_ok"] is True
    finally:
        service.close()
    monkeypatch.undo()
    assert os.replace is real_replace
    reopened = MemoryService(home, settings, session="m6")
    try:
        assert reopened.state.ok and len(reopened.state.memories) == 2
        assert "파일이 잠긴 동안의 기억" in (home / "mirror" / "personal" / "fact.md").read_text(encoding="utf-8")
        assert verify.load_checkpoint(home / "checkpoint.txt")[1] == reopened.state.size
    finally:
        reopened.close()
