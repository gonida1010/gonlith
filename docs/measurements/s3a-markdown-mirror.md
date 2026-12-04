# S3a Markdown 거울 폴더 측정 (2026-12-04)

> 설계: [`docs/design.md`](../design.md) §7.4, §16 S3a, §17 · 결정: [`docs/decisions.md`](../decisions.md) D11
> 환경: M5 Max, macOS 26.6.2 (arm64), Python 3.14.4, SQLite 3.53.0.
> 재현: `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest -q`

## 1. 일치율 · 누출 · 반영 지연 (150건 활성 기억 + `hidden` 공간 1건, `fullfsync=false`)

| 항목 | 측정값 | 목표 (`docs/design.md` §16·§17) |
| :--- | :--- | :--- |
| 저장소 ↔ 거울 내용 일치율 | **150/150 (100.0%)** | 100% |
| `hidden` 공간 누출 건수 | **0건** | 0 |
| 증분 `remember` + 거울 반영 p50 / p95 (50회) | **0.828 / 0.970 ms** | 변경 즉시 반영 |
| 변경 없는 전체 동기화 검사 (150건) | **0.698 ms** | 최소 디스크 쓰기 |

## 2. 기능 · 안전성 회귀 시험 (`tests/test_mirror.py`)

* 전체 `pytest`: **120/120 통과** (10.47 s, S3a 신규 4건 포함).
* **배치·front matter·안내문:** `<mirror>/<space>/<category>.md` 구조, YAML front matter(`generated_by`, `space`, `category`, `ids`, `sources`, `clients`, `origins`, `updated_at`), 상단 자동 생성 안내문(`mirror.header_notice`) 확인.
* **수정·휴지통·복구 연동:** `revise`(분류 변경 포함) 시 이전 파일 정리 및 새 파일 갱신, `forget` 시 거울에서 즉시 제거, `restore` 시 자동 복원 확인.
* **수동 편집 보호:** 사용자가 거울 파일을 직접 수정한 상태에서 저장소 변경이 발생하면 덮어쓰기 전에 `<inbox>/<timestamp>/<rel_path>`에 수동 수정본을 자동 보관한 뒤 새 거울을 원자적 교체(`os.replace`)로 기록.
* **순환·경로 탈출·색인 독립:** `is_inside_mirror()`로 거울 포함/중첩 감시 경로 감지, `../outside` 등 공간명 경로 탈출 차단, `search_fts` 삭제와 무관하게 동작 확인.
