# MCP 클라이언트 자동 탐지·백업 후 설정 연결/해제·연결 진단(setup·doctor) (docs/design.md §11.2, §11.4)
from datetime import datetime, timezone
from importlib.resources import files
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import time
import tomllib

import anyio
from mcp import Client, StdioServerParameters

from gonlith.config import HOME_ENV, SPACE_ENV
from gonlith.store import Store, sync_folder_warning
from gonlith.verify import replay, verify_with_checkpoint

CLIENTS_RESOURCE = "clients.toml"


class SetupError(ValueError):
    pass


def load_clients_catalog():
    return tomllib.loads(files("gonlith").joinpath(CLIENTS_RESOURCE).read_text(encoding="utf-8"))


def _platform_key(platform_name=None):
    name = platform_name or sys.platform
    if name.startswith("darwin"):
        return "darwin"
    if name.startswith("win"):
        return "win32"
    return "linux"


def _expand_user(path_text, user_home=None):
    if path_text.startswith("~/") or path_text == "~":
        base = Path(user_home) if user_home is not None else Path.home()
        return base / path_text[2:] if path_text.startswith("~/") else base
    return Path(path_text).expanduser()


def resolve_gonlith_command(executable_override=None):
    if executable_override:
        return str(Path(executable_override).expanduser().resolve()), ["serve"]
    program = Path(sys.executable).parent / ("gonlith.exe" if _platform_key() == "win32" else "gonlith")
    if not program.is_file():
        found = shutil.which("gonlith")
        if not found:
            raise SetupError(f"no gonlith program next to {sys.executable} or on PATH; reinstall gonlith")
        program = Path(found)
    uv = os.environ.get("UV")
    if uv and any((folder / "CACHEDIR.TAG").is_file() for folder in program.parents[2:]):
        return uv, ["tool", "run", "gonlith", "serve"]
    return str(program), ["serve"]


def _target_config(client_id, spec, *, platform_key, user_home=None, project_dir=None):
    if project_dir is not None:
        rel = spec.get("project_config_path")
        if not rel:
            raise SetupError(f"client {client_id!r} does not support project-scoped config")
        path = Path(project_dir).expanduser().resolve() / rel
        root_key = spec.get("project_root_key", spec["root_key"])
        include_type = bool(spec.get("project_include_type_stdio", spec.get("include_type_stdio", False)))
        return path, root_key, include_type
    raw_path = spec.get(f"config_path_{platform_key}")
    if not raw_path:
        raise SetupError(f"client {client_id!r} has no config path for platform {platform_key!r}")
    path = _expand_user(raw_path, user_home=user_home)
    return path, spec["root_key"], bool(spec.get("include_type_stdio", False))


def _read_json_if_exists(path):
    if not path.is_file():
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise SetupError(f"cannot parse existing config {path}: {error}") from error
    if not isinstance(data, dict):
        raise SetupError(f"existing config {path} must be a JSON object")
    return data


def _backup_file(path, suffix):
    if not path.is_file():
        return None
    backup = Path(f"{path}{suffix}")
    if backup.exists():
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        backup = Path(f"{path}.{stamp}{suffix}")
    shutil.copy2(path, backup)
    return str(backup)


def _atomic_write_json(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(prefix=".gonlith-cfg-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def build_server_entry(
    *,
    include_type_stdio=False,
    space=None,
    data_home=None,
    executable_override=None,
):
    command, args = resolve_gonlith_command(executable_override=executable_override)
    entry = {}
    if include_type_stdio:
        entry["type"] = "stdio"
    entry["command"] = command
    entry["args"] = args
    env = {}
    if space:
        env[SPACE_ENV] = space
    if data_home:
        env[HOME_ENV] = str(Path(data_home).expanduser().resolve())
    if env:
        entry["env"] = env
    return entry


def detect_clients(settings, *, platform_name=None, user_home=None, project_dir=None):
    catalog = load_clients_catalog()
    pkey = _platform_key(platform_name)
    server_key = settings["setup"]["server_key"]
    results = []
    for client_id, spec in catalog["clients"].items():
        detected = False
        for binary in spec.get("detect_bins", []):
            if shutil.which(binary):
                detected = True
                break
        if not detected:
            for raw_dir in spec.get(f"detect_dirs_{pkey}", []):
                if _expand_user(raw_dir, user_home=user_home).exists():
                    detected = True
                    break
        if project_dir is not None and spec.get("project_config_path"):
            cfg_path, root_key, _ = _target_config(
                client_id, spec, platform_key=pkey, user_home=user_home, project_dir=project_dir
            )
        else:
            cfg_path, root_key, _ = _target_config(client_id, spec, platform_key=pkey, user_home=user_home)
        connected = False
        config_error = None
        if cfg_path.is_file():
            detected = True
            try:
                data = _read_json_if_exists(cfg_path)
                servers = data.get(root_key, {})
                connected = isinstance(servers, dict) and server_key in servers
            except SetupError as error:
                config_error = str(error)
        results.append(
            {
                "id": client_id,
                "display_name": spec["display_name"],
                "locality": spec["locality"],
                "scope": spec["scope"],
                "detected": detected,
                "connected": connected,
                "config_path": str(cfg_path),
                "root_key": root_key,
                "supports_apps": bool(spec.get("supports_apps", False)),
                "supports_prompts": bool(spec.get("supports_prompts", False)),
                "supports_structured": bool(spec.get("supports_structured", False)),
                "source_url": spec["source_url"],
                "verified_date": catalog["verified_date"],
                "config_error": config_error,
            }
        )
    return results


def connect_client(
    client_id,
    settings,
    *,
    platform_name=None,
    user_home=None,
    project_dir=None,
    space=None,
    data_home=None,
    executable_override=None,
    dry_run=False,
):
    catalog = load_clients_catalog()
    spec = catalog["clients"].get(client_id)
    if spec is None:
        known = ", ".join(sorted(catalog["clients"]))
        raise SetupError(f"unknown client {client_id!r}; expected one of: {known}")
    pkey = _platform_key(platform_name)
    cfg_path, root_key, include_type = _target_config(
        client_id, spec, platform_key=pkey, user_home=user_home, project_dir=project_dir
    )
    effective_space = space
    if effective_space is None and project_dir is not None:
        effective_space = Path(project_dir).expanduser().resolve().name
    server_key = settings["setup"]["server_key"]
    entry = build_server_entry(
        include_type_stdio=include_type,
        space=effective_space,
        data_home=data_home,
        executable_override=executable_override,
    )
    existing = _read_json_if_exists(cfg_path)
    servers = existing.get(root_key)
    if servers is None:
        servers = {}
    if not isinstance(servers, dict):
        raise SetupError(f"{cfg_path} key {root_key!r} is not a JSON object")
    updated = dict(existing)
    updated[root_key] = {**servers, server_key: entry}
    backup_path = None
    if not dry_run:
        backup_path = _backup_file(cfg_path, settings["setup"]["backup_suffix"])
        _atomic_write_json(cfg_path, updated)
    return {
        "client": client_id,
        "display_name": spec["display_name"],
        "config_path": str(cfg_path),
        "root_key": root_key,
        "server_key": server_key,
        "entry": entry,
        "snippet": {root_key: {server_key: entry}},
        "backup_path": backup_path,
        "dry_run": dry_run,
        "connected": not dry_run,
    }


def disconnect_client(
    client_id,
    settings,
    *,
    platform_name=None,
    user_home=None,
    project_dir=None,
    dry_run=False,
):
    catalog = load_clients_catalog()
    spec = catalog["clients"].get(client_id)
    if spec is None:
        known = ", ".join(sorted(catalog["clients"]))
        raise SetupError(f"unknown client {client_id!r}; expected one of: {known}")
    pkey = _platform_key(platform_name)
    cfg_path, root_key, _ = _target_config(
        client_id, spec, platform_key=pkey, user_home=user_home, project_dir=project_dir
    )
    server_key = settings["setup"]["server_key"]
    if not cfg_path.is_file():
        return {"client": client_id, "config_path": str(cfg_path), "removed": False, "backup_path": None}
    existing = _read_json_if_exists(cfg_path)
    servers = existing.get(root_key)
    if not isinstance(servers, dict) or server_key not in servers:
        return {"client": client_id, "config_path": str(cfg_path), "removed": False, "backup_path": None}
    updated_servers = {k: v for k, v in servers.items() if k != server_key}
    updated = {**existing, root_key: updated_servers}
    backup_path = None
    if not dry_run:
        backup_path = _backup_file(cfg_path, settings["setup"]["backup_suffix"])
        _atomic_write_json(cfg_path, updated)
    return {"client": client_id, "config_path": str(cfg_path), "removed": True, "backup_path": backup_path}


def probe_stdio_server(home, *, executable_override=None):
    command, args = resolve_gonlith_command(executable_override=executable_override)
    env = {**os.environ, HOME_ENV: str(Path(home).expanduser().resolve())}
    started = time.perf_counter()

    async def run():
        params = StdioServerParameters(command=command, args=args, env=env)
        async with Client(params) as client:
            listed = await client.list_tools()
            status_res = await client.read_resource("gonlith://status")
            status_data = json.loads(status_res.contents[0].text)
            return [tool.name for tool in listed.tools], status_data

    tools, status_data = anyio.run(run)
    elapsed_ms = round((time.perf_counter() - started) * 1000, 1)
    return {
        "ok": True,
        "command": [command, *args],
        "startup_and_probe_ms": elapsed_ms,
        "tool_count": len(tools),
        "integrity_ok": bool(status_data.get("integrity_ok")),
    }


def run_doctor(home, settings, *, live=True, user_home=None, executable_override=None):
    home_path = Path(home).expanduser()
    command, args = resolve_gonlith_command(executable_override=executable_override)
    checks = []
    checks.append({"name": "executable", "ok": Path(command).is_file(), "detail": " ".join([command, *args])})
    sync_warn = sync_folder_warning(home_path, settings["storage"]["sync_folder_markers"])
    checks.append(
        {
            "name": "data_home",
            "ok": sync_warn is None,
            "detail": str(home_path),
            "warning": sync_warn,
        }
    )
    db_path = home_path / settings["storage"]["database_file"]
    if db_path.is_file():
        store = Store.open(home_path, settings)
        try:
            state = verify_with_checkpoint(replay(store), home_path / settings["storage"]["checkpoint_file"])
        finally:
            store.close()
        checks.append(
            {
                "name": "store_integrity",
                "ok": state.ok,
                "detail": f"entries={state.size}, memories={len(state.memories)}, problems={len(state.problems)}",
            }
        )
    else:
        checks.append({"name": "store_integrity", "ok": True, "detail": "not initialized yet (auto-creates on first run)"})

    probe = None
    if live:
        try:
            probe = probe_stdio_server(home_path, executable_override=executable_override)
            checks.append(
                {
                    "name": "mcp_stdio_probe",
                    "ok": probe["ok"] and probe["integrity_ok"],
                    "detail": f"{probe['tool_count']} tools, {probe['startup_and_probe_ms']} ms",
                }
            )
        except Exception as error:
            checks.append({"name": "mcp_stdio_probe", "ok": False, "detail": str(error)})

    clients = detect_clients(settings, user_home=user_home)
    overall_ok = all(check["ok"] for check in checks)
    return {
        "ok": overall_ok,
        "checks": checks,
        "clients": clients,
        "probe": probe,
    }
