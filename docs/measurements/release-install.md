# 설치·연결 확인 기록: 배포 파일을 별도 환경에 설치해 본 결과 (2026-12-25)

> 설계: [`docs/design.md`](../design.md) §11.4, §16 · 환경: M5 Max, macOS (arm64), Python 3.11.15, Claude Code 2.1.330
> 모두 임시 폴더에서 했다. 실제 앱 설정은 바꾸지 않았다.

## 1. 설치 방식별로 AI 앱에 적히는 실행 경로

| 설치 방식 | 수정 전 | 수정 후 |
| :--- | :--- | :--- |
| `uv tool install` | 설치된 프로그램 | 설치된 프로그램 |
| 가상 환경 + `PATH`에 다른 gonlith | **다른 폴더의 gonlith** | 실행 중인 프로그램 |
| 가상 환경, `PATH`에 없음 | **실행되지 않는 `python -m gonlith`** | 실행 중인 프로그램 |
| `uvx`로 한 번 실행 | **uv 캐시 경로** (캐시를 비우면 끊김) | `uv tool run gonlith serve` (PyPI에 올린 뒤 동작) |

회귀 시험 2개(`tests/test_setup.py`)는 수정 전 코드에서 실패하고 수정 후 통과한다.

## 2. 실제 연결

| 앱 | 방법 | 결과 |
| :--- | :--- | :--- |
| Claude Code 2.1.330 | 임시 홈 폴더에 `connect_client`로 연결 후 `claude mcp list` | Connected |
| Claude Desktop | 앱은 있으나 설정 폴더가 없어 탐지되지 않음 → `/Applications/Claude.app`도 찾도록 수정 | 연결은 미확인 |
| VS Code, Cursor, Gemini CLI, LM Studio | 공식 문서만 확인 | 연결은 미확인 |

## 3. 그 밖에 찾은 것

* `numpy`와 `onnxruntime`을 직접 쓰면서 의존성에 적지 않았다. `markitdown`을 통해 우연히 설치되고 있었다. 직접 의존성으로 적었다.
* 배포 파일은 약 270 KB, 설치된 환경은 234 MB다.
* `scripts/install.sh`를 두 번 연속 실행해 새 설치와 갱신이 모두 되는 것을 확인했다. `scripts/install.ps1`은 이 기기에서 실행할 수 없어 GitHub 자동 시험으로 확인한다.

## 4. GitHub 자동 시험 첫 실행 (2026-12-26, `c9f85c8`)

| 시험 | macOS | Linux | Windows |
| :--- | :--- | :--- | :--- |
| 전체 시험 (Python 3.11, 3.14) | 통과 | 통과 | **시작하지 못함** |
| 설치 스크립트 + `doctor` | **실패** | 통과 | 통과 |

* **macOS 설치:** uv가 Python 3.15를 골랐고 `onnxruntime` 1.32.0에는 3.15용 파일이 없다. `uv pip compile --python-version 3.15`로 같은 오류를 재현했다. 설치 스크립트에 3.14를 지정했다.
* **Windows 시험:** `tests/test_watch.py`가 Windows에 없는 `os.geteuid()`를 불렀다. 권한으로 읽기를 막는 시험이라 Windows에서는 건너뛴다.
* **Windows에서 뒤이어 드러날 수 있어 함께 고친 것** (Windows에서 확인 전):
  * 다른 프로그램이 거울 파일이나 체크포인트를 열고 있으면 저장이 실패할 수 있다. 그 파일만 건너뛰고 다음에 맞춘다.
  * 음성 인식·PDF 변환 프로그램의 출력을 UTF-8로 읽는다.
  * 셸 스크립트로 만든 가짜 음성 인식기와 대소문자를 구분하는 경로 비교를 시험에서 고쳤다.

## 5. 지운 글이 파일에 남는지 (`TextIndex`)

`scripts/measure_text_index.py`. 합성 글 1,000개를 넣고 300개를 지운 뒤, 지운 글에만 있던 낱말 900개의 6글자 조각을 파일에서 찾았다. M5 Max, SQLite 3.53.0.

| 설정 | 흔적이 남은 낱말 | 넣기 p50 | 지우기 p50 | 찾기 p50 |
| :--- | :--- | :--- | :--- | :--- |
| FTS5 기본값 | 828 / 900 | 0.7 ms | 0.6 ms | 3.1 ms |
| 채택: `secure-delete` | **0 / 900** | 0.7 ms | 2.1 ms | 2.9 ms |

두 경우 모두 SQLite `secure_delete`는 켰다. 검색 점수는 같은 글을 넣은 기억 저장소의 문서 검색과 같다(`tests/test_library.py`).
