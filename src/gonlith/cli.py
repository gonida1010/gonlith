# gonlith 명령줄: MCP 서버 실행(serve), 데이터 폴더 초기화(init), 로그 전체 재검증(verify) (docs/design.md §12.2, §13)
import errno
import json
import os
import socket
import sys
import threading
import uuid
import webbrowser

import typer

from gonlith.config import SPACE_ENV, data_home, load_settings
from gonlith.store import Store, StoreError, sync_folder_warning
from gonlith.verify import replay, verify_with_checkpoint

app = typer.Typer(add_completion=False)
watch_app = typer.Typer(help="Manage watched folders and run background sync.", add_completion=False)
app.add_typer(watch_app, name="watch")
semantic_app = typer.Typer(help="Turn search by meaning on or off (local model, optional).", add_completion=False)
app.add_typer(semantic_app, name="semantic")


def _open_store():
    home = data_home()
    return Store.open(home, load_settings(home))


def _listen(host, port, probe_seconds):
    with socket.socket() as probe:
        probe.settimeout(probe_seconds)
        if probe.connect_ex((host, port)) == 0:
            raise OSError(errno.EADDRINUSE, os.strerror(errno.EADDRINUSE))
    return socket.create_server((host, port))


def _open_listener(web, requested):
    host, probe_seconds = web["host"], float(web["port_probe_seconds"])
    port = int(web["port"]) if requested is None else requested
    try:
        return _listen(host, port, probe_seconds)
    except OSError as error:
        if requested is not None:
            typer.echo(f"error: port {port} cannot be used ({error.strerror}). Leave out --port to use any free port.", err=True)
            raise typer.Exit(1) from error
    listener = socket.create_server((host, 0))
    typer.echo(f"Port {port} is used by another program, so Gonlith opened on port {listener.getsockname()[1]}.")
    return listener


def _run_ui(port: int | None, no_browser: bool):
    import uvicorn

    from gonlith.web import create_web_app

    home = data_home()
    settings = load_settings(home)
    host = settings["web"]["host"]
    listener = _open_listener(settings["web"], port)
    actual_port = listener.getsockname()[1]
    web_app = create_web_app(home, settings, default_space=os.environ.get(SPACE_ENV), host=host, port=actual_port)
    typer.echo(f"Gonlith UI: {web_app.state.launch_url}")
    if not no_browser:
        threading.Timer(0.4, webbrowser.open, args=[web_app.state.launch_url]).start()
    server = uvicorn.Server(uvicorn.Config(web_app, log_level="warning"))
    try:
        server.run(sockets=[listener])
    except KeyboardInterrupt:
        pass
    if not server.started:
        raise typer.Exit(1)


@app.callback(invoke_without_command=True)
def main(
    ctx: typer.Context,
    port: int | None = typer.Option(None, "--port", help="Port for the local management UI."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not automatically open the browser."),
):
    """Open the local Gonlith management UI (127.0.0.1 only)."""
    if ctx.invoked_subcommand is None:
        _run_ui(port, no_browser)


@app.command()
def ui(
    port: int | None = typer.Option(None, "--port", help="Port for the local management UI."),
    no_browser: bool = typer.Option(False, "--no-browser", help="Do not automatically open the browser."),
):
    """Open the local Gonlith management UI."""
    _run_ui(port, no_browser)


@app.command()
def add(
    source: str = typer.Argument(..., help="File path (md, txt, pdf, docx, html, srt, vtt, json, audio) or http/https URL."),
    space: str | None = typer.Option(None, "--space", help="Target space."),
    tag: list[str] = typer.Option([], "--tag", help="Tag to attach (repeatable)."),
    ocr: bool = typer.Option(False, "--ocr", help="Use docling OCR converter for scanned PDFs."),
    keep_audio: bool = typer.Option(False, "--keep-audio", help="Keep original audio file copy in blobs (default off)."),
    as_json: bool = typer.Option(False, "--json", help="Print result as JSON."),
):
    """Ingest a file, transcript, chat export, audio file, or web URL into the knowledge store."""
    from gonlith.ingest import is_audio_source
    from gonlith.service import MemoryService, ServiceError

    home = data_home()
    settings = load_settings(home)
    if is_audio_source(source) and not as_json:
        typer.echo(f"notice: {settings['voice']['consent_notice']}")
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        outcome = service.ingest(
            source,
            space=space,
            tags=tag,
            client="cli",
            writer="human",
            use_ocr=ocr,
            keep_audio=True if keep_audio else None,
        )
    except ServiceError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        service.close()
    if as_json:
        json.dump(outcome, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        verb = "already ingested" if outcome["duplicate"] else "ingested"
        typer.echo(f"{verb} document #{outcome['id']}: {outcome['title']} ({outcome['chunks']} chunks)")
        if outcome.get("needs_ocr"):
            typer.echo("  hint: low text density detected (scanned PDF?); retry with `gonlith add --ocr`")


@app.command()
def search(
    query: str,
    space: str | None = typer.Option(None, "--space", help="Space to search in addition to personal."),
    as_of: str | None = typer.Option(None, "--as-of", help="Filter by valid time (YYYY-MM-DD or UTC timestamp)."),
    limit: int | None = typer.Option(None, "--limit", help="Maximum number of results."),
    as_json: bool = typer.Option(False, "--json", help="Print results as JSON."),
):
    """Search stored memories."""
    from gonlith.service import MemoryService, ServiceError

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        spaces = [space, service.personal_space] if space else None
        found = service.search(query, spaces=spaces, limit=limit or settings["search"]["default_limit"], as_of=as_of)
    except ServiceError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        service.close()
    if as_json:
        json.dump(found, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        for item in found["results"]:
            typer.echo(f"#{item['id']} [{item['category']} · {item['space']}] {item['content']}")


@app.command()
def undo(
    position: int = typer.Argument(..., help="Log event position to undo."),
    as_json: bool = typer.Option(False, "--json", help="Print the result as JSON."),
):
    """Undo a previous change by appending an inverse log entry."""
    from gonlith.service import MemoryService, ServiceError

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        outcome = service.undo(position, client="cli", writer="human")
    except ServiceError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        service.close()
    if as_json:
        json.dump(outcome, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        typer.echo(f"undone #{position} via {outcome['action']} (event #{outcome['event_position']})")


@app.command()
def setup(
    client: str | None = typer.Option(None, "--client", help="Client id to connect (e.g. claude_desktop, claude_code, antigravity, cursor, vscode, gemini_cli, lm_studio)."),
    all_detected: bool = typer.Option(False, "--all-detected", help="Connect all detected clients."),
    project: str | None = typer.Option(None, "--project", help="Project directory for project-scoped MCP config."),
    space: str | None = typer.Option(None, "--space", help="Explicit GONLITH_SPACE value to include in config."),
    snippet: bool = typer.Option(False, "--snippet", "--dry-run", help="Print config snippet without modifying files."),
    disconnect: bool = typer.Option(False, "--disconnect", help="Remove Gonlith from the specified client config."),
    as_json: bool = typer.Option(False, "--json", help="Print output as JSON."),
):
    """Detect MCP clients and connect Gonlith with automatic backup."""
    from gonlith.setup import SetupError, connect_client, detect_clients, disconnect_client

    home = data_home()
    settings = load_settings(home)
    if client is None and not all_detected:
        detected = detect_clients(settings, project_dir=project)
        if as_json:
            json.dump({"clients": detected}, sys.stdout, ensure_ascii=False, indent=2)
            sys.stdout.write("\n")
        else:
            width = max(len(item["display_name"]) for item in detected)
            for item in detected:
                state = "connected" if item["connected"] else ("detected" if item["detected"] else "not found")
                typer.echo(f"{item['id']:<15} {item['display_name']:<{width}} [{state}]  {item['config_path']}")
        return

    targets = [client] if client else [item["id"] for item in detect_clients(settings, project_dir=project) if item["detected"]]
    outcomes = []
    try:
        for cid in targets:
            if disconnect:
                outcomes.append(disconnect_client(cid, settings, project_dir=project, dry_run=snippet))
            else:
                outcomes.append(
                    connect_client(cid, settings, project_dir=project, space=space, dry_run=snippet)
                )
    except SetupError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error

    if as_json or snippet:
        payload = outcomes[0] if len(outcomes) == 1 else {"results": outcomes}
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        for item in outcomes:
            if disconnect:
                verb = "disconnected" if item["removed"] else "already disconnected"
            else:
                verb = "connected"
            typer.echo(f"{item['client']}: {verb} ({item['config_path']})")
            if item.get("backup_path"):
                typer.echo(f"  backup: {item['backup_path']}")


@app.command()
def doctor(
    live: bool = typer.Option(True, "--live/--no-live", help="Run a live stdio MCP server handshake probe."),
    as_json: bool = typer.Option(False, "--json", help="Print diagnostics as JSON."),
):
    """Check Gonlith executable, storage integrity, MCP stdio probe, and client connections."""
    from gonlith.setup import run_doctor

    home = data_home()
    settings = load_settings(home)
    report = run_doctor(home, settings, live=live)
    if as_json:
        json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        typer.echo("OK" if report["ok"] else "ISSUES FOUND")
        for check in report["checks"]:
            mark = "OK" if check["ok"] else "FAIL"
            typer.echo(f"  [{mark}] {check['name']}: {check['detail']}")
            if check.get("warning"):
                typer.echo(f"         warning: {check['warning']}")
        connected = [c["display_name"] for c in report["clients"] if c["connected"]]
        detected = [c["display_name"] for c in report["clients"] if c["detected"]]
        typer.echo(f"  clients detected: {', '.join(detected) if detected else 'none'}")
        typer.echo(f"  clients connected: {', '.join(connected) if connected else 'none'}")
    raise typer.Exit(0 if report["ok"] else 1)


@app.command()
def backup(as_json: bool = typer.Option(False, "--json", help="Print backup result as JSON.")):
    """Create a verified online VACUUM INTO snapshot backup and rotate old backups."""
    from gonlith.service import MemoryService
    from gonlith.watch import WatchError, create_backup

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        outcome = create_backup(home, service.store.connection, settings)
    except WatchError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        service.close()
    if as_json:
        json.dump(outcome, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        typer.echo(f"backup created: {outcome['path']} ({outcome['size_bytes']} bytes, {outcome['entries']} entries)")


@watch_app.command("add")
def watch_add(
    folder: str = typer.Argument(..., help="Directory path to watch and sync."),
    space: str | None = typer.Option(None, "--space", help="Target space for synced documents."),
    no_sync: bool = typer.Option(False, "--no-sync", help="Register without running the initial sync."),
    as_json: bool = typer.Option(False, "--json", help="Print result as JSON."),
):
    """Register a folder to watch, showing file count and estimated time."""
    from gonlith.service import MemoryService
    from gonlith.watch import WatchError, WatchManager

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        manager = WatchManager(service)
        registered = manager.add_folder(folder, space=space)
        sync_result = None if no_sync else manager.sync_folder(registered["id"])
    except WatchError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        service.close()
    payload = {"folder": registered, "sync": sync_result}
    if as_json:
        json.dump(payload, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        typer.echo(
            f"watching #{registered['id']} {registered['path']} ({registered['file_count']} files, est. {registered['estimated_ms']} ms)"
        )
        if sync_result:
            typer.echo(
                f"  synced: added={sync_result['added']} updated={sync_result['updated']} deleted={sync_result['deleted']}"
            )


@watch_app.command("list")
def watch_list(as_json: bool = typer.Option(False, "--json", help="Print watched folders as JSON.")):
    """List registered watch folders."""
    from gonlith.service import MemoryService
    from gonlith.watch import WatchManager

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        folders = WatchManager(service).list_folders()
    finally:
        service.close()
    if as_json:
        json.dump({"folders": folders}, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        for f in folders:
            typer.echo(f"#{f['id']} [{f['space']}] {f['path']} ({f['tracked_files']} tracked)")


@watch_app.command("sync")
def watch_sync(as_json: bool = typer.Option(False, "--json", help="Print sync results as JSON.")):
    """Fully sync every watched folder now (safe while the background worker is running)."""
    from gonlith.service import MemoryService
    from gonlith.watch import WatchManager

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        result = {"folders": WatchManager(service).sync_all()}
    finally:
        service.close()
    if as_json:
        json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        for folder in result["folders"]:
            if "error" in folder:
                typer.echo(f"#{folder['folder_id']} skipped: {folder['error']}")
            elif folder["in_progress"]:
                typer.echo(f"#{folder['folder_id']} is already being synced by another Gonlith process")
            else:
                typer.echo(
                    f"#{folder['folder_id']} added={folder['added']} updated={folder['updated']} "
                    f"deleted={folder['deleted']} errors={len(folder['errors'])}"
                )


@watch_app.command("remove")
def watch_remove(folder_id: int = typer.Argument(..., help="Watch folder id to unregister.")):
    """Unregister a watched folder."""
    from gonlith.service import MemoryService
    from gonlith.watch import WatchManager

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        removed = WatchManager(service).remove_folder(folder_id)
    finally:
        service.close()
    if not removed:
        typer.echo(f"error: watch folder {folder_id} not found", err=True)
        raise typer.Exit(1)
    typer.echo(f"removed watch folder #{folder_id}")


@watch_app.command("run")
def watch_run():
    """Run the background worker in the foreground, without an MCP client or the management UI."""
    from gonlith.watch import BackgroundWorker

    home = data_home()
    BackgroundWorker(home, load_settings(home), default_space=os.environ.get(SPACE_ENV)).run()


def _semantic_service():
    from gonlith.service import MemoryService

    home = data_home()
    return MemoryService(home, load_settings(home), session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))


@semantic_app.command("on")
def semantic_on():
    """Download the model once and index everything already stored."""
    from gonlith.semantic import SemanticError, download_bytes, install_model

    home = data_home()
    settings = load_settings(home)
    try:
        with typer.progressbar(length=download_bytes(settings), label="Downloading model") as bar:
            install_model(home, settings, lambda done, _total: bar.update(done - bar.pos))
    except SemanticError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    typer.echo("Indexing stored memories and documents...")
    service = _semantic_service()
    try:
        typer.echo(f"semantic search is on ({service.embed_pending()} text(s) indexed now)")
    finally:
        service.close()


@semantic_app.command("off")
def semantic_off():
    """Remove the model and its index. Memories and documents are not touched."""
    from gonlith.semantic import remove_model

    home = data_home()
    remove_model(home, load_settings(home))
    typer.echo("semantic search is off; keyword search is used")


@semantic_app.command("status")
def semantic_status(as_json: bool = typer.Option(False, "--json", help="Print status as JSON.")):
    """Show whether search by meaning is on and how much is indexed."""
    service = _semantic_service()
    try:
        status = service.semantic_status()
    finally:
        service.close()
    if as_json:
        json.dump(status, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        typer.echo(f"on: {status['indexed']}/{status['total']} text(s) indexed" if status["enabled"] else "off")


@app.command()
def serve():
    """Run the MCP server over stdio (used by MCP clients)."""
    from gonlith.server import build_server
    from gonlith.service import MemoryService
    from gonlith.watch import BackgroundWorker

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    worker = BackgroundWorker(home, settings) if settings["watch"]["background"] else None
    if worker is not None:
        worker.start()
    try:
        build_server(service, settings).run("stdio")
    finally:
        if worker is not None:
            worker.stop()
        service.close()


@app.command()
def init():
    """Create the log (normally done automatically on first run)."""
    store = _open_store()
    try:
        origin = store.initialize()
    except StoreError as error:
        typer.echo(f"error: {error}", err=True)
        raise typer.Exit(1) from error
    finally:
        store.close()
    typer.echo(f"initialized {origin}")


@app.command()
def verify(as_json: bool = typer.Option(False, "--json", help="Print the result as JSON.")):
    """Replay the whole log and report integrity problems."""
    home = data_home()
    settings = load_settings(home)
    store = Store.open(home, settings)
    try:
        state = verify_with_checkpoint(replay(store), home / settings["storage"]["checkpoint_file"])
    finally:
        store.close()
    sync_warning = sync_folder_warning(home, settings["storage"]["sync_folder_markers"])
    warnings = [sync_warning] if sync_warning else []
    result = {
        "ok": state.ok,
        "size": state.size,
        "memories": len(state.memories),
        "broken": sorted(p for p, m in state.memories.items() if m["integrity"] != "ok"),
        "first_bad_position": state.first_bad_position,
        "problems": [{"position": p.position, "reason": p.reason} for p in state.problems],
        "warnings": warnings,
        "checkpoint": state.checkpoint() if state.origin else None,
    }
    if as_json:
        json.dump(result, sys.stdout, ensure_ascii=False, indent=2)
        sys.stdout.write("\n")
    else:
        typer.echo("OK" if state.ok else "PROBLEMS FOUND")
        typer.echo(f"entries: {result['size']}  memories: {result['memories']}  broken: {len(result['broken'])}")
        for warning in warnings:
            typer.echo(f"  warning: {warning}")
        for problem in result["problems"]:
            typer.echo(f"  position {problem['position']}: {problem['reason']}")
        if result["checkpoint"]:
            typer.echo("checkpoint:")
            typer.echo(result["checkpoint"], nl=False)
    raise typer.Exit(0 if state.ok else 1)
