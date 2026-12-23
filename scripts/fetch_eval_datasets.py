# eval/datasets.toml·eval/models.toml에 등록한 평가 데이터와 측정용 모델을 고정 커밋에서 내려받아 캐시에 두고 크기·SHA-256을 잠금 파일에 기록·대조한다 (docs/research.md §9)
import argparse
import hashlib
import json
import sys
import tomllib
import urllib.request
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_REGISTRY = PROJECT_ROOT / "eval" / "datasets.toml"
CHUNK_BYTES = 1 << 20


def sha256_of(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(CHUNK_BYTES), b""):
            digest.update(block)
    return digest.hexdigest()


def download(url, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + ".part")
    with urllib.request.urlopen(url) as response, partial.open("wb") as handle:
        for block in iter(lambda: response.read(CHUNK_BYTES), b""):
            handle.write(block)
    partial.replace(target)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--only", nargs="*", help="ids to fetch (default: all)")
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY, help="registry file with [[dataset]] or [[model]] entries")
    args = parser.parse_args()
    registry = tomllib.loads(args.registry.read_text(encoding="utf-8"))
    cache = PROJECT_ROOT / registry["cache_dir"]
    lock_path = PROJECT_ROOT / registry["lock_file"]
    lock = json.loads(lock_path.read_text(encoding="utf-8")) if lock_path.exists() else {}
    failures = 0
    for entry in registry.get("dataset", []) + registry.get("model", []):
        if args.only and entry["id"] not in args.only:
            continue
        for path in entry["files"]:
            key = f"{entry['id']}@{entry['revision']}/{path}"
            target = cache / entry["id"] / entry["revision"] / path
            if not target.exists():
                download(registry["base_url"].format(id=entry["id"], revision=entry["revision"], path=path), target)
            record = {"size": target.stat().st_size, "sha256": sha256_of(target)}
            if key in lock and lock[key] != record:
                print(f"MISMATCH {key}: locked {lock[key]} got {record}", file=sys.stderr)
                failures += 1
                continue
            lock.setdefault(key, record)
            print(f"ok {record['size']:>12,d} {key}")
    lock_path.write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
