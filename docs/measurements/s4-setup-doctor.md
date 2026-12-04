# S4 setup 마법사 · doctor · 클라이언트 자동 연결 측정 (2026-12-04)

> 설계: [`docs/design.md`](../design.md) §11.2, §11.4, §12.1, §16 S4, §17 · 조사: [`docs/research.md`](../research.md) §12 (V4·V14)
> 환경: M5 Max, macOS 26.6.2 (arm64), Python 3.14.4, `mcp` 2.3.0.
> 재현: `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest -q`

## 1. 설치 · 연결 단계 수 비교 (`docs/design.md` §16·§17)

기준선: 클라이언트별 설정 파일 경로를 직접 찾고 JSON을 수동 편집해 MCP 서버를 등록하는 방식.

| 항목 | 기준선 (JSON 수동 편집) | Gonlith S4 (`gonlith setup` / 웹 연결 탭) | 차이 |
| :--- | :--- | :--- | :--- |
| 수동 편집 파일 수 | 클라이언트당 1개 (6종이면 6개) | **0개** | **수동 편집 0** |
| 클라이언트 1종 연결 단계 | 경로 조회 → 파일 열기 → 실행 파일 절대경로 확인 → JSON 편집 → 저장 (5단계, 구문 오류 위험) | `gonlith setup --client <id>` 1명령 또는 웹 `연결` 탭 1클릭 (기존 파일 자동 백업 후 원자 교체) | **1단계 완료**, 기존 서버 보존 |
| 프로젝트별 공간 설정 | 프로젝트 설정 파일에 `GONLITH_SPACE` 수동 작성 | `gonlith setup --client <id> --project <경로>`로 폴더 이름 자동 채움 | 수동 입력 0 |
| 연결 정상 여부 확인 | 클라이언트 재시작 후 로그 수동 확인 | `gonlith doctor` 1명령 (실행 파일·저장소 무결성·라이브 stdio 프로브·클라이언트 상태 일괄 확인) | 즉시 진단 |

## 2. MCP 서버 시작 · 라이브 프로브 지연 (10회 측정)

`probe_stdio_server()`로 `gonlith serve` 하위 프로세스를 새로 기동해 MCP 핸드셰이크 → `list_tools` → `gonlith://status` 읽기까지 왕복 시간을 측정했다.

| 지표 | p50 | p95 | 최대 |
| :--- | :--- | :--- | :--- |
| `gonlith serve` 프로세스 기동 + MCP 프로브 | **311.1 ms** | **368.5 ms** | **368.5 ms** |

## 3. 회귀 · 안전성 시험 (`tests/test_setup.py`)

* 전체 `pytest`: **126/126 통과** (11.51 s, S4 신규 6건 포함).
* **외부 데이터 파일 검증:** `src/gonlith/clients.toml` 6종(Claude Desktop·Claude Code·Cursor·VS Code·Gemini CLI·LM Studio)의 공식 출처 URL·확인일(`2026-12-04`)·로컬/외부 구분 확인.
* **백업·보존·오류 방어:** 연결/해제 전 `.gonlith.bak` 자동 백업, 기존 타 MCP 서버 키 보존, 손상된 JSON 설정 파일 거부(원본 무손상), `--dry-run`/`--snippet` 시 디스크 무변경, 절대 실행 경로 기록 확인.
* **프로젝트 스코프:** Claude Code(`.mcp.json`, `mcpServers`)와 VS Code(`.vscode/mcp.json`, `servers` + `type: "stdio"`) 모두 `GONLITH_SPACE=<프로젝트 폴더명>` 자동 주입 확인.
* **웹 UI 연결 탭:** `/api/clients`·`/api/clients/{id}/connect`·`/api/clients/{id}/disconnect`·`/api/doctor` 엔드포인트 정상 동작 확인.
