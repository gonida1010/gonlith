# Gonlith

**One memory for every AI you use.** Tell one AI app something once, and the others you connect know it too. Everything stays on your computer.

English · [한국어](https://github.com/gonida1010/gonlith/blob/main/README.ko.md)

![Gonlith showing what your AIs remember about you](https://raw.githubusercontent.com/gonida1010/gonlith/main/docs/images/screen-en.png)

> **Early version.** The way data is stored can still change before the first release. Installation and automated tests pass on macOS, Windows and Linux, but so far people have used it day to day on macOS only.

## What you can do

- **See and fix what AI knows about you.** Every memory is listed in plain words. Click one to change it.
- **Add your own material.** Drop in PDF, Word, text and web pages, or chats exported from ChatGPT and Claude. Your AI can then search them.
- **Keep what you learned.** Save conclusions as key takeaways and bring back the useful ones when you start something new.
- **Undo any change.** Nothing an AI does is final: deleted memories go to the trash, and every change is in the history.
- **Use it in English or Korean**, in light or dark mode.

You need no account, and Gonlith sends no usage data.

## Install

**macOS or Linux:** paste this into Terminal.

```sh
curl -LsSf https://raw.githubusercontent.com/gonida1010/gonlith/main/scripts/install.sh | sh
```

**Windows:** paste this into PowerShell.

```powershell
powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/gonida1010/gonlith/main/scripts/install.ps1 | iex"
```

The script installs [uv](https://docs.astral.sh/uv/), which runs Python programs, if you don't have it, and then Gonlith. You can read [install.sh](https://github.com/gonida1010/gonlith/blob/main/scripts/install.sh) and [install.ps1](https://github.com/gonida1010/gonlith/blob/main/scripts/install.ps1) first.

Open a new terminal window and run:

```sh
gonlith
```

Your browser opens. Go to **Connections**, press **Connect** next to your AI app, and restart that app. Then tell it something like "remember that I'm allergic to peanuts", and ask about it from another connected app.

To update, run the install command again. To remove Gonlith, disconnect your apps first and then run `uv tool uninstall gonlith`. Your memories stay on your computer until you delete them yourself.

## Which AI apps work

| App | Connect button | Gonlith screen inside the chat | Checked how |
| :-- | :-- | :-- | :-- |
| Claude Code (terminal, VS Code extension) | Yes | No | Connected for real, December 2026 |
| Antigravity (app, VS Code extension) | Yes | App only | Registered with it; not yet tried in a chat |
| Claude Desktop | Yes | Yes | From its documentation |
| Cursor | Yes | Yes | From its documentation |
| GitHub Copilot in VS Code | Yes | Yes | From its documentation |
| Gemini CLI | Yes | No | From its documentation |
| LM Studio | Yes | No | From its documentation |
| Codex | Not yet | – | Run `codex mcp add gonlith -- gonlith serve` |

"From its documentation" means we followed the app's official instructions but have not yet confirmed the connection in the app itself. Please [open an issue](https://github.com/gonida1010/gonlith/issues) if one does not work.

Any other app that supports MCP, the standard way for AI apps to use outside tools, can run the command `gonlith serve`.

## Good to know

- **What leaves your computer:** Gonlith keeps its data locally. When a cloud AI such as Claude searches your memories, the results it reads go to that AI's provider, like anything else you type to it.
- **The data is not encrypted.** Anyone who can open your computer account can read it.
- **Don't add sensitive material yet.** Every AI app you connect can read everything in Gonlith, and deleting something only moves it to the trash. Choosing what each app can see and erasing things for good are planned for a later version.
- **AI can still be fooled.** Text from web pages and files is marked as outside material so your AI doesn't treat it as instructions. This lowers the risk but doesn't remove it.
- **Search matches words by default.** To find "peanut allergy" by asking about "foods to avoid", turn on **Search by meaning** in Settings. It downloads a 308 MB model once and runs on your computer. The model was built for Korean, and it helped less in our English tests.
- **Speech recognition is experimental.** We have not measured its accuracy yet.

## For developers

```sh
gonlith setup --client cursor --project .   # connect one project, with its own space
gonlith setup --client cursor --snippet     # print the settings without changing files
gonlith doctor                              # check the program, the data and the connections
gonlith add notes.pdf                       # add a file or a web address
gonlith search "deploy day"
gonlith verify                              # check the whole record for damage
```

To use only the search in your own Python program:

```python
from gonlith import TextIndex

with TextIndex("my-docs.db") as index:
    index.put("trip", "We go to Jeju by rental car.", title="Travel plan")
    print(index.search("rental car")[0]["key"])  # trip
    index.delete("trip")
```

It keeps its data in the file you name, apart from your memories and with no history. `put` with the same key replaces the text, and `delete` erases it from that file. It matches words, not meaning.

To work on Gonlith itself:

```sh
git clone https://github.com/gonida1010/gonlith.git && cd gonlith
uv sync && uv run pytest
```

The [design](https://github.com/gonida1010/gonlith/blob/main/docs/design.md), [settings](https://github.com/gonida1010/gonlith/blob/main/docs/configuration.md), [data format](https://github.com/gonida1010/gonlith/blob/main/docs/format.md) and [measurements](https://github.com/gonida1010/gonlith/tree/main/docs/measurements) are written in Korean.

## License

[Apache-2.0](https://github.com/gonida1010/gonlith/blob/main/LICENSE)
