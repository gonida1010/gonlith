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
