# 문서 조각 나누기 시험: 코드·표·문장이 끊기지 않고 내용이 빠지지 않으며, 규칙이 바뀌면 색인을 다시 만드는지 (docs/design.md §8.2)
from hypothesis import given
from hypothesis import strategies as st

from gonlith.chunking import chunk_markdown
from gonlith.config import load_settings
from gonlith.service import MemoryService


def bodies(markdown, size=600):
    return [chunk["raw_text"] for chunk in chunk_markdown("문서", markdown, max_chars=size)]


def test_comment_lines_inside_code_are_not_headings():
    code = "```bash\n# 패키지 설치\npip install x\n\n# 서버 실행\nx serve\n```"
    chunks = chunk_markdown("문서", f"# 설치\n\n아래를 실행한다.\n\n{code}\n\n## 다음\n\n끝이다.\n", max_chars=600)
    assert [chunk["heading_path"] for chunk in chunks] == ["문서 > 설치", "문서 > 설치 > 다음"]
    assert code in chunks[0]["text"]


def test_long_table_splits_between_rows_and_repeats_its_header():
    rows = [f"| 설정{number} | 값이 {number}일 때의 설명 |" for number in range(60)]
    parts = bodies("# 표\n\n| 이름 | 뜻 |\n|---|---|\n" + "\n".join(rows))
    assert len(parts) > 1
    assert all(part.startswith("| 이름 | 뜻 |\n|---|---|\n") for part in parts)
    assert [line for part in parts for line in part.splitlines()[2:]] == rows


def test_second_table_without_a_header_rule_does_not_borrow_the_first_header():
    text = "| 가 | 나 |\n|---|---|\n| 1 | 2 |\n\n" + "\n".join(f"| 행{number} | {'값' * 20} |" for number in range(20))
    parts = bodies(text, 200)
    assert all("| 가 |" not in part for part in parts[1:])
    assert sum(part.count("| 행0 |") + part.count("| 행1 |") for part in parts) == 2


def test_long_paragraph_splits_only_between_sentences():
    sentences = [f"이것은 {number}번째 문장이고 버전은 3.{number}이다." for number in range(60)]
    parts = bodies(" ".join(sentences), 300)
    assert len(parts) > 1
    assert " ".join(parts) == " ".join(sentences)
    assert all(part.endswith("이다.") for part in parts)


def test_wrapped_lines_stay_with_their_sentence():
    assert bodies("줄이 바뀐\n문장이다. 둘째 문장이 여기\n이어진다. 셋째.", 24) == ["줄이 바뀐\n문장이다.", "둘째 문장이 여기\n이어진다. 셋째."]


def test_paragraphs_are_kept_whole_when_they_fit():
    first, second = "가" * 150 + ".", "나" * 150 + "."
    assert bodies(f"{first}\n\n{second}", 220) == [first, second]


def test_list_items_without_full_stops_split_between_items():
    items = [f"- 준비물 {number}. 물과 수건 챙기기" for number in range(30)]
    parts = bodies("\n".join(items), 120)
    assert [line for part in parts for line in part.splitlines()] == items


def test_text_without_any_break_is_still_cut_to_size():
    parts = bodies("가" * 1500, 600)
    assert "".join(parts) == "가" * 1500 and max(map(len, parts)) <= 600


def test_long_code_splits_at_blank_lines_first():
    blocks = [f"def f{number}():\n    return {number}" for number in range(12)]
    parts = bodies("```python\n" + "\n\n".join(blocks) + "\n```", 100)
    assert len(parts) > 1 and all(any(block in part for part in parts) for block in blocks)


def test_heading_only_notes_stay_searchable():
    chunks = chunk_markdown("메모", "## 우유 사기\n\n## 약속\n\n### 치과\n\n### 회의\n\n세 시.\n\n## 빵 사기\n", max_chars=600)
    assert [chunk["heading_path"] for chunk in chunks] == ["메모 > 우유 사기", "메모 > 약속 > 치과", "메모 > 약속 > 회의", "메모 > 빵 사기"]


@given(st.text(alphabet=st.sampled_from("가나a1.!? \n-`*"), max_size=400), st.integers(min_value=20, max_value=200))
def test_no_text_is_lost_and_size_is_respected(text, size):
    parts = [chunk["raw_text"] for chunk in chunk_markdown("t", text, max_chars=size, contextual_headers=False)]
    assert "".join("".join(parts).split()) == "".join(text.split())
    assert all(0 < len(part) <= size for part in parts)


def test_changed_chunk_settings_rebuild_the_index_once(tmp_path, home):
    note = tmp_path / "guide.md"
    note.write_text("# 안내\n\n" + " ".join(f"{number}번째 문장이다." for number in range(200)), encoding="utf-8")
    settings = load_settings(home)
    service = MemoryService(home, settings, session="a")
    document = service.ingest_file(note)["id"]
    before = service.index.document_chunk_count(document)
    service.close()
    settings["ingest"]["chunk_max_chars"] = 200
    service = MemoryService(home, settings, session="b")
    assert service.index.document_chunk_count(document) > before
    stamp = service.index.chunk_stamp()
    service.close()
    service = MemoryService(home, settings, session="c")
    assert service.index.chunk_stamp() == stamp
    service.close()
