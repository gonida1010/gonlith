# Claude Desktop에 두 번 눌러 설치하는 묶음(dist/gonlith-버전.mcpb)을 만든다 (docs/design.md §11.4)
import argparse
import json
import subprocess
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PACKAGING = ROOT / "packaging" / "mcpb"
PROJECT_FILES = ("src", "pyproject.toml", "uv.lock", ".python-version", "README.md", "LICENSE")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--unpack", type=Path, help="also unpack the bundle here, as Claude Desktop does")
    options = parser.parse_args()
    project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]
    manifest = json.loads((PACKAGING / "manifest.json").read_text(encoding="utf-8"))
    manifest["version"] = project["version"]
    manifest["compatibility"]["runtimes"]["python"] = project["requires-python"]
    listed = subprocess.run(["git", "ls-files", "-z", *PROJECT_FILES], cwd=ROOT, capture_output=True, check=True).stdout
    contents = {name: (ROOT / name).read_bytes() for name in listed.decode("utf-8").split("\0") if name}
    contents["icon.png"] = (PACKAGING / "icon.png").read_bytes()
    contents["manifest.json"] = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    target = ROOT / "dist" / f"{manifest['name']}-{manifest['version']}.mcpb"
    target.parent.mkdir(exist_ok=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as bundle:
        for name in sorted(contents):
            bundle.writestr(zipfile.ZipInfo(name), contents[name], zipfile.ZIP_DEFLATED)
    print(f"{target.relative_to(ROOT)} ({target.stat().st_size / 1024:.0f} KB, {len(contents)} files)")
    if options.unpack:
        with zipfile.ZipFile(target) as bundle:
            bundle.extractall(options.unpack)


if __name__ == "__main__":
    main()
