# 다른 프로그램이 쓰는 TextIndex: 넣기·찾기·지우기, 지운 글의 바이트 잔존 0, 기억 저장소와 분리, 동시 사용을 확인하는 시험 (docs/design.md §9.1)
import multiprocessing
import random
import sqlite3
import string

import pytest

from gonlith import TextIndex, library
from gonlith.config import load_settings
from gonlith.service import MemoryService

PROCESSES = 4
TEXTS_PER_PROCESS = 10


def _secret(rng):
    return "".join(rng.choices(string.ascii_lowercase, k=16))


def _traces(folder, word):
    data = b"".join(path.read_bytes() for path in folder.iterdir())
    return [word[i : i + 6] for i in range(len(word) - 5) if word[i : i + 6].encode() in data]


def test_put_search_replace_and_delete(tmp_path):
    path = tmp_path / "docs.db"
    with TextIndex(path) as index:
        index.put("trip", "# 준비\n\n제주도 여행은 렌터카로 다닌다\n\n# 숙소\n\n협재 해변 근처", title="여행 계획")
        index.put("menu", "저녁은 된장찌개")
        hit = index.search("렌터카")[0]
        assert (hit["key"], hit["title"], hit["heading"]) == ("trip", "여행 계획", "여행 계획 > 준비")
        assert hit["text"].endswith("제주도 여행은 렌터카로 다닌다") and "[" not in hit["text"]
        index.put("trip", "부산 여행은 기차로 간다")
        assert index.search("렌터카") == [] and index.search("기차")[0]["title"] == "trip"
        assert index.delete("trip") is True and index.delete("trip") is False
        assert index.search("기차") == []
    with TextIndex(path) as index:
        assert [hit["key"] for hit in index.search("된장찌개", limit=1)] == ["menu"]
        for wrong in (0, 101, True, "3"):
            with pytest.raises(ValueError):
                index.search("된장찌개", limit=wrong)
        for key, text in (("", "x"), ("x", " "), (None, "x"), ("x", None)):
            with pytest.raises(ValueError):
                index.put(key, text)


def test_deleted_and_replaced_texts_leave_no_bytes_in_the_file(tmp_path):
    rng = random.Random(7)
    folder = tmp_path / "library"
    folder.mkdir()
    secrets = {f"doc-{number}": [_secret(rng) for _ in range(5)] for number in range(120)}
    with TextIndex(folder / "docs.db") as index:
        for key, words in secrets.items():
            index.put(key, f"# {words[0]}\n\n" + " ".join(words[1:]), title=f"title {words[0]}")
        assert all(_traces(folder, word) for word in secrets["doc-60"])
        gone = rng.sample(sorted(secrets), 60)
        for number, key in enumerate(gone):
            if number % 2:
                index.delete(key)
            else:
                index.put(key, "교체한 글")
        assert [word for key in gone for word in secrets[key] if _traces(folder, word)] == []
        kept = sorted(set(secrets) - set(gone))
        assert all(index.search(secrets[key][1])[0]["key"] == key for key in kept)


def test_uses_its_own_file_and_ranks_like_the_document_search(home, tmp_path):
    service = MemoryService(home, load_settings(home), session="library")
    try:
        texts = {f"회의 {n}": f"# 회의 {n}\n\n배포 일정은 {n}월이다. 담당은 {n % 3}팀이다.\n\n예산 {n * 10}만원" for n in range(1, 13)}
        size = service.state.size
        with TextIndex(tmp_path / "docs.db") as index:
            for title, text in texts.items():
                index.put(title, text)
            service.refresh()
            assert service.state.size == size
            for title, text in texts.items():
                service.ingest_bytes(f"{title}.md", text.encode("utf-8"))
            for query in ("7월 배포 일정", "예산 120만원", "2팀 담당"):
                stored = service.search(query, limit=10, kinds=["document"])["results"]
                assert [hit["score"] for hit in index.search(query)] == pytest.approx([hit["score"] for hit in stored])
    finally:
        service.close()
    before = (home / "gonlith.db").read_bytes()
    with pytest.raises(ValueError, match="another program"):
        TextIndex(home / "gonlith.db")
    assert (home / "gonlith.db").read_bytes() == before


def test_changed_index_rules_rebuild_from_the_kept_texts(tmp_path, monkeypatch):
    path = tmp_path / "docs.db"
    with TextIndex(path) as index:
        index.put("a", "라일락 정원")
    monkeypatch.setattr(library, "SCHEMA_VERSION", "next")
    broken = sqlite3.connect(path)
    broken.execute("DELETE FROM doc_chunks")
    broken.commit()
    broken.close()
    with TextIndex(path) as index:
        assert index.search("라일락")[0]["key"] == "a"


def _put_many(path, barrier, worker):
    barrier.wait()
    with TextIndex(path) as index:
        for number in range(TEXTS_PER_PROCESS):
            index.put(f"{worker}-{number}", f"작업자 {worker} 문서 {number}")
            index.put("shared", f"공유 문서 {worker}")


def test_processes_opening_a_new_file_together_lose_nothing(tmp_path):
    path = tmp_path / "docs.db"
    context = multiprocessing.get_context("spawn")
    barrier = context.Barrier(PROCESSES)
    workers = [context.Process(target=_put_many, args=(path, barrier, worker)) for worker in range(PROCESSES)]
    for process in workers:
        process.start()
    for process in workers:
        process.join()
    assert [process.exitcode for process in workers] == [0] * PROCESSES
    with TextIndex(path) as index:
        found = {hit["key"] for hit in index.search("문서", limit=100)}
    assert found == {f"{w}-{n}" for w in range(PROCESSES) for n in range(TEXTS_PER_PROCESS)} | {"shared"}
