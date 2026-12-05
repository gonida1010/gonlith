# S5 문서 수집 1차 측정 (2026-12-04)

> 설계: [`docs/design.md`](../design.md) §8.1–§8.3, §11.1, §16 S5, §17 · 근거: [`docs/research.md`](../research.md) §8
> 환경: M5 Max, macOS 26.6.2 (arm64), Python 3.14.4, SQLite 3.53.0, `pypdf` 7.2.0, `markitdown` 0.1.9 (`mammoth` 1.13.0), `trafilatura` 2.4.0, `mcp` 2.3.0.
> 재현: `PATH="$PWD/.venv/bin:$PATH" .venv/bin/python -m pytest -q`

## 1. Contextual Chunking A/B 비교 (`docs/design.md` §8.2, §16)

공통 절 제목(`설치 방법`·`성능`·`한계`)을 가진 한국어 기술 문서 6건(18개 조각)과 문서명+절 기준 질의 12건에서 비교했다.

| 방식 | R@1 | R@5 | MRR | 비고 |
| :--- | :--- | :--- | :--- | :--- |
| 기준선 (조각 본문만 색인, 맥락 머리말·헤딩 없음) | 0.0833 | 0.0833 | 0.0833 | 본문에 문서 제목이 반복되지 않으면 어떤 문서의 절인지 구분 실패 |
| **Contextual Chunking** (`[문서 제목 > 상위 헤딩]` + `heading_tokens` BM25F) | **1.0000** | **1.0000** | **1.0000** | **+0.9167**, LLM에 반환되는 조각 자체에도 출처 절 맥락 보존 |

## 2. 형식별 수집 · 안전장치 · 지연

| 항목 | 측정 결과 | 비고 |
| :--- | :--- | :--- |
| 지원 형식 회귀 (`.md`·`.txt`·`.pdf`·`.docx`·`.html`·웹 URL) | **100% 통과** (`tests/test_ingest.py`) | 지연 임포트(`pypdf`·`markitdown`·`trafilatura`)로 변환기 호출 시에만 로딩 |
| 스캔 PDF 자동 감지 (`pdf_min_chars_per_page=40`) | **100% 검출** | 빈/스캔 PDF에서 `needs_ocr=true` + `ingest_problems` 기록 + `docling` 재추출 안내 |
| SSRF 차단 (`file://`·`ftp://`·`127.0.0.1`·`169.254.169.254`) | **100% 차단** | 리다이렉트 대상 IP까지 재검증 |
| 외부 출처 구획 · 세탁 추적 | **100% 적용** | 모든 `document` 조각 `origin="external"` 무작위 경계 구획 + 조회 후 `own` 저장 시 `derived_from` 자동 연결 |
| MCP 서버 콜드 기동 + 라이브 프로브 (5회) | p50 **314.8 ms** / 최대 **418.8 ms** | S4(311.1 ms) 대비 기동 오버헤드 +3.7 ms (지연 임포트 효과) |
| MCP Tasks (`io.modelcontextprotocol/tasks`) | `tasks/get`·`list`·`result`·`cancel` 통과 | SQLite `mcp_tasks` 영속 저장, 미협상 클라이언트는 동기 반환 폴백 |

## 3. 회귀 · 공급망 감사

* 전체 `pytest`: **132/132 통과** (12.94 s, S5 신규 5건 + 엣지케이스 회귀 포함).
* `scripts/check_startup_hooks.py`: 종료 코드 **0** (`pypdf`·`markitdown`·`trafilatura` 설치 후 공급망 검사 통과).
* `docling` 의존성 확인: `docling` 2.151~2.154가 `typer<0.28`을 요구해 `typer>=0.29`와 충돌함을 실측 확인 → 외부 CLI/별도 환경 호출(`ingest.docling_command`) 방식으로 격리 유지.
* **한계 (V11):** 현재 측정은 합성 PDF·문서 기준이다. 실제 공개 한국어 PDF 묶음(공공누리 등)에 대한 `pypdf` vs `markitdown` vs `docling` 문자 일치율 비교는 데이터 수집 후 S7 전 보강한다.

## 4. S5b 대본·AI 대화 내보내기·로컬 음성 어댑터 검증 (2026-12-04)

| 항목 | 측정 결과 | 비고 |
| :--- | :--- | :--- |
| 자막·대본 수집 (`.srt`·`.vtt` `<v 화자>` 태그·`.txt`) | **100% 통과** (`tests/test_ingest.py`) | 타임코드·화자 보존, Contextual Chunking 및 검색 연동 |
| AI 대화 내보내기 수집 (ChatGPT `mapping` · Claude `chat_messages` · 범용 `messages` JSON) | **100% 통과** (`tests/test_ingest.py`) | 대화 제목별 헤딩 분할로 `[파일명 > 대화 제목]` 맥락 유지 |
| 로컬 ASR 어댑터 (`whisper.cpp` CLI) + 원본 미보관 기본값 | **100% 통과** | `voice.keep_original_audio=false`일 때 `blobs/` 저장 0건, `keep_audio=True` 시에만 보관, 동의 안내문(`voice.consent_notice`) UI·CLI 노출 |
| CER 계산 유틸 (`compute_cer`) | **100% 통과** | 편집거리 기반 한국어 문자 오류율 산출 검증 |
| 실제 음성 CER 실측 (FLEURS 1.76 GB · MagicHub 619 MB) | **보류 (사용자 내려받기 승인 대기, D12·`docs/research.md` §9)** | 현재 맥에 `whisper-cli`·`ffmpeg`·음성 모델 미설치 확인 |
| 전체 `pytest` | **134/134 통과** (13.53 s) | 공급망 시작 훅·설정·주석 감사 결함 0건 |
