# 할 일 목록 (gonlith)

> **규칙**
> - 한 건 = 체크박스 한 줄. 할 일은 `- [ ]`, 끝나면 `- [x]`로 바꾼다.
> - 설명은 한 줄. 줄바꿈·하위 설명·첨부 금지.
> - **이 파일은 절대 기록(로그) 파일이 아니다.** 날짜·결과·수치·경과·회고는 쓰지 않는다. 그런 내용은 설계 문서나 산출물에 남긴다.
> - 용도: AI 세션이 바뀌거나 다른 AI와 함께 구현할 때 **어디까지 했는지** 확인하는 용도.
> - 위에서 아래로 진행 순서다. **처음 나오는 `- [ ]`이 지금 이어서 할 항목이다.** 단, 맨 아래 "사용자 확인" 절은 사용자 몫이라 순서에서 제외한다.
> - 새 세션은 작업 시작 전에 이 파일부터 읽고, 항목을 끝낼 때마다 바로 체크한다.
> - 쓴(또는 쓰기로 정한) 도구·스킬·오픈소스는 줄 끝 `·` 뒤에 이름이나 링크만 적는다. 설명은 쓰지 않는다.
> - 설계 `docs/design.md`, 근거 `docs/research.md`, 결정 `docs/decisions.md`. "(D숫자 대기)" 항목은 `docs/decisions.md`의 사용자 결정 전에는 시작하지 않는다.

## 준비

- [x] 이름(Gonlith)·라이선스(Apache-2.0)·공개 저장소 생성 · GitHub
- [x] 저장소 받기, 프로젝트 규칙(AGENTS·CLAUDE·GEMINI)과 할 일 목록 추가
- [x] 경쟁 프로젝트 내부 기능 재확인 (`docs/research.md` §1, §7) · mem0, Hindsight, cognee, graphiti, basic-memory, mcp-memory-service
- [x] 설계 3판(보안 중심) 작성·재검토 2회, 보호 모드 초안으로 보관 (`docs/protection-mode.md`)
- [x] 설계 4판: 편한 범용 기억·지식 저장소 + 쉬운 관리 중심으로 전환 (`docs/design.md`)
- [x] 규칙에 문서 경로 표 추가 (`AGENTS.md` Project Documents)
- [x] 구현 전 체크포인트: 저장·MCP·화면·수집 기술 선택 (`docs/design.md` §15) · mcp, markitdown, pypdf, trafilatura, watchfiles, kiwipiepy

## S0 개발 환경

- [x] pyproject와 uv 해시 고정 lock, exclude-newer 설정 · uv
- [x] gitleaks pre-commit 훅 · gitleaks
- [x] 시작 훅 검사 이식 · gon-nexus startup_hooks.py

## S1 기록 계층 (`docs/design.md` §13)

- [x] RFC 6962 Merkle 루트 계산과 공인 벡터 시험 · transparency-dev/merkle, hypothesis
- [x] 데이터 형식 규격 1차 (`docs/format.md`)
- [x] genesis·추가 전용 로그·내용 분리 저장 · sqlite3
- [x] 전체·증분 재생 검증과 verify CLI · typer
- [x] 변조 시나리오 시험 + 변이 시험
- [x] 여러 프로세스 동시 쓰기 시험 (V3)
- [x] 재생 비용 측정 (`docs/measurements/s1-record-layer.md`)
- [x] genesis 키 선택화(4판), 복구 키 출력 제거

## S2 MCP 핵심 (`docs/design.md` §11)

- [x] 첫 실행 자동 init과 serve 명령 · mcp
- [x] remember·search·forget 도구, 텍스트 결과·출처 꼬리표·외부 내용 무작위 구획
- [x] 한국어 어휘 검색 1단계 (2-gram·형태소 비교, `docs/measurements/s2-mcp-core.md`) · kiwipiepy
- [x] 로컬 모델(Ollama) MCP 하네스로 교차 기억 시험 (`scripts/local_agent_eval.py`) · ollama, mcp
- [x] S2 안정화: 동시성·체크포인트·ToolAnnotations·BM25F·as_of·MCP 프롬프트·프로파일·쓰기 상한·세탁 추적
- [x] 로컬 하네스 반복 실행(성공률·동적 갱신·세탁)과 서버 안내문·프로파일 개선 비교
- [x] 외부 평가셋 내려받기 스크립트와 캐시 (`eval/datasets.toml`, `scripts/fetch_eval_datasets.py`)
- [x] macOS 커밋 내구성 fullfsync 측정 (V10)

## S3~S6 관리·연결·수집

- [x] S3 관리 화면 1차: localhost + MCP Apps(`ui://`) 공용 UI(검색·보기·편집·휴지통·이력·되돌리기·AI가 아는 나) · starlette, uvicorn, mcp
- [x] S3a Markdown 거울 폴더 (`docs/design.md` §7.4)
- [x] S4 setup 마법사·doctor·클라이언트 자동 연결 (V4, V14)
- [x] S5 문서 수집 1차: 끌어다 놓기·add·ingest(MCP Tasks)·Contextual Chunking·스캔 PDF 감지(docling), md/txt/pdf/docx/웹 (V11) · markitdown, pypdf, trafilatura, docling
- [x] S5b 대본·AI 대화 내보내기 수집 및 로컬 ASR 어댑터 (.txt·.srt·.vtt·ChatGPT/Claude JSON·동의 안내·원본 미보관 기본)
- [ ] S5b 선택 음성 인식 한국어 CER 실측 (FLEURS·MagicHub 내려받기 사용자 확인 후, D12) · whisper.cpp, silero-vad, sherpa-onnx
- [x] S6 감시 폴더·재수집·SQLite 리스 백그라운드 담당·jobs 큐·VACUUM INTO 자동 백업 · watchfiles

## S7 이후

- [x] S7 의미 검색: 모델·결합 방식·리랭커 측정, 선택 설치, 화면·CLI 켜기/끄기, 백그라운드 색인 (`docs/measurements/s7-semantic-search.md`) · KURE-v2, onnxruntime, tokenizers
- [x] 공개 가상 인물 표본으로 한국어 기억 평가셋 생성·검수, 단어·의미 검색 재비교 (`eval/persona_eval.toml`) · Nemotron-Personas-Korea, Ollama
- [x] S7b 핵심 모음: 핵심 저장·주제별 보기·공간을 넘는 검색·합치기·새로 시작하기 (`docs/design.md` §7.5)
- [x] S8 정리 제안 사람 처리: 비슷하거나 어긋나는 짝·기간 지남·완전 중복 자동 정리 (`docs/measurements/s8-tidy.md`)
- [x] 문서 나누기 규칙 측정·교체: 구조 경계 600자, 코드·표 보존, 규칙 변경 시 자동 재색인 (`docs/measurements/s9-storage-and-judging.md`)
- [x] 저장 방식 측정: 찾기용 낱말, 긴 대화를 사실 단위 기억으로 나누기 (`docs/measurements/s9-storage-and-judging.md` §5~§7)
- [x] 기억에 찾기용 낱말(`search_words`) 저장·검색 (`docs/design.md` §9)
- [x] 대화에서 로컬 AI로 사실 후보를 뽑고 정리함에서 골라 저장 (`docs/design.md` §8.5) · Ollama
- [x] 검색 결과에 사실과 원문 조각을 반씩 주는 방식 측정, 이득 없어 채택 안 함 (`docs/measurements/s9-storage-and-judging.md` §8)
- [x] 관리 화면 새 디자인(왼쪽 메뉴·밝게/어둡게·좁은 화면)과 한국어·영어 언어 설정 (`docs/design.md` §12.1)
- [ ] S9 정리 AI 처리자(로컬·연결된 AI)·미분류 주제 제안·유휴 시간(Sleep-Time) 정리 배치·자동 적용·일괄 되돌리기 (V12)
- [ ] S10 공간 공개 범위, 기존 기억 가져오기
- [ ] S11 진짜 삭제·내보내기
- [ ] S12 보호 모드 (선택, `docs/protection-mode.md`) · cryptography, webauthn
- [x] 릴리스 준비 1: README 영어·한국어, 호환표, 설치 스크립트, 자동 시험·배포 설정, 연결 경로 오류 수정 (`docs/measurements/release-install.md`) · uv
- [x] 첫 자동 시험 실패 수정: 설치 Python 3.14 고정·지원 상한, Windows 시험 (`docs/measurements/release-install.md` §4)
- [x] 다른 프로그램용 검색 함수 `TextIndex`: 넣기·찾기·지우기 (`docs/design.md` §9.1)
- [x] 관리 화면 포트가 겹치면 빈 포트로 열기 (`docs/design.md` §12.1)
- [x] Windows에서 "뜻으로 찾기" 끄기·포트 겹침 수정, 취약점 자동 검사와 패키지 갱신 (`docs/measurements/release-install.md` §6) · uv audit
- [x] GitHub에서 macOS·Linux·Windows 자동 시험 통과 확인 후 README의 지원 범위 갱신
- [ ] PyPI 계정·pending publisher 등록(사용자), 형식 판 1 고정, 설치 스크립트 기본값을 PyPI로 변경 후 첫 릴리스 (D4)
- [x] MCPB 묶음 만들기와 풀어서 실행 확인 (`docs/measurements/release-install.md` §7) · mcpb 형식 0.4, uv
- [x] 로컬 모델 5종으로 저장→찾기→답하기 전체 과정 재측정 (`docs/measurements/s2-mcp-core.md` §7) · ollama
- [x] 검색 결과가 없을 때와 AI가 없는 공간 이름을 쓸 때의 처리 개선, 로컬 모델 5종으로 재측정 (`docs/measurements/s2-mcp-core.md` §8) · ollama
- [x] 기억이 많을 때 단어 검색이 관계없는 기억만 내놓는 문제 줄이기 (`docs/measurements/s2-mcp-core.md` §9) · ollama
- [ ] AI가 검색하지 않고 답하는 문제 줄이기: 안내문·도구 설명 비교 (`docs/measurements/s2-mcp-core.md` §9) · ollama
- [x] Antigravity 자동 연결 추가와 Gemini CLI 오탐지 수정 (`docs/measurements/release-install.md` §2)
- [ ] Claude Code·Antigravity VS Code 확장 대화창에서 저장·찾기 확인 (`docs/measurements/release-install.md` §2)
- [ ] MCPB 묶음을 Claude Desktop에서 실제 설치 확인 (V5)
- [ ] Codex 자동 연결 추가 (`~/.codex/config.toml`)
- [ ] S13 다른 컴퓨터에서 접속: HTTP + 비밀 키, 릴리스와 S10·S11 다음 (V2, `docs/design.md` §16) · mcp

## 사용자 확인

- [x] 회사 겸업·직무발명 규정 확인 (`docs/decisions.md` D5, 사용자 판단으로 종료)
- [x] 결정 D10, D11 답변
- [x] 결정 D4 첫 릴리스 범위 답변 (`docs/decisions.md`)
- [x] 결정 D12 음성 수집 첫 릴리스 포함 여부 (`docs/decisions.md`)
- [x] 결정 D13 S3 localhost+MCP Apps 공용 설계 및 D14 S7 한국어 검색 후보군 포함 답변 (`docs/decisions.md`)
- [ ] 결정 D6 평가셋 공개, D15 리랭커 선택 기능 답변 (`docs/decisions.md`)
