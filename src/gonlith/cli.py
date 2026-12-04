# gonlith 명령줄: MCP 서버 실행(serve), 데이터 폴더 초기화(init), 로그 전체 재검증(verify) (docs/design.md §12.2, §13)
import json
import os
import sys
import threading
import uuid
import webbrowser

import typer

from gonlith.config import SPACE_ENV, data_home, load_settings
from gonlith.store import Store, StoreError, sync_folder_warning
from gonlith.verify import replay, verify_with_checkpoint

app = typer.Typer(add_completion=False)


def _open_store():
    home = data_home()
    return Store.open(home, load_settings(home))


def _run_ui(port: int | None, no_browser: bool):
    import uvicorn

    from gonlith.web import create_web_app

    home = data_home()
    settings = load_settings(home)
    host = settings["web"]["host"]
    actual_port = port if port is not None else int(settings["web"]["port"])
    web_app = create_web_app(home, settings, default_space=os.environ.get(SPACE_ENV), host=host, port=actual_port)
    typer.echo(f"Gonlith UI: {web_app.state.launch_url}")
    if not no_browser:
        threading.Timer(0.4, webbrowser.open, args=[web_app.state.launch_url]).start()
    uvicorn.run(web_app, host=host, port=actual_port, log_level="warning")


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
def serve():
    """Run the MCP server over stdio (used by MCP clients)."""
    from gonlith.server import build_server
    from gonlith.service import MemoryService

    home = data_home()
    settings = load_settings(home)
    service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=os.environ.get(SPACE_ENV))
    try:
        build_server(service, settings).run("stdio")
    finally:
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
