# Gonlith 데이터 형식 규격

> 설계 정본: [`docs/design.md`](design.md) §6·§7. 이 문서는 다른 구현이 Gonlith 로그를 바이트 단위로 같게 읽고 검증할 수 있게 하는 규격이다.
> **상태:** 4차 (S5 범위). `genesis`·`memory`·`archive`·`revise`·`restore`·`document` 항목, 엄격 판독, 체크포인트를 정의한다. `note`·`delete`·합치기 항목은 각 단계에서 추가한다. **공개 전까지 형식 판 1은 확정되지 않으며, 그 전에 만든 로그는 버린다** (`docs/design.md` §13.3, §16).
> 규범 용어 MUST/SHOULD는 RFC 2119·8174 뜻으로 쓴다.

## 1. 로그

* 로그는 항목의 순서열이다. 각 항목은 0부터 연속하는 **위치**를 가진다. 기억 `id`는 그 항목의 위치다.
* 위치 0은 `genesis` 항목이어야 하고(MUST), 그 밖의 위치에 `genesis`가 있으면 안 된다(MUST NOT).
* 항목 바이트는 한 번 쓰면 바뀌지 않는다. 형식이 바뀌어도 기존 항목을 다시 쓰지 않는다.

## 2. 항목 바이트

### 2.1 봉투

항목 바이트 = DSSE PAE ([DSSE 규격](https://github.com/secure-systems-lab/dsse/blob/master/protocol.md)):

```
"DSSEv1" SP LEN(type) SP type SP LEN(body) SP body
```

* `SP`는 `0x20`이다.
* `LEN`은 바이트 길이를 앞자리 0 없는 ASCII 10진수로 쓴 값이다.
* `type`은 형식 판을 담는다. 판 1: `application/vnd.gonlith.entry.v1+json`
* 저장소는 이 바이트 전체를 그대로 보관한다.
* 검증기는 봉투를 분해한 뒤 `type`이 아는 판인지 확인한다. 모르는 판이면 거부한다.

### 2.2 Merkle 잎

* 잎 해시 = `SHA-256(0x00 ‖ 항목 바이트)`
* 트리 루트는 RFC 6962 §2.1의 MTH 정의를 따른다. 빈 트리의 루트는 `SHA-256("")`이다.

### 2.3 본문 정규 인코딩

본문은 UTF-8로 인코딩한 JSON 객체 하나다. 같은 뜻에 바이트 표현이 하나만 있도록 아래 정규 인코딩을 MUST로 지킨다.

| 요소 | 규칙 |
| :--- | :--- |
| 공백 | 토큰 사이 공백 없음. 구분자는 `,`와 `:` |
| 객체 키 | 유니코드 코드 포인트 오름차순. 중복 키 금지 |
| 문자열 | `"`와 `\`, U+0000–U+001F만 이스케이프한다. `\b` `\f` `\n` `\r` `\t`는 짧은 형식, 나머지 제어 문자는 `\u00xx`(소문자 16진수). 그 밖의 문자(비ASCII 포함)는 UTF-8 그대로. 짝 없는 대리 코드 포인트 금지 |
| 숫자 | 정수만. 부호는 음수일 때 `-`만, 앞자리 0 없음. 실수·지수·`NaN`·`Infinity` 금지 |
| 리터럴 | `true`, `false`, `null` |

**엄격 판독:** 검증기는 아래 순서로 본문을 읽는다.
1. UTF-8로 디코딩한다.
2. JSON으로 파싱한다. 중복 키, 실수, `NaN`·`Infinity`가 나오면 거부한다.
3. 위 규칙으로 다시 인코딩해 원래 본문 바이트와 같은지 비교한다. 다르면 거부한다.
4. §3의 종류별 필드 집합과 정확히 일치하는지 확인한다. 빠진 필드나 모르는 필드가 있으면 거부한다.

### 2.4 공통 값 형식

| 이름 | 형식 |
| :--- | :--- |
| 시각 (`timestamp`) | RFC 3339 UTC, 소수점 아래 6자리 고정, `Z` 접미: `YYYY-MM-DDTHH:MM:SS.ffffffZ` |
| 날짜 또는 시각 (`instant`) | `YYYY-MM-DD` 또는 `timestamp` |
| 해시 (`hex32`) | SHA-256 결과 32바이트의 소문자 16진수 64자 |
| 바이트 (`b64`) | RFC 4648 §4 표준 base64, `=` 채움, RFC 4648 §3.5 정규형만 |

## 3. 항목 종류

모든 본문에는 `kind` 필드가 있다. 아래 표에 없는 `kind`는 거부한다.

### 3.1 `genesis`

| 필드 | 형식 | 뜻 |
| :--- | :--- | :--- |
| `kind` | `"genesis"` | |
| `origin` | 문자열 | 로그 원점 이름: `gonlith.invalid/` + 무작위 16바이트의 소문자 16진수 32자. `.invalid`는 RFC 2606 예약 최상위 도메인이라 실제 도메인과 겹치지 않는다 |
| `created_at` | `timestamp` | 참고값 |

* 기본 모드의 genesis에는 키가 없다 (`docs/design.md` §13.3). 보호 모드의 키는 그 단계에서 별도 항목 종류로 정의한다 (`docs/protection-mode.md`).
* 첫 실행 때 서버가 자동으로 genesis를 만든다.

### 3.2 `memory`

| 필드 | 형식 | 뜻 |
| :--- | :--- | :--- |
| `kind` | `"memory"` | |
| `space` | 비어 있지 않은 문자열 | 기억 공간 (접근 제어 아님) |
| `category` | 비어 있지 않은 문자열 | 기억 분류. 허용 값은 설정 파일이 정하고, 검증기는 형식만 확인 |
| `content_hash` | `hex32` | `SHA-256(salt ‖ 내용 UTF-8 바이트)` (§4) |
| `valid_from` | `instant` 또는 `null` | 주장값 |
| `valid_to` | `instant` 또는 `null` | 주장값. 둘 다 있으면 같은 형식(`YYYY-MM-DD`끼리 또는 `timestamp`끼리)이어야 하고 `valid_from` < `valid_to` |
| `recorded_at` | `timestamp` | 참고값. 순서의 정본은 위치 |
| `writer` | `"agent"` 또는 `"human"` | 쓴 쪽이 밝힌 값 |
| `client` | 문자열 또는 `null` | 클라이언트가 밝힌 이름. 검증되지 않음 |
| `session` | 비어 있지 않은 문자열 | 서버가 발급한 세션 식별자 |
| `source` | `"conversation"`·`"tool_output"`·`"web"`·`"file"`·`"user_typed"`·`"unknown"` 중 하나 | 쓰는 쪽이 밝힌 값 |
| `derived_from` | 정수 배열 | 이 항목보다 앞선 `memory` 또는 `document` 위치들. 오름차순, 중복 없음 |
| `tags` | 문자열 배열 | 비어 있지 않은 문자열, 정렬·중복 없음 |
| `search_words` (선택) | 문자열 배열 | 나중에 찾을 때 쓸 말 (`docs/design.md` §9). 화면에는 보이지 않음. 없으면 필드를 쓰지 않음. 있으면 하나 이상, 비어 있지 않은 문자열, 정렬·중복 없음 |

* `origin`은 저장하지 않는다. 재생할 때 `source`에서 계산한다: `tool_output`·`web`·`file`이면 `external`, 그 밖은 `own` (`docs/design.md` §14.2).

### 3.3 `archive` (휴지통)

| 필드 | 형식 | 뜻 |
| :--- | :--- | :--- |
| `kind` | `"archive"` | |
| `target` | 정수 | 휴지통으로 보낼 `memory` 위치. 이 항목보다 앞이어야 함 |
| `recorded_at` | `timestamp` | 참고값 |
| `writer` | `"agent"` 또는 `"human"` | |
| `client` | 문자열 또는 `null` | 클라이언트가 밝힌 이름 |
| `session` | 비어 있지 않은 문자열 | |
| `reason` | 문자열 또는 `null` | |

* 재생할 때 `target`이 활성 상태의 `memory`가 아니면 구조 오류다. 예: 이미 휴지통에 있는 기억을 또 보내는 경우.

### 3.4 `revise` (편집·고정·버전 되돌리기)

| 필드 | 형식 | 뜻 |
| :--- | :--- | :--- |
| `kind` | `"revise"` | |
| `target` | 정수 | 수정할 `memory` 위치. 이 항목보다 앞이어야 함 |
| `space` | 비어 있지 않은 문자열 | 수정 후 공간 |
| `category` | 비어 있지 않은 문자열 | 수정 후 분류 |
| `content_hash` | `hex32` | `SHA-256(salt ‖ 수정 후 내용 UTF-8 바이트)`. 내용·솔트는 `contents` 표의 **이 `revise` 항목 위치**에 저장 |
| `valid_from` | `instant` 또는 `null` | 수정 후 유효 시작 |
| `valid_to` | `instant` 또는 `null` | 수정 후 유효 끝 (`memory`와 동일한 비교 규칙) |
| `tags` | 문자열 배열 | 비어 있지 않은 문자열, 정렬·중복 없음 |
| `search_words` (선택) | 문자열 배열 | 나중에 찾을 때 쓸 말 (`docs/design.md` §9). 내용이 바뀌고 새로 주지 않으면 비움. 없으면 필드를 쓰지 않음. 있으면 하나 이상, 비어 있지 않은 문자열, 정렬·중복 없음 |
| `pinned` | 불리언 | 중요 표시 여부 (`memory` 생성 시 기본값 `false`) |
| `recorded_at` | `timestamp` | 참고값 |
| `writer` | `"agent"` 또는 `"human"` | |
| `client` | 문자열 또는 `null` | 클라이언트가 밝힌 이름 |
| `session` | 비어 있지 않은 문자열 | |
| `reason` | 문자열 또는 `null` | 예: `"edit"`, `"pin"`, `"undo:#5"` |

* 재생할 때 `target`이 활성 상태의 `memory`가 아니면 구조 오류다.
* 이전 버전의 내용과 속성은 버리지 않고 이력에 남는다. 되돌리기도 이전 버전 값으로 새 `revise` 항목을 추가하는 방식으로 기록한다.

### 3.5 `restore` (휴지통 복구)

| 필드 | 형식 | 뜻 |
| :--- | :--- | :--- |
| `kind` | `"restore"` | |
| `target` | 정수 | 복구할 `memory` 위치. 이 항목보다 앞이어야 함 |
| `recorded_at` | `timestamp` | 참고값 |
| `writer` | `"agent"` 또는 `"human"` | |
| `client` | 문자열 또는 `null` | 클라이언트가 밝힌 이름 |
| `session` | 비어 있지 않은 문자열 | |
| `reason` | 문자열 또는 `null` | |

* 재생할 때 `target`이 휴지통(`archived`) 상태의 `memory` 또는 `document`가 아니면 구조 오류다.

### 3.6 `document` (수집 문서)

| 필드 | 형식 | 뜻 |
| :--- | :--- | :--- |
| `kind` | `"document"` | |
| `space` | 비어 있지 않은 문자열 | 저장 공간 |
| `title` | 비어 있지 않은 문자열 | 문서 제목 |
| `source_kind` | `"file"`·`"url"`·`"upload"` 중 하나 | 수집 경로 구분 |
| `source_uri` | 비어 있지 않은 문자열 | 원본 파일 경로·URL·업로드 파일명 |
| `media_type` | 비어 있지 않은 문자열 | MIME 형식 (예: `text/markdown`, `application/pdf`, `text/html`) |
| `raw_hash` | `hex32` | 원본 바이트의 SHA-256 해시 |
| `content_hash` | `hex32` | `SHA-256(salt ‖ 추출 Markdown UTF-8 바이트)`. 추출본은 `contents` 표의 이 항목 위치에 저장 |
| `converter` | 비어 있지 않은 문자열 | 변환기 이름·버전 (예: `plain`, `pypdf:7.2.0`, `markitdown:0.1.9`, `trafilatura:2.4.0`, `docling`) |
| `tags` | 문자열 배열 | 비어 있지 않은 문자열, 정렬·중복 없음 |
| `recorded_at`, `writer`, `client`, `session` | 공통 행위자 필드 | |

* `document` 항목의 `origin`은 항상 `"external"`이다 (`docs/design.md` §7.2, §14.2).
* 문서 조각(chunk)은 파생 색인이므로 로그에 기록하지 않고 `contents`의 추출 Markdown에서 결정론적으로 재생성한다.

## 4. 내용

* 내용은 로그 밖 `contents` 저장소에 위치별로 `salt`와 함께 둔다.
* `salt`는 16바이트 무작위 값이다(NIST SP 800-132 §5.1의 최소 128비트).
* 내용은 비어 있지 않은 UTF-8 바이트이며, 받은 그대로 저장한다(정규화하지 않음).
* 검증기는 `SHA-256(salt ‖ 내용)`이 항목의 `content_hash`와 같은지 확인한다. 내용이 없으면 `delete` 항목(S11에서 정의)이 있을 때만 허용하고, 없으면 그 기억은 `broken`이다.

## 5. 체크포인트

C2SP [tlog-checkpoint](https://c2sp.org/tlog-checkpoint) 노트 본문:

```
<origin>
<트리 크기, 앞자리 0 없는 10진수>
<루트 해시 b64>
```

* 각 줄은 `0x0A`로 끝난다.
* 서명되지 않은 체크포인트는 `gonlith verify`가 출력하는 현재 상태 요약이다.
* **기본 모드 체크포인트 파일:** 데이터 폴더의 `storage.checkpoint_file`(기본 `checkpoint.txt`)에 저장한다 (`docs/design.md` §13.2).
  * **갱신:** 로그 재생 검증이 정상(`ok`)이고 현재 크기가 저장된 체크포인트 크기보다 클 때, 같은 폴더의 임시 파일에 쓰고 `fsync`한 뒤 원자적 교체(`os.replace`)로 갱신한다.
  * **대조:** 서버 시작·`refresh`·`gonlith verify` 시 기존 체크포인트 파일이 있으면 원점(`origin`) 일치, 현재 `size >= saved_size`, 그리고 `root_at(saved_size) == saved_root`를 대조한다. 어긋나면 꼬리 잘라내기·일관된 재작성·원점 교체로 판정해 무결성 경고를 기록한다.
* 보호 모드의 서명 승인문은 이 세 줄 뒤에 확장 줄로 동작 목록을 붙인 signed-note로 정의할 예정이다(`docs/protection-mode.md` §6.5).

## 6. SQLite 저장 (참고 구현)

규격의 일부가 아니라 참고 구현의 배치다. 다른 구현은 위 §1–§5만 지키면 된다.

| 테이블 | 열 | 비고 |
| :--- | :--- | :--- |
| `log` | `position INTEGER PRIMARY KEY`, `entry BLOB NOT NULL` | `UPDATE`·`DELETE` 거부 트리거 (실수 방지용, 보안 장치 아님) |
| `contents` | `position INTEGER PRIMARY KEY`, `salt BLOB NOT NULL`, `content BLOB NOT NULL` | 진짜 삭제(S11) 때 행을 지움 |
| `search_fts` | FTS5 `content_tokens`, `tags_tokens`(꼬리표와 `search_words`), `category_tokens`, `space UNINDEXED`, rowid = 위치 | 다중 컬럼 BM25F 파생 색인. 활성 기억만. 로그 루트·스키마·토크나이저가 어긋나면 다시 만듦 |
| `dedup` | `space`, `norm_hash`, `position` | 완전 중복 확인용 파생 표 (NFKC·대소문자·공백 정규화 해시). `append_memory` 트랜잭션 안에서 원자적으로 중복 확인 |
| `index_meta` | `key`, `value` | 색인의 토크나이저 이름·스키마 판·문서 나누기 규칙(`chunker`)·로그 크기·로그 루트 |
| `mirror_manifest` | `rel_path TEXT PRIMARY KEY`, `sha256 TEXT NOT NULL` | Markdown 거울 폴더(§7.4)의 마지막 생성 파일 해시. 사용자가 수동 수정한 거울 파일을 덮어쓰기 전에 감지해 수집함(`inbox`)에 보관하는 용도 |
| `doc_chunks`, `chunk_fts` | `chunk_id`, `doc_position`, `chunk_index`, `heading_path`, `text` / FTS5 다중 컬럼 | 수집 문서 조각과 Contextual Chunking 파생 색인 (`docs/design.md` §8.2). `contents`에서 언제든 재구축 가능 |
| `ingest_problems` | `id`, `source_uri`, `reason`, `needs_ocr`, `created_at` | 실패했거나 스캔 PDF(`docling` 권장)로 분류된 수집 문제 목록 (`docs/design.md` §8.2) |
| `mcp_tasks` | `task_id`, `status`, `status_message`, `result_json`, `created_at`, `updated_at` | `io.modelcontextprotocol/tasks` 비동기 작업 상태 영속 표 (`docs/design.md` §11.1) |
| `worker_lease`, `jobs` | `role`, `owner_id`, `pid`, `expires_at` / `id`, `kind`, `payload_json`, `status`, `attempts`, `error` | SQLite `BEGIN IMMEDIATE` 기반 만료형 백그라운드 담당 리스(`role = watcher`)·폴더별 동기화 리스(`role = sync:<폴더 id>`)와 영속 작업 큐 (`docs/design.md` §6) |
| `watch_folders`, `watched_files` | `id`, `path`, `space`, `include_extensions`, `exclude_patterns` / `folder_id`, `file_path`, `raw_hash`, `doc_position`, `mtime_ns` | 감시 폴더 등록과 파일 해시·문서 매핑 파생 표 (`docs/design.md` §8.4) |
| `tidy_kept` | `key TEXT PRIMARY KEY`, `kept_at` | 정리함에서 "둘 다 두기·그대로 두기"를 고른 제안. 키는 종류와 내용 해시로 만들어 내용이 바뀌면 다시 제안 (`docs/design.md` §10.1) |
| `fact_candidates` | `id`, `document`, `content`, `status`(open·saved·skipped), `model`, `created_at`, 문서·내용 조합은 하나만 | 대화에서 뽑은 사실 후보와 사람이 고른 결과. 지우면 버린 후보가 다시 제안될 수 있음 (`docs/design.md` §8.5) |
| `semantic.db` (별도 파일): `vectors`, `meta` | `text_hash BLOB PRIMARY KEY`, `tokens`, `data` / `key`, `value` | 의미 검색 벡터. 키는 내용의 SHA-256, `data`는 토큰마다 int8 128개. 모델이 바뀌면 비우고, 백업에 넣지 않음 (`docs/design.md` §9) |
