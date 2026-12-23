# S6 측정 기록 — 감시 폴더·SQLite 리스·영속 작업 큐·자동 백업

- 측정일: 2026-12-05
- 환경: macOS 26.6.2 (Apple M5 Max, 48 GB), Python 3.14.4, SQLite 3.53.0, `watchfiles==1.3.0`
- 대상 설계: `docs/design.md` §6, §8.4, §12.1, §16 / `docs/format.md` §6 / `docs/configuration.md` (`[watch]`, `storage.backups_dir`, `storage.backup_keep_count`)

## 1. 구현 전 체크포인트 요약 (2026-12 확인)

- **후보 오픈소스:** `watchfiles` 1.3.0 (Rust `notify` 코어, 2026-11 PyPI 릴리스·cp314 휠 제공, MIT) vs `watchdog` (순수 Python 이벤트 어댑터·디바운스 별도 구현 필요).
- **채택 및 맞춤화:** `watchfiles`를 지연 임포트(`WatchManager.watch_live` 호출 시점)로 채택하여 MCP stdio 콜드 기동 오버헤드를 0으로 유지하고, 상위 계층에 ① `is_inside_mirror()` 거울 폴더 순환 감시 차단, ② `copy_blob=False` 원본 중복 복사 방지, ③ SQLite `BEGIN IMMEDIATE` 만료형 리스(`worker_lease`)·영속 작업 큐(`jobs`)·만료 인계 시 미완료 `running` 작업 자동 재큐잉, ④ `VACUUM INTO` + `replay()` 무결성 검증·로테이션 백업을 결합했다.

## 2. 감시 폴더 추가·수정·삭제 반영 정확도 및 지연

테스트 구성: 임시 볼트 폴더 20개 Markdown 파일 초기 동기화 → 10개 수정·5개 삭제·5개 유지 증분 동기화 → 실시간 `watchfiles` 스레드(`debounce_ms=100` 측정 설정) 5회 신규 작성 반영 지연 측정.

| 측정 항목 | 결과 | 비고 |
| :--- | :---: | :--- |
| 초기 동기화 20개 파일 (`added=20`) | **324.68 ms** | 원본 사본(`blobs/`) 생성 **0개** (`copy_blob=False`) |
| 증분 동기화 (수정 10 · 삭제 5 · 유지 5) | **360.88 ms** | `updated=10`, `deleted=5`, `unchanged=5` 정확 분류 |
| 수정 문서 최신 토큰 검색 적중 | **10 / 10 (100%)** | 이전 버전 자동 `archive` 후 재수집 |
| 삭제·구버전 토큰 검색 누출 | **0 / 15 (0%)** | `chunk_fts` 제거 확인 |
| 미변경 문서 검색 유지 | **5 / 5 (100%)** | SHA-256 일치 시 재수집 생략 |
| 거울 폴더(`mirror/`) 감시 등록 차단 | **차단 (100%)** | `WatchError` 발생, 순환 감시 방지 |
| 실시간 `watchfiles` 감지 성공률 (`debounce=100 ms`) | **5 / 5 (100%)** | 별도 스레드 `MemoryService` 연결로 교차 반영 |
| 실시간 `watchfiles` 반영 지연 (작성→검색 가능) | **p50 131.9 ms / max 149.1 ms** | 디바운스 100 ms 제외 실처리 약 31.9 ms |

## 3. SQLite 만료형 리스(`worker_lease`) 인계 및 `jobs` 큐 복구

| 측정 항목 | 결과 | 비고 |
| :--- | :---: | :--- |
| 유효 리스 중 제2 프로세스/소유자 획득 차단 | **10 / 10 (100%)** | `BEGIN IMMEDIATE` 단일 트랜잭션 상호 배제 |
| TTL 만료 후 인계(`taken_over=True`) | **10 / 10 (100%)** | `expires_at <= now` 조건 원자 교체 |
| 비정상 종료 가정 `running` 작업 재큐잉·재시도 | **10 / 10 (100%)** | `attempts` 1→2 증가 후 정상 완료 |

## 4. `VACUUM INTO` 온라인 스냅샷 백업 및 무결성 검증

| 측정 항목 | 결과 | 비고 |
| :--- | :---: | :--- |
| 10회 연속 백업 생성 + `replay()` Merkle 검증 통과 | **10 / 10 (100%)** | 검증 실패 시 임시 파일 자동 삭제 |
| 백업 생성+검증 지연 (`VACUUM INTO` + `replay`) | **p50 13.66 ms / p95 14.47 ms** | 운영 중 DB 잠금 없이 일관 스냅샷 |
| 보관 로테이션 (`storage.backup_keep_count=5`) | **5 / 5 유지** | 오래된 백업 5개 자동 정리 |

## 5. 회귀·공급망·콜드 기동 검증

| 검증 항목 | 결과 |
| :--- | :--- |
| 전체 회귀 테스트 (`pytest -q`) | **138 / 138 통과** (14.63 s, `tests/test_watch.py` 4건 포함) |
| 시작 훅 공급망 검사 (`scripts/check_startup_hooks.py`) | **통과** (exit 0) |
| 콜드 MCP stdio 기동+프로브 (`probe_stdio_server`, 5회) | **p50 322.6 ms / max 339.3 ms** (S5 314.8 ms 대비 지연 임포트 오버헤드 없음) |
| 코드 규칙 감사 (1행 외 주석 수) | **0줄** (`src/`, `tests/` 전체) |
