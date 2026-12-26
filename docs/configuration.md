# Gonlith 설정값과 출처

> 설계 정본: [`docs/design.md`](design.md) §5 #6 — 출처 없는 상수는 두지 않는다. 기본값은 `src/gonlith/defaults.toml`, 사용자 덮어쓰기는 데이터 폴더의 `config.toml`이다.
> 보호 모드(선택)의 키·권한은 설정 파일이 아니라 서명된 로그에 둔다 (`docs/protection-mode.md` §6.8).

| 키 | 기본값 | 출처·근거 | 재검토 |
| :--- | :--- | :--- | :--- |
| `storage.database_file` | `gonlith.db` | 이름일 뿐 동작에 영향 없음 | — |
| `storage.checkpoint_file` | `checkpoint.txt` | 기본 모드 무결성 대조용 체크포인트 파일 (`docs/format.md` §5, `docs/design.md` §13.2) | — |
| `storage.busy_timeout_seconds` | `30.0` | 다른 프로세스의 쓰기가 끝나기를 기다리는 시간. 5초에서는 48개 프로세스가 쉬지 않고 쓸 때 저장이 실패했고, 30초에서는 실패가 없었다 | 확인: `docs/measurements/s1-record-layer.md` §4 |
| `storage.fullfsync` | `true` | 켜면 저장 p50 3.9 ms, 끄면 0.09 ms. macOS `fsync`는 드라이브 캐시를 비우지 않아 전원 차단 시 마지막 저장이 사라질 수 있음 (`docs/measurements/s2-mcp-core.md` §2) | — |
| `storage.wal_autocheckpoint_pages` | `1000` | SQLite 문서 기본값([sqlite.org/pragma.html#pragma_wal_autocheckpoint](https://www.sqlite.org/pragma.html#pragma_wal_autocheckpoint)). WAL 무한 증가 방지 | S6 장기 실행 관찰 |
| `storage.backup_keep_count` | `5` | `VACUUM INTO` 자동 스냅샷 보관 세대 수 (S6 적용, 디스크 사용량 제한) | S6 |
| `storage.backups_dir` | `backups` | `VACUUM INTO` 온라인 스냅샷 백업 저장 폴더 (`docs/design.md` §6) | — |
| `storage.backup_interval_hours` | `24` | 하루 한 번. `backup_keep_count` 5와 합쳐 사용한 날 기준 최근 5일치를 되돌릴 수 있음. `0`이면 자동 백업 끔 (`docs/design.md` §6) | 저장소가 커지면 디스크 사용량 확인 |
| `watch.background` | `true` | MCP 서버·관리 화면이 켜질 때 감시·백업을 자동 실행. 콜드 기동 p50 +32 ms (`docs/measurements/s6-watch-backup.md` §6) | — |
| `watch.lease_ttl_seconds` | `30.0` | SQLite 백그라운드 담당 리스 만료 시간 (`docs/design.md` §6). 비정상 종료 후 자동 인계 기준. 담당은 이 시간의 1/3마다 갱신하며, 새로 등록한 폴더도 이 주기 안에 감시 시작 | S6 실측 |
| `watch.stop_wait_seconds` | `5.0` | 종료할 때 백그라운드 담당이 하던 일을 마치기를 기다리는 시간. 넘으면 기다리지 않고 종료하는 판단값 | 실사용 |
| `watch.debounce_ms` | `500` | `watchfiles` 변경 묶음 대기 시간(ms). 연속 저장 중 중복 재수집 방지 (`docs/design.md` §8.4) | S6 실측 |
| `watch.include_extensions` | `[".md", ".markdown", ".txt", ".pdf", ".docx", ".html", ".htm", ".srt", ".vtt"]` | 감시 폴더 기본 수집 확장자 목록 (`docs/design.md` §8.4) | — |
| `watch.exclude_patterns` | `[".git", ".obsidian", ".trash", "node_modules", "__pycache__", ".venv", ".DS_Store"]` | 감시 폴더 기본 제외 경로·폴더 패턴 (`docs/design.md` §8.4) | — |
| `watch.estimate_ms_per_file` | `25` | 감시 폴더 최초 등록 시 예상 소요 시간 산출용 파일당 기준 시간(ms) (`docs/design.md` §8.4) | S6 실측 |
| `storage.sync_folder_markers` | 5종 (`Mobile Documents`, `CloudStorage`, `Dropbox`, `OneDrive`, `Google Drive`) | 클라우드 동기화 폴더 내 SQLite WAL 손상 경고 판별용 경로 표식 (`docs/design.md` §6) | OS별 경로 추가 시 |
| `spaces.personal` | `personal` | 개인 공간 이름. 검색은 기본적으로 현재 공간 + 이 공간 (`docs/design.md` §11.2) | — |
| `spaces.visibility` | `{}` | 공간별 공개 범위 맵(`all`·`local_only`·`hidden`, 미지정 시 `all`). `hidden` 공간은 Markdown 거울 생성에서 제외 (`docs/design.md` §7.4, §11.3) | S10 전체 공개 범위 연동 |
| `mirror.enabled` | `true` | 저장소 변경 시 단방향 Markdown 거울 폴더 자동 갱신 여부 (`docs/design.md` §7.4, 확정 D11) | — |
| `mirror.dir` | `mirror` | Markdown 거울 폴더 경로 (상대 경로면 데이터 폴더 하위, 절대 경로면 지정 위치 사용) | — |
| `mirror.inbox_dir` | `inbox` | 사용자가 수동 수정한 거울 파일을 덮어쓰기 전에 보관하는 수집함 폴더 경로 (상대 경로면 데이터 폴더 하위) | — |
| `mirror.header_notice` | 자동 생성 안내 문구 | 거울 파일 상단 편집 금지 안내 문구 (`docs/design.md` §7.4) | — |
| `setup.server_key` | `gonlith` | 클라이언트 MCP 설정 파일에 등록하는 서버 키 이름 (Gemini CLI 정책상 밑줄 미포함, `docs/research.md` §12) | — |
| `setup.backup_suffix` | `.gonlith.bak` | 클라이언트 설정 파일 수정 전 백업 파일 접미사 (`docs/design.md` §11.4) | — |
| `src/gonlith/clients.toml` | 클라이언트 6종 경로·형식·호환표 | 자주 바뀌는 클라이언트별 설정 경로·로컬/외부 구분을 코드가 아닌 데이터 파일에 외부화 (`docs/design.md` §11.4, 확인일 2026-12-04) | 클라이언트 업데이트 시 |
| `ingest.blobs_dir` | `blobs` | 업로드·수집 원본 파일의 내용 해시(`raw_hash`) 사본 저장 폴더 (`docs/design.md` §8.2) | — |
| `ingest.chunk_max_chars` | `600` | 문서 조각 최대 글자 수. 300·600·1,200자 비교에서 선택 (`docs/measurements/s9-storage-and-judging.md` §1). 바꾸면 문서 색인을 자동으로 다시 만듦 | 실제 한국어 PDF 측정 (V11) |
| `ingest.contextual_headers` | `true` | Contextual Chunking(`[문서 제목 > 상위 헤딩 경로]` 머리말 자동 결합, `docs/design.md` §8.2) | S5 A/B 측정으로 검증 |
| `ingest.pdf_min_chars_per_page` | `40` | PDF 페이지당 평균 추출 글자 수 임계값. 미만이면 스캔·복잡 표 PDF로 자동 분류해 `docling` 재추출 제안 (`docs/design.md` §8.2) | V11 PDF 묶음 측정 |
| `ingest.web_max_bytes` | `5242880` | 웹 수집 본문 최대 크기 (5 MiB, `docs/design.md` §8.3) | — |
| `ingest.web_timeout_seconds` | `15.0` | 웹 수집 요청 시간 제한 (`docs/design.md` §8.3) | — |
| `ingest.max_upload_bytes` | `26214400` | 파일 업로드·수집 최대 크기 (25 MiB) | — |
| `ingest.block_private_networks` | `true` | SSRF 방어: 사설·루프백·링크로컬 IP 주소 웹 수집 차단 (`docs/design.md` §8.3) | — |
| `ingest.docling_command` | `docling` | 선택적 무거운 변환기(`docling`) 외부 실행 명령 (`docling` 2.151~2.154가 `typer<0.28`에 고정되어 별도 환경/CLI로 호출, `docs/research.md` §8) | `docling`의 `typer>=0.29` 지원 시 |
| `voice.asr_command` | `whisper-cli` | 선택적 로컬 음성 인식기 실행 명령 (`whisper.cpp` MIT, `docs/design.md` §8.5, `docs/research.md` §10) | S5b CER 측정 후 |
| `voice.asr_model_path` | `""` | 로컬 음성 인식 모델 파일 경로 (예: `ggml-large-v3-turbo.bin`, 사용자가 켤 때 지정) | S5b CER 측정 후 |
| `voice.language` | `ko` | 로컬 음성 인식 기본 언어 코드 | — |
| `voice.keep_original_audio` | `false` | 원본 음성 파일 기본 미보관 (`docs/design.md` §8.5: 용량·타인 음성 보호, 사용자가 고를 때만 보관) | — |
| `voice.consent_notice` | 녹음 동의 안내 문구 | 녹음 파일을 가져올 때 CLI에 표시하는 동의 안내 (CLI는 영어, 화면 문구는 `src/gonlith/ui/i18n.json`) (`docs/design.md` §8.5) | — |
| `search.tokenizer` | `bigram` | 합성 평가셋 R@5 0.942(기준선 0.575), Belebele 0.919(0.626), Ko-StrategyQA 0.616(0.367). kiwi와 차이는 −0.002~+0.018인데 설치 126 MB, 색인 생성 20배 (`docs/measurements/s2-mcp-core.md` §1, §1b) | 의미 검색을 끈 경우의 기본값 |
| `search.default_limit` | `10` | 공개 데이터에서 2-gram R@10이 R@5보다 Belebele +0.029, Ko-StrategyQA +0.084 높음. 합성 평가셋에서는 같았음 (`docs/measurements/s2-mcp-core.md` §1, §1b). 의미 검색에서도 R@10이 R@5보다 0.01~0.11 높아 유지. 긴 응답은 `max_output_chars`가 막음 | — |
| `search.max_limit` | `100` | 단일 질의 `limit` 상한. 음수·0·과대 `limit`으로 인한 전수 스캔 방지 (`docs/design.md` §11.1) | S7 대규모 저장소 측정 |
| `search.max_output_chars` | `50000` | Claude Code는 텍스트 결과가 5만 자를 넘으면 대화 대신 파일로 뺀다 ([MCP 출력 제한](https://code.claude.com/docs/en/mcp-servers), 2026-11-21 확인) | 다른 클라이언트 제한 확인 시 (V4) |
| `search.bm25_weights` | `[1.0, 1.5, 0.5]` | FTS5 BM25F 컬럼 가중치(`content`, `tags`, `category`). 명시 태그는 본문보다 높게, 분류는 보조 가중치로 시작 (`docs/design.md` §9) | S2·S7 평가셋 측정으로 조정 |
| `search.pinned_boost` | `1.5` | 단어 검색에서 중요(`pinned`) 기억의 점수 승수 (`docs/design.md` §7.2, §9) | 정리 단계(S8) 이후 |
| `search.weak_match_share` | `0.4` | 가장 잘 맞는 결과가 질문의 낱말 조각 중 이 비율보다 적게 겹치면 약한 결과로 보고 다른 기억을 덧붙임. 조정용 질문에서 골라 검증용에서 관계없는 결과의 75~94%를 가려냄 (`docs/measurements/s2-mcp-core.md` §9) | 실제 사용 |
| `search.no_match_pinned`, `search.no_match_recent` | `5`, `100` | 결과가 없거나 약할 때 덧붙이는 중요 기억과 최근 기억의 최대 개수. 100은 짧은 기억이 아래 글자 수에 담기는 만큼. 중요 5개는 판단값. 둘 다 `0`이면 덧붙이지 않음 (`docs/measurements/s2-mcp-core.md` §9) | 실제 사용 |
| `search.no_match_max_chars` | `4000` | 덧붙이는 목록의 글자 수 상한. 합성 기억 100개가 약 3,700자. 남은 자리에 안 들어가는 긴 기억은 건너뜀. 판단값 | 실제 사용 |
| `semantic.model` | `kure-v2` | 의미 검색 모델 자산 이름 (`src/gonlith/models/`). 후보 6종 중 선택 (`docs/measurements/s7-semantic-search.md` §2) | 새 한국어 모델 공개 시 |
| `semantic.models_dir`, `semantic.database_file` | `models`, `semantic.db` | 데이터 폴더 안의 모델 폴더와 벡터 파일. 둘 다 지워도 다시 만들 수 있음 (`docs/design.md` §9) | — |
| `semantic.base_url` | Hugging Face 고정 커밋 주소 | 모델 카드의 공식 배포처. 받은 파일은 `recipe.json`의 SHA-256과 대조 | — |
| `semantic.download_timeout_seconds` | `60.0` | 응답이 멈춘 연결을 끊는 시간. 전체 내려받기 시간 제한이 아님. 판단값 | 느린 회선 보고 시 |
| `semantic.threads` | `4` | 일반 노트북의 고성능 코어 수에 맞춘 판단값. 측정에서 4스레드와 8스레드의 질의 시간은 15.2 ms와 14.1 ms | 저사양 기기 측정 |
| `semantic.window_tokens` | `1024` | 한 번에 인코딩하는 토큰 수. 긴 글은 창으로 나눠 모두 색인. LongMemEval-ko nDCG 0.649로 나누지 않은 측정(0.645)과 같은 수준 | — |
| `semantic.embed_batch_chars` | `4000` | 색인 한 묶음의 글자 수. 묶음마다 저장하고 리스를 갱신함. 판단값 | 저사양 기기 측정 |
| `semantic.scan_block_tokens` | `4096` | 검색할 때 한 번에 비교하는 토큰 수. 65,536보다 약 30% 빠름 (`docs/measurements/s7-semantic-search.md` §5) | — |
| `semantic.search_budget_seconds` | `0.5` | 검색 중 새 항목을 색인하는 데 쓰는 시간. 짧은 기억 약 100개 분량. 판단값 | 저사양 기기 측정 |
| `semantic.pinned_margin` | `0.018` | 중요 기억에 더하는 점수. 의미 평가셋 상위 5개에서 이웃한 순위의 점수 차 중앙값 | 정리 단계(S8) 이후 |
| `semantic.idle_unload_seconds` | `600.0` | 이 시간 동안 쓰지 않으면 모델을 메모리에서 내림. 다시 올리는 데 약 0.15초. 판단값 | — |
| `insights.category`, `insights.brief_category` | `insight`, `note` | 핵심과 시작 노트로 쓰는 기억 분류. 새 항목 종류를 만들지 않기 위함 (`docs/design.md` §7.5) | — |
| `insights.brief_heading` | `ko`·`en` 문구 | 시작 노트 첫 줄 문구. 화면 언어를 따름 | — |
| `insights.related_limit` | `10` | 새로 시작하기에서 보여 줄 후보 수. `search.default_limit`과 같게 | 실제 사용 |
| `insights.preselect_top` | `1` | 미리 체크할 상위 순위 수 (`docs/measurements/s7b-insights.md` §1) | 실제 사용 |
| `insights.shared_extra` | `3` | 다른 공간의 핵심을 검색 결과에 덧붙이는 최대 개수. 판단값. 자기 공간 결과는 줄지 않음 (`docs/measurements/s7b-insights.md` §2) | 실제 사용 |
| `insights.excluded_spaces` | `[]` | 핵심을 다른 공간과 공유하지 않을 공간 | — |
| `insights.private_visibility` | `["hidden", "local_only"]` | 항상 공유하지 않는 공개 범위 (`docs/design.md` §11.3) | — |
| `insights.merge_reason`, `insights.unmerge_reason` | `merged:#{id}`, `unmerge:#{id}` | 합치기를 한 번에 되돌리려고 이력에 남기는 표시 | — |
| `tidy.similar_threshold` | `0.684` | 비슷한 짝으로 보는 점수. 한 사람당 잘못된 알림 0.5건 기준 (`docs/measurements/s8-tidy.md` §1) | 실제 사용 |
| `tidy.max_tokens` | `60000` | 한 번에 비교하는 기억의 토큰 합. 넘으면 오래된 것부터 빼고 화면에 알림. 판단값 | 저사양 기기 측정 |
| `tidy.show_limit` | `20` | 한 화면에 보여 줄 짝 수. 판단값. 전체 개수는 따로 표시 | 실제 사용 |
| `tidy.auto_exact_duplicates` | `true` | 완전 중복 자동 정리 (`docs/decisions.md` D10) | — |
| `tidy.duplicate_reason` | `auto-duplicate:#{id}` | 자동 정리를 이력에서 알아보는 표시 | — |
| `local_ai.base_url` | `http://127.0.0.1:11434/v1` | 로컬 AI 주소(OpenAI 호환). 기본은 Ollama의 문서화된 주소. 다른 컴퓨터 주소로 바꾸면 대화 내용이 그곳으로 전송됨 | 확인: 로컬 실행 |
| `local_ai.timeout_seconds` / `list_timeout_seconds` | `300.0` / `3.0` | 답 하나와 모델 목록을 기다리는 시간. 모델을 처음 올리는 시간을 포함한 판단값 | 실사용 |
| `local_ai.reasoning_effort` | `none` | 생각 과정을 꺼서 빠르게 답하게 함. 측정과 같은 값 (`docs/measurements/s9-storage-and-judging.md` §6) | 확인 |
| `facts.converters` | 대화 내보내기·srt·vtt·whisper.cpp | "기억할 것 뽑기"를 보여 줄 문서 종류 (`docs/design.md` §8.5) | 확인: 시험 |
| `facts.part_max_chars` | `12000` | AI에게 한 번에 보내는 대화 글자 수. Ollama 기본 문맥 안에 들도록 잡은 판단값 | 실사용 |
| `facts.max_tokens` | `3000` | 답 길이 상한. 측정과 같은 값 (`docs/measurements/s9-storage-and-judging.md` §6) | 확인 |
| `facts.category` / `source` | `fact` / `file` | 저장할 분류와 출처. 가져온 파일에서 온 내용이라 외부 내용으로 표시됨 | 확인: 시험 |
| `facts.date_line` / `prompt` | 문구 | AI에게 주는 대화 날짜와 지시문. 측정에 쓴 지시문에 잡담 제외를 더함 | 로컬 AI로 예시 대화 1개 확인, 큰 표본은 실사용 |
| `web.host` | `127.0.0.1` | 로컬 전용 바인딩 (`docs/design.md` §12.1, 외부 노출 금지) | — |
| `web.port` | `8765` | 관리 화면 기본 포트. 이미 쓰이고 있으면 빈 포트로 열고 알림. `--port`로 고른 포트는 바꾸지 않고 오류로 알림 (`docs/design.md` §12.1) | — |
| `web.port_probe_seconds` | `0.3` | 기본 포트를 다른 프로그램이 쓰는지 접속해 볼 때 기다리는 시간. Windows는 닫힌 포트의 응답을 늦게 알려 주므로 상한을 둔 판단값 | Windows 실사용 |
| `web.default_locale` | `auto` | 관리 화면 기본 언어. `auto`는 브라우저 언어를 따름 (문구 파일 `src/gonlith/ui/i18n.json`, `docs/design.md` §12.1) | — |
| `web.default_theme` | `auto` | 관리 화면 기본 밝기. `auto`는 컴퓨터 설정을 따름 | — |
| `web.preferences_file` | `preferences.json` | 화면에서 고른 언어·밝기를 저장하는 데이터 폴더 안 파일 | — |
| `web.preference_choices` | `locale`: `auto`·`ko`·`en`, `theme`: `auto`·`light`·`dark` | 화면에서 고를 수 있는 값. 다른 값은 거절 | 언어 추가 시 |
| `web.cookie_name` | `gonlith_session` | 일회용 토큰 교환 후 발급하는 `HttpOnly; SameSite=Strict` 세션 쿠키 이름. 뒤에 `_포트`가 붙음 (`docs/design.md` §12.1) | — |
| `web.token_bytes` | `24` | 192비트 무작위 일회용 접속 토큰·세션 쿠키 엔트로피 (`secrets.token_urlsafe`) | — |
| `web.history_limit` | `100` | 기록 화면 기본 표시 건수 상한 | — |
| `web.list_limit` | `200` | 관리 화면 목록 기본 조회 건수 상한 | — |
| `limits.max_content_chars` | `50000` | `search.max_output_chars`와 동일 상한. 단일 기억이 출력 예산 전체를 차지하거나 비정상 대용량 주입을 막음 (`docs/design.md` §14.2) | S5 문서 본문과 별도 구분 |
| `limits.max_writes_per_session` | `100` | 세션당 AI 자동 저장 상한 (`docs/design.md` §14.2). 정상 대화 저장 여유를 두면서 반복 폭주·대량 주입 차단 | 실사용·하네스 관찰 |
| `limits.max_writes_per_hour` | `300` | 시간당 AI 자동 저장 상한 (`docs/design.md` §14.2). 다중 세션 반복 주입 차단 | 실사용·하네스 관찰 |
| `limits.max_search_words` | `8` | 기억 하나에 붙는 찾기용 낱말 수 상한. 안내는 3~5개(`docs/measurements/s9-storage-and-judging.md` §5), 여유를 둔 판단값 | 실사용 |
| `limits.max_search_word_chars` | `60` | 찾기용 낱말 하나의 글자 수 상한. 넘으면 버림. 긴 문장으로 검색을 어지럽히지 못하게 하는 판단값 | 실사용 |
| `profile.max_memories_per_category` | `5` | `gonlith://profile/{space}` 분류별 표시 기억 수 상한. 세션 시작 컨텍스트 과다 점유 방지 (`docs/design.md` §11.1) | S2 반복 하네스 토큰 절감 측정 |
| `profile.max_output_chars` | `8000` | `gonlith://profile/{space}` 전체 글자 수 상한 (출력 예산의 약 1/6, 2~3천 토큰 수준 유지) | S2 반복 하네스 측정 |
| `memory.default_category`, `memory.categories` | `fact`, 8종 | `docs/design.md` §7.2 분류 목록 | — |
| `memory.default_source` | `conversation` | AI가 `source`를 생략하는 가장 흔한 경우는 대화 중 저장 | — |
| `server.*`, `prompts.*` | 안내문·도구 설명·프롬프트 문구 | 코드에 넣지 않는 문구 (AGENTS.md 하드코딩 금지) | 클라이언트·하네스 시험 결과로 다듬음 |
| `text.external_open`, `text.external_close`, `text.external_notice`, `text.omitted_notice`, `text.laundering_notice`, `text.no_match_notice`, `text.unknown_space_notice` | 구획·생략·세탁 주의·결과 없음·없는 공간 안내 문구 | `docs/design.md` §14.2 | — |
| `text.nonce_bytes` | `8` | 구획 경계는 응답마다 새로 뽑는 64비트 난수다. 기억을 쓸 때는 경계를 알 수 없으므로 내용에 닫는 경계를 미리 넣어 탈출할 확률은 2⁻⁶⁴ | — |
