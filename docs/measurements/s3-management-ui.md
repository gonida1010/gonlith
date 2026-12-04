# S3 관리 화면 1차 측정 (2026-12-04)

> 설계: [`docs/design.md`](../design.md) §7.3, §12.1, §16 S3, §17 · 결정: [`docs/decisions.md`](../decisions.md) D13
> 환경: M5 Max, macOS 26.6.2 (arm64), Python 3.14.4, SQLite 3.53.0, `starlette` 1.10.0, `uvicorn` 0.54.0, `mcp` 2.3.0.
> 재현: `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest -q`

## 1. 관리 작업 단계 수 비교 (기준선: 기억 파일 직접 편집)

기준선: 사용자가 JSONL/Markdown 기억 파일을 편집기로 찾아 직접 수정·복구하는 흐름.

| 대표 관리 작업 | 기준선 (파일 직접 편집) | Gonlith S3 (localhost / MCP Apps 공용 UI) | 차이 |
| :--- | :--- | :--- | :--- |
| 개인 기억 찾아서 고치기 | 파일 열기 → 문자열 검색 → JSON/구문 맞춰 수정 → 저장 (4단계, 구문 오류 위험) | 검색/AI가 아는 나 → `보기·고치기` → 수정 후 `저장` (3클릭, 버전 자동 보존) | 구문 오류 0, 이전 버전 자동 보관 |
| 중요 표시(고정) | 파일 편집 + 별도 규칙 추가 필요 | 카드에서 `중요` 1클릭 (`pinned=true`, 검색 `pinned_boost` 즉시 반영) | 1클릭 완료 |
| 휴지통 이동 · 복구 | 별도 보관 파일 수동 이동 또는 삭제 후 복구 불가 | `휴지통으로` 1클릭 → 휴지통 탭 `복구` 1클릭 | 오삭제 복구 100% |
| 잘못된 수정 되돌리기 | 수동 백업/git 명령 필요 | 항목 상세 버전 이력(차이 보기) → `이 버전으로 되돌리기` 1클릭 또는 기록 탭 `되돌리기` 1클릭 (`gonlith undo <pos>`) | 되돌리기 성공 100%, 이력 무결성 유지 |

## 2. 공용 자산 크기 · 응답 지연 · MCP Apps 폴백 (200건 저장소, 30회 측정)

| 항목 | 측정값 | 비고 |
| :--- | :--- | :--- |
| 공용 정적 UI 크기 (`app.html` + `i18n.json` ko/en 내장) | **29,965 bytes (29.3 KB)** | 빌드 도구·외부 CDN 0개, 전문 용어(`Merkle`·`WAL`·`DSSE`) 0회 노출 |
| `GET /` p50 / p95 | **0.67 / 0.80 ms** | `127.0.0.1` 전용, `Host`·`Origin` 검사 + 일회용 토큰 → `HttpOnly; SameSite=Strict` 쿠키 |
| `GET /api/about-me` p50 / p95 | **1.59 / 1.76 ms** | 분류별 정렬 + `pinned` 우선 |
| `GET /api/memories?query=커피` p50 / p95 | **1.66 / 1.84 ms** | BM25F + `pinned` 보정 |
| `GET /api/history` p50 / p95 | **1.10 / 1.23 ms** | 시간 역순 변경 이력 + 미리보기 |
| MCP Apps (`io.modelcontextprotocol/ui`) 협상·폴백 | **100% 통과** | 지원 클라이언트(`apps_ui=true`, `ui://gonlith/app.html`, `text/html;profile=mcp-app`) · 미지원 클라이언트(`apps_ui=false`, 텍스트 요약 + localhost 안내 자동 폴백), `ui_*` 도구 10종 `visibility=["app"]` 격리 |

## 3. 회귀 · 보안 시험

* 전체 `pytest`: **116/116 통과** (9.54 s, 기존 S1·S2 110건 + S3 신규 6건).
* 보안 검증 (`tests/test_web.py`): 임의 `Host` 차단(403), 교차 출처 `Origin` 차단(403), 미인증 차단(401), 일회용 토큰 재사용 차단(403), `HttpOnly; SameSite=Strict` 쿠키 확인.
* 기록 계층 정합성 (`tests/test_store_verify.py`): `revise`·`restore` 항목의 엄격 검증, 휴지통 상태 수정 거부, 수정본 내용 변조 탐지 모두 통과.
