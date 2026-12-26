# Gonlith

**어떤 AI를 쓰든 기억은 하나로.** AI 앱 하나에 한 번 말해 두면 연결한 다른 AI도 압니다. 데이터는 내 컴퓨터에 저장됩니다.

[English](https://github.com/gonida1010/gonlith/blob/main/README.md) · 한국어

![AI가 나에 대해 기억하는 내용을 보여 주는 Gonlith 화면](https://raw.githubusercontent.com/gonida1010/gonlith/main/docs/images/screen-ko.png)

> **초기 버전입니다.** 첫 정식 버전 전에는 데이터 저장 방식이 바뀔 수 있습니다. 설치와 자동 시험은 macOS, Windows, Linux에서 모두 통과했지만, 사람이 직접 써 본 것은 아직 macOS뿐입니다.

## 할 수 있는 일

- **AI가 나에 대해 아는 것을 보고 고치기.** 모든 기억이 쉬운 말로 나옵니다. 눌러서 바로 고칩니다.
- **내 자료 넣기.** PDF, Word, 텍스트, 웹 페이지, ChatGPT와 Claude에서 내보낸 대화를 넣으면 AI가 찾아 읽습니다.
- **알게 된 것 남기기.** 결론을 핵심으로 모아 두고, 새 일을 시작할 때 쓸 만한 것을 다시 꺼냅니다.
- **무엇이든 되돌리기.** 지운 기억은 휴지통으로 가고, 모든 변경이 기록에 남습니다.
- **한국어와 영어**, 밝은 화면과 어두운 화면을 고를 수 있습니다.

계정이 필요 없고, 사용 기록을 보내지 않습니다.

## 설치

**macOS, Linux:** 터미널에 붙여 넣으세요.

```sh
curl -LsSf https://raw.githubusercontent.com/gonida1010/gonlith/main/scripts/install.sh | sh
```

**Windows:** PowerShell에 붙여 넣으세요.

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/gonida1010/gonlith/main/scripts/install.ps1 | iex"
```

파이썬 프로그램을 실행해 주는 [uv](https://docs.astral.sh/uv/)가 없으면 먼저 설치하고, 이어서 Gonlith를 설치합니다. 실행 전에 [install.sh](https://github.com/gonida1010/gonlith/blob/main/scripts/install.sh)와 [install.ps1](https://github.com/gonida1010/gonlith/blob/main/scripts/install.ps1)의 내용을 볼 수 있습니다.

터미널 창을 새로 열고 실행하세요.

```sh
gonlith
```

브라우저가 열리면 **연결**에서 쓰는 AI 앱 옆의 **연결**을 누르고 그 앱을 다시 켜세요. 그런 다음 "나 땅콩 알레르기 있는 거 기억해 줘"처럼 말하고, 연결한 다른 앱에서 물어보세요.

업데이트하려면 설치 명령을 다시 실행하세요. 지우려면 앱 연결을 먼저 끊고 `uv tool uninstall gonlith`를 실행하세요. 저장한 기억은 직접 지우기 전까지 컴퓨터에 남습니다.

## 쓸 수 있는 AI 앱

| 앱 | 연결 버튼 | 대화창 안에서 Gonlith 화면 보기 | 확인 방법 |
| :-- | :-- | :-- | :-- |
| Claude Code (터미널, VS Code 확장) | 있음 | 안 됨 | 2026년 12월에 실제로 연결 |
| Antigravity (앱, VS Code 확장) | 있음 | 앱만 됨 | 등록까지 확인, 대화는 아직 |
| Claude Desktop | 있음 | 됨 | 공식 문서 |
| Cursor | 있음 | 됨 | 공식 문서 |
| VS Code의 GitHub Copilot | 있음 | 됨 | 공식 문서 |
| Gemini CLI | 있음 | 안 됨 | 공식 문서 |
| LM Studio | 있음 | 안 됨 | 공식 문서 |
| Codex | 아직 없음 | – | `codex mcp add gonlith -- gonlith serve` 실행 |

"공식 문서"는 앱의 공식 안내대로 만들었지만 그 앱에서 직접 연결해 보지는 못했다는 뜻입니다. 안 되는 앱이 있으면 [이슈](https://github.com/gonida1010/gonlith/issues)로 알려 주세요.

AI 앱이 외부 도구를 쓰는 표준 방식인 MCP를 지원하는 다른 앱에서는 `gonlith serve` 명령을 등록하면 됩니다.

## 알아 둘 점

- **컴퓨터 밖으로 나가는 것:** 데이터는 컴퓨터에 저장합니다. 다만 Claude 같은 클라우드 AI가 기억을 검색하면, 그 AI가 읽은 결과는 직접 입력한 글처럼 AI 회사로 전송됩니다.
- **데이터를 암호화하지 않습니다.** 내 컴퓨터 계정을 열 수 있는 사람은 읽을 수 있습니다.
- **민감한 자료는 아직 넣지 마세요.** 연결한 AI 앱은 Gonlith에 있는 내용을 모두 읽을 수 있고, 지운 것은 휴지통으로 옮겨질 뿐입니다. 앱마다 볼 수 있는 범위를 고르는 기능과 완전히 지우는 기능은 다음 버전에 넣을 계획입니다.
- **AI는 여전히 속을 수 있습니다.** 웹과 파일에서 온 글은 AI가 지시로 받아들이지 않도록 외부 자료라고 표시합니다. 위험을 줄일 뿐 없애지는 못합니다.
- **검색은 기본으로 단어를 맞춰 찾습니다.** "피해야 하는 음식"으로 "땅콩 알레르기"를 찾으려면 설정에서 **뜻으로 찾기**를 켜세요. 308MB 모델을 한 번 내려받고 컴퓨터 안에서 실행합니다. 한국어용 모델이라 영어에서는 효과가 더 작았습니다.
- **음성 인식은 시험 단계입니다.** 정확도를 아직 재지 않았습니다.

## 개발자용

```sh
gonlith setup --client cursor --project .   # 프로젝트 하나만 연결하고 전용 공간 쓰기
gonlith setup --client cursor --snippet     # 파일을 바꾸지 않고 설정 내용만 보기
gonlith doctor                              # 프로그램, 데이터, 연결 점검
gonlith add notes.pdf                       # 파일이나 웹 주소 넣기
gonlith search "배포 요일"
gonlith verify                              # 전체 기록이 손상되지 않았는지 검사
```

내 파이썬 프로그램에서 검색만 쓰려면:

```python
from gonlith import TextIndex

with TextIndex("my-docs.db") as index:
    index.put("trip", "제주도 여행은 렌터카로 다닌다", title="여행 계획")
    print(index.search("렌터카")[0]["key"])  # trip
    index.delete("trip")
```

지정한 파일에만 저장하며, 내 기억과 섞이지 않고 이력도 남기지 않습니다. 같은 이름으로 다시 `put` 하면 글이 바뀌고, `delete` 하면 그 파일에서 실제로 지워집니다. 뜻이 아니라 단어를 맞춰 찾습니다.

Gonlith를 직접 고치려면:

```sh
git clone https://github.com/gonida1010/gonlith.git && cd gonlith
uv sync && uv run pytest
```

[설계](https://github.com/gonida1010/gonlith/blob/main/docs/design.md) · [설정값](https://github.com/gonida1010/gonlith/blob/main/docs/configuration.md) · [데이터 형식](https://github.com/gonida1010/gonlith/blob/main/docs/format.md) · [측정 기록](https://github.com/gonida1010/gonlith/tree/main/docs/measurements)

## 라이선스

[Apache-2.0](https://github.com/gonida1010/gonlith/blob/main/LICENSE)
