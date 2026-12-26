# macOS·Linux 설치: uv가 없으면 설치하고 gonlith를 설치·갱신한다 (docs/design.md §11.4)
set -eu
package="${GONLITH_PACKAGE:-gonlith @ https://github.com/gonida1010/gonlith/archive/refs/heads/main.zip}"
PATH="$HOME/.local/bin:$PATH"
if ! command -v uv >/dev/null 2>&1; then
  curl -LsSf https://astral.sh/uv/install.sh | sh
fi
uv tool install --python 3.14 --reinstall-package gonlith "$package"
uv tool update-shell || true
printf '\nGonlith is installed. Open it with:\n  %s/gonlith\n' "$(uv tool dir --bin)"
