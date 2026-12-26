# TextIndex에서 지운 글의 흔적이 파일에 남는지와 속도를 FTS5 기본값과 비교하는 측정 (docs/measurements/release-install.md §5)
import argparse
import random
import string
import tempfile
import time
from pathlib import Path
from statistics import median

from gonlith import TextIndex

COMMON_WORDS = "배포 일정 회의 예산 담당 여행 숙소 음식 건강 운동 계획 정리 자료 연구 결과 검토 고객 문의 답변 설계".split()
WORD_CHARS, TRACE_CHARS, WORDS_PER_TEXT, SEARCHES = 16, 6, 3, 100


def timed(samples, action, *values):
    started = time.perf_counter()
    action(*values)
    samples.append((time.perf_counter() - started) * 1000)


def measure(folder, erase, texts, deletes, seed):
    rng = random.Random(seed)
    path = Path(folder) / f"erase-{erase}.db"
    unique = {
        f"text-{number}": ["".join(rng.choices(string.ascii_lowercase, k=WORD_CHARS)) for _ in range(WORDS_PER_TEXT)]
        for number in range(texts)
    }
    put, delete, search = [], [], []
    with TextIndex(path) as index:
        if not erase:
            index._connection.execute("INSERT INTO chunk_fts(chunk_fts, rank) VALUES ('secure-delete', 0)")
        for key, (heading, *words) in unique.items():
            paragraphs = [f"{' '.join(rng.choices(COMMON_WORDS, k=60))} {word}" for word in words * 3]
            timed(put, index.put, key, "\n\n".join([f"# {heading}", *paragraphs]))
        gone = rng.sample(sorted(unique), deletes)
        for key in gone:
            timed(delete, index.delete, key)
        for _ in range(SEARCHES):
            timed(search, index.search, " ".join(rng.choices(COMMON_WORDS, k=3)))
    data = path.read_bytes()
    words = [word for key in gone for word in unique[key]]
    left = sum(any(word[i : i + TRACE_CHARS].encode() in data for i in range(WORD_CHARS - TRACE_CHARS + 1)) for word in words)
    print(
        f"{'secure-delete' if erase else 'FTS5 default'}: traces {left}/{len(words)}, p50 ms "
        f"put {median(put):.1f}, delete {median(delete):.1f}, search {median(search):.1f}"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--texts", type=int, default=1000)
    parser.add_argument("--deletes", type=int, default=300)
    parser.add_argument("--seed", type=int, default=20261226)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory() as folder:
        for erase in (False, True):
            measure(folder, erase, options.texts, options.deletes, options.seed)
