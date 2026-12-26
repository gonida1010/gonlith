# Gonlith 결정 기록

> 설계 정본: [`docs/design.md`](design.md) · 근거: [`docs/research.md`](research.md)
> **사용자 결정 대기(D)** 항목은 답을 받기 전까지 그 항목이 막는 단계를 시작하지 않는다. 답을 받으면 "확정"으로 옮기고 날짜와 근거를 적는다. **V** 항목은 시제품·문서로 확인할 가정이다.
> 보호 모드(선택 기능) 관련 보류 결정·가정·재검토 기록은 [`docs/protection-mode.md`](protection-mode.md) 부록에 있다.

## 사용자 결정 대기

| # | 질문 | 추천 | 막는 단계 |
| :--- | :--- | :--- | :--- |
| D6 | 직접 만든 한국어 기억 평가셋 3종(`eval/memory_*_v1.json`)을 Hugging Face에 공개할지 | 첫 릴리스 때 함께 공개. 합성 데이터라 개인정보·회사 자료 없음 | 없음 |
| D15 | 리랭커(KURE-Reranker-nano, 약 150 MB)를 "더 정확하게 찾기" 선택 기능으로 넣을지 | 첫 릴리스 뒤로 미룸. 정확도는 오르지만 문단 20개에 약 0.7초가 더 걸림 (`docs/measurements/s7-semantic-search.md` §6) | 없음 |

## 확인할 가정

| # | 가정 | 확인 방법 | 단계 |
| :--- | :--- | :--- | :--- |
| V2 | 공식 `mcp` SDK 2.x의 Streamable HTTP에서 클라이언트 접속 토큰으로 세션을 구분할 수 있음 | SDK 코드·시험 | S2 |
| V3 | ~~여러 프로세스 동시 쓰기에서 유실·순서 문제 없음~~ **확인 (2026-11-20, 16프로세스 유실 0)** | `docs/measurements/s1-record-layer.md` §4 | S1 |
| V4 | ~~클라이언트별 MCP 설정 파일 위치·형식, 구조화 출력·리소스·instructions 지원~~ **확인 (2026-12-04, 6개 클라이언트 공식 경로·형식 `src/gonlith/clients.toml`·`docs/research.md` §12 반영)** | `docs/research.md` §12, `src/gonlith/clients.toml` | S2·S4 |
| V5 | Claude Desktop 확장 묶음(MCPB) 형식이 현재 유지됨. **1차 확인 (2026-12-25): 저장소 활동 중, uv로 설치하는 방식은 manifest 0.4에서 실험 기능.** **2차 확인 (2026-12-26): 묶음을 만들어 공식 0.4 형식 검사와 압축을 푼 뒤 실행까지 통과 (`docs/measurements/release-install.md` §7).** Claude Desktop에서 실제 설치 확인 남음 | 공식 저장소 `modelcontextprotocol/mcpb` | 릴리스 체크리스트 |
| V7 | MCP 요청 단계 URL 모드(elicitation)로 관리 화면 열기를 제안할 수 있는 클라이언트 | 규격 + 클라이언트 문서 | S3 |
| V10 | ~~macOS 커밋 내구성 비용~~ **확인 (2026-11-21): 켜면 p50 3.9 ms → 기본 켬** | `docs/measurements/s2-mcp-core.md` §2 | S2 |
| V11 | `pypdf`·`markitdown`의 한국어 PDF 추출 품질 (띄어쓰기·순서) | 공개 한국어 PDF 묶음으로 측정 | S5 |
| V12 | 로컬 모델(Ollama, OpenAI 호환)이 정리 판단을 정해진 형식으로 안정적으로 돌려주는지 | 확인: 5개 모델 1,680번 중 형식 오류 0 (`docs/measurements/s9-storage-and-judging.md` §4) | S9 |
| V13 | MCP 프롬프트가 클라이언트에서 슬래시 명령으로 보이는지 | 클라이언트별 시험 | S2 |
| V14 | ~~주요 클라이언트의 `ToolAnnotations`·MCP Apps(`ui://`)·MCP Tasks 실제 지원 범위~~ **1차 확인 (2026-12-04): MCP Apps는 GUI 호스트(Claude Desktop·VS Code·Cursor) 지원, CLI 호스트(Claude Code·Gemini CLI)는 텍스트 폴백 (`docs/research.md` §12); Tasks는 S5에서 확인** | `docs/research.md` §12 | S2~S5 |

## 확정

| 날짜 | 결정 | 근거 |
| :--- | :--- | :--- |
| 2026-11-20 | 이름 Gonlith, Apache-2.0, basic-memory(AGPL) 코드 미사용 | 사용자 결정 |
| 2026-11-20 | MCP 서버는 공식 `mcp` SDK 2.x (`fastmcp` 미사용) | `docs/design.md` §15 |
| 2026-11-20 | Merkle은 RFC 6962, 체크포인트는 C2SP tlog-checkpoint 형식 | `docs/research.md` §3, §6 |
| 2026-11-20 | Merkle은 직접 구현 (pymerkle 7.0.0은 GPLv3+라 Apache-2.0 패키지 의존성 불가). 공인 벡터는 transparency-dev/merkle(Apache-2.0)에서 | `docs/research.md` §6 |
| 2026-11-20 | 로그는 절대 이전하지 않음. 형식 판은 항목 타입 문자열로 | `docs/format.md` §1, §2.1 |
| 2026-11-20 | 포함·일관성 증명은 필요해질 때(내보내기·보호 모드)로 미룸. 로컬 검증은 전체 재생 | `docs/design.md` §13.1 |
| 2026-11-20 | 프로젝트 구분에 MCP Roots를 쓰지 않음 | 2026-07-28 규격에서 폐지 예정 (`docs/research.md` §2.4) |
| 2026-11-20 | `keyring` 미사용 | 2026 릴리스 없음, 같은 사용자 프로세스가 읽음 |
| 2026-11-20 | 개발 Python 3.14 고정(`.python-version`), 지원 하한 3.11 | typer·platformdirs 하한, 로컬 3.14.4 |
| 2026-11-20 | 시작 훅 검사는 프로젝트 내부 경로만 담은 `.pth`를 허용하고 그 밖은 해시 허용 목록 대조 | 편집 설치 `.pth`의 절대 경로가 기기마다 달라 해시 고정 불가 (`docs/research.md` §6) |
| 2026-11-21 | **D1** 방향: 중심은 "편한 범용 기억·지식 저장소 + 개인 기억 + 쉬운 관리". 보안은 선택형 보호 모드. 수집은 기억 + 노트·문서 + 파일·웹·폴더. 정리는 사람·로컬 AI·연결된 AI를 설정으로 선택 | 사용자 결정 |
| 2026-11-21 | **D3** 폐기(승인 개념이 기본 흐름에서 빠짐). 새 기본: 모든 활성 항목을 출처 꼬리표와 함께 반환, 외부 내용은 무작위 구획으로 감쌈 | `docs/design.md` §9, §14.2 |
| 2026-11-21 | **D4** 첫 릴리스 범위: S0~S6 + S3a + S8. AI 자동 정리(S9)는 다음 릴리스. 릴리스 때 데이터 형식 판 1 고정 | 사용자 결정, `docs/design.md` §16 |
| 2026-11-21 | **D5** 종료: 개인 계정·시간·장비, 회사 프로젝트·데이터 미사용이므로 문제없음. 참고: 발명진흥법 제2조(직무발명 정의), 제10조 제3항(직무발명 외 발명의 사전 승계 무효). 회사 자료 미사용 원칙은 유지 | 사용자 판단 |
| 2026-11-21 | **D10** 정리 기본값: 완전 중복은 자동 합치기(되돌리기 가능), 나머지는 사람 확인. AI 처리자는 사용자가 고를 때 켜짐 | 사용자 결정, `docs/design.md` §10.2 |
| 2026-11-21 | **D11** Markdown 거울: 저장소(SQLite)가 정본, Markdown 거울 폴더 자동 생성(단방향). 검색 색인(청킹·임베딩)과 별개 | 사용자 결정, `docs/design.md` §7.4 |
| 2026-11-21 | genesis에 키 없음, 첫 실행 자동 init, 복구 키 출력 없음 | `docs/design.md` §13.3 |
| 2026-11-21 | AI의 `forget`은 휴지통으로만, 완전 삭제는 사람만 | `docs/design.md` §7.3 |
| 2026-11-21 | 업로드 파일은 데이터 폴더에 복사(내용 해시 이름), 감시 폴더는 경로·해시만 기록 | `docs/design.md` §8.2 |
| 2026-11-21 | 웹 수집은 http·https만, 사설·루프백·링크 로컬 주소 기본 차단 | `docs/design.md` §8.3 |
| 2026-11-21 | AGPL·GPL 수집 라이브러리(pymupdf, html2text) 미사용, `httpx`는 간접 의존성만 허용 | `docs/research.md` §8 |
| 2026-11-21 | MCP Sampling 미사용, 연결된 AI 정리는 `organize` 도구 방식 | 2026-07-28 규격 폐지 예정 (`docs/research.md` §2.4) |
| 2026-11-21 | 기본 토크나이저는 한글 2-gram + 영숫자 단어, kiwi는 선택 설치(`gonlith[korean]`) | `docs/measurements/s2-mcp-core.md` §1 |
| 2026-11-21 | `kiwipiepy-model` 0.24.0만 sdist 빌드 허용(데이터 전용 패키지, 빌드 스크립트 `setup()` 한 줄 확인), 빌드 도구 setuptools 84.2.1 고정 | `pyproject.toml` `[tool.uv]` |
| 2026-11-21 | SQLite `fullfsync` 기본 켬 | `docs/measurements/s2-mcp-core.md` §2 |
| 2026-11-21 | 검색 결과 상한은 개수가 아니라 출력 글자 수 예산(5만 자) | Claude Code MCP 출력 제한 문서 |
| 2026-11-21 | MCP 처리 함수는 비동기(SQLite 연결 스레드 고정) | `docs/design.md` §11.1 |
| 2026-11-21 | 반복 시험·평가는 로컬 Ollama 모델로, 유료 클라이언트는 호환 확인 때 한 번만 | 사용자 결정 |
| 2026-11-21 | 음성은 파일 가져오기(녹음·대본)로 받는다. 실시간 음성 연결은 만들지 않는다(MCP 도구 입력에 음성 형식 없음) | `docs/research.md` §10 |
| 2026-11-21 | 외부 평가셋은 평가에만 쓰고 저장소에 넣지 않는다. 목록은 `eval/datasets.toml` | `docs/research.md` §9 |
| 2026-11-21 | **D12** 음성 수집 첫 릴리스: 대본·대화 내보내기 가져오기(.txt·.srt·.vtt·AI 대화 내보내기)는 포함. 녹음 파일 음성 인식은 선택 설치(`gonlith[voice]`)로 포함하되 한국어 CER 측정(FLEURS·MagicHub)을 통과할 때만 | 사용자 결정, `docs/design.md` §8.5, §16 |
| 2026-11-21 | `remember`의 `category`·`source`는 설정 목록 기반 enum으로 도구 스키마에 노출 (로컬 모델 도구 오류 5→0) | `docs/measurements/s2-mcp-core.md` §4 |
| 2026-12-03 | **D13** S3 관리 화면: 빌드 없는 정적 HTML·JS를 공용 자산으로 설계해 localhost 웹 화면과 MCP Apps(`io.modelcontextprotocol/ui`, `ui://`)를 동시 제공. 미지원 클라이언트는 텍스트 + localhost 자동 폴백 | 사용자 결정, `docs/design.md` §12.1, `docs/research.md` §11.1 |
| 2026-12-03 | **D14** S7 한국어 검색 후보군: `fastembed`·`model2vec`·`sqlite-vec`에 더해 `KURE-v2`·`KURE-v3`·`KURE-Reranker`·`Qwen3-Embedding/Reranker-0.6B`·`zvec`을 측정 후보에 포함 (S7 착수 시 Python 3.14 호환 확인 후 실측) | 사용자 결정, `docs/design.md` §9, `docs/research.md` §11.3 |
| 2026-12-23 | 감시·백업은 MCP 서버와 관리 화면이 켜질 때 자동 실행(`watch.background`), 백업은 24시간마다. 감시기는 자기가 수집했고 다른 감시 파일이 쓰지 않는 문서만 휴지통으로 보냄 | `docs/design.md` §6, §8.4, `docs/measurements/s6-watch-backup.md` §6 |
| 2026-12-23 | 의미 검색은 KURE-v2 int8 하나, 기본 꺼짐. 켜면 단어 검색과 섞지 않고 의미 순위만 쓴다. 공식 파일을 받아 로컬에서 변환하므로 별도 모델 호스팅 없음 | `docs/design.md` §9, `docs/measurements/s7-semantic-search.md` |
| 2026-12-23 | "핵심 모음"(S7b)을 설계에 넣고 정리 제안(S8)보다 먼저 한다. 연구 전용이 아니라 일반인·개발자 모두 쓰는 범용 기능이어야 하고, 특정 AI 모델에 묶이지 않는다 | 사용자 결정, `docs/design.md` §7.5, §16 |
| 2026-12-23 | 정리함(S8)은 비슷한 짝과 어긋나는 짝을 구분하지 않고 함께 보여 주며 사람이 고른다. 짝 찾기는 의미 검색이 켜져 있을 때만 하고, 서로 가장 비슷한 짝만 보여 준다. 미분류 제안과 "모두 추천대로"는 S9로 옮긴다 | `docs/design.md` §10.1, `docs/measurements/s8-tidy.md` |
| 2026-12-23 | 문서 조각은 구조 경계 기준 최대 600자, 겹침 없음. 조각 식별은 내용 해시 유지. 로컬 모델은 한 번에 하나씩만 올리고 다른 프로젝트의 프로세스는 건드리지 않는다 | 측정·사용자 지시, `docs/design.md` §8.2, `docs/measurements/s9-storage-and-judging.md` |
| 2026-12-26 | 다른 프로그램용 검색 함수 `TextIndex`(넣기·찾기·지우기)를 첫 릴리스에 넣는다. 별도 파일에 저장하고 이력은 남기지 않는다. 원격 접속(S13)은 릴리스 뒤, 공개 범위(S10)와 진짜 삭제(S11) 다음에 한다 | 사용자 지시, `docs/design.md` §9.1, §16 |
| 2026-12-26 | 지원 Python은 3.11.5~3.14, 설치 스크립트는 3.14 고정. `onnxruntime`이 3.15를 지원하면 다시 본다. 3.11.4 이하는 취약한 `soupsieve`만 설치되어 뺐다 | `docs/measurements/release-install.md` §4, §6 |
| 2026-12-26 | 의존성 취약점은 GitHub에서 푸시할 때와 매주 `uv audit`로 검사한다. 별도 도구는 넣지 않는다 | 사용자 결정, `docs/design.md` §16 |
