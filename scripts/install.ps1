# Windows 설치: uv가 없으면 설치하고 gonlith를 설치·갱신한다 (docs/design.md §11.4)
$ErrorActionPreference = "Stop"
$package = if ($env:GONLITH_PACKAGE) { $env:GONLITH_PACKAGE } else { "gonlith @ https://github.com/gonida1010/gonlith/archive/refs/heads/main.zip" }
$env:Path = "$HOME\.local\bin;$env:Path"
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
  Invoke-RestMethod https://astral.sh/uv/install.ps1 | Invoke-Expression
}
uv tool install --python 3.14 --reinstall-package gonlith $package
if ($LASTEXITCODE -ne 0) { throw "gonlith could not be installed" }
uv tool update-shell
Write-Host "`nGonlith is installed. Open it with:`n  $(uv tool dir --bin)\gonlith.exe"
