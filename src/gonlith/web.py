# 로컬호스트(127.0.0.1) 관리 화면 Starlette 앱과 MCP Apps 공용 정적 HTML 자산 로더 (docs/design.md §12.1)
from contextlib import asynccontextmanager
from importlib.resources import files
import json
import secrets
import sqlite3
import threading
from urllib.parse import urlparse
import uuid

from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse
from starlette.routing import Route

from gonlith.config import load_preferences, save_preferences
from gonlith.service import MemoryService, ServiceError
from gonlith.setup import SetupError, connect_client, detect_clients, disconnect_client, run_doctor
from gonlith.watch import BackgroundWorker, WatchError, WatchManager, create_backup, list_backups


def load_i18n():
    return json.loads(files("gonlith.ui").joinpath("i18n.json").read_text(encoding="utf-8"))


def render_ui_html(settings, preferences):
    template = files("gonlith.ui").joinpath("app.html").read_text(encoding="utf-8")
    i18n_json = json.dumps(load_i18n(), ensure_ascii=False)
    preferences_json = json.dumps(preferences)
    return template.replace("__GONLITH_I18N__", i18n_json).replace("__GONLITH_PREFERENCES__", preferences_json)


def _allowed_hosts(host, port, extra_hosts=()):
    hosts = {host, f"{host}:{port}", "localhost", f"localhost:{port}"}
    hosts.update(extra_hosts)
    return hosts


def _is_same_origin(origin_header, allowed_hosts):
    if not origin_header:
        return True
    parsed = urlparse(origin_header)
    if parsed.scheme not in ("http", "https"):
        return False
    return parsed.netloc in allowed_hosts


def create_web_app(home, settings, *, default_space=None, host=None, port=None, extra_allowed_hosts=(), user_home=None):
    web_settings = settings["web"]
    bound_host = host or web_settings["host"]
    bound_port = port if port is not None else web_settings["port"]
    cookie_name = f"{web_settings['cookie_name']}_{bound_port}"
    token_bytes = int(web_settings["token_bytes"])
    allowed_hosts = _allowed_hosts(bound_host, bound_port, extra_allowed_hosts)
    launch_token = secrets.token_urlsafe(token_bytes)
    token_state = {"launch": launch_token, "sessions": set()}
    holder = {}
    facts_run = {"running": False, "document": None, "done": 0, "total": 0, "found": 0, "failed": 0, "error": None}
    semantic_install = {"running": False, "done": 0, "total": 0, "error": None}

    @asynccontextmanager
    async def lifespan(_app):
        service = MemoryService(home, settings, session=uuid.uuid4().hex, default_space=default_space)
        holder["service"] = service
        worker = BackgroundWorker(home, settings, default_space=default_space) if settings["watch"]["background"] else None
        if worker is not None:
            worker.start()
        try:
            yield
        finally:
            if worker is not None:
                worker.stop()
            service.close()
            holder.clear()

    def _service():
        return holder["service"]

    class LocalSecurityMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            req_host = request.headers.get("host", "")
            if req_host not in allowed_hosts:
                return JSONResponse({"error": "invalid host"}, status_code=403)
            if request.method in ("POST", "PUT", "PATCH", "DELETE"):
                origin = request.headers.get("origin")
                if not _is_same_origin(origin, allowed_hosts):
                    return JSONResponse({"error": "cross-origin request blocked"}, status_code=403)
            return await call_next(request)

    def _is_authenticated(request):
        session_cookie = request.cookies.get(cookie_name)
        return bool(session_cookie and any(secrets.compare_digest(session_cookie, s) for s in token_state["sessions"]))

    def _require_auth(request):
        if not _is_authenticated(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return None

    async def auth_exchange(request):
        provided = request.query_params.get("token", "")
        current = token_state["launch"]
        if not current or not secrets.compare_digest(provided, current):
            return JSONResponse({"error": "invalid or already used launch token"}, status_code=403)
        token_state["launch"] = None
        session_id = secrets.token_urlsafe(token_bytes)
        token_state["sessions"].add(session_id)
        response = RedirectResponse(url="/", status_code=303)
        response.set_cookie(cookie_name, session_id, httponly=True, samesite="strict", path="/")
        return response

    async def index_page(request):
        if not _is_authenticated(request):
            return HTMLResponse("Authentication required. Open the launch URL printed by `gonlith`.", status_code=401)
        return HTMLResponse(render_ui_html(settings, load_preferences(home, settings)))

    async def api_status(request):
        denied = _require_auth(request)
        if denied:
            return denied
        return JSONResponse(_service().status())

    async def api_about_me(request):
        denied = _require_auth(request)
        if denied:
            return denied
        return JSONResponse(_service().about_me())

    async def api_list_memories(request):
        denied = _require_auth(request)
        if denied:
            return denied
        params = request.query_params
        try:
            data = _service().list_memories(
                space=params.get("space") or None,
                category=params.get("category") or None,
                status=params.get("status") or "active",
                origin=params.get("origin") or None,
                query=params.get("query") or None,
            )
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(data)

    async def api_create_memory(request):
        denied = _require_auth(request)
        if denied:
            return denied
        body = await request.json()
        try:
            outcome = _service().remember(
                body.get("content", ""),
                category=body.get("category") or settings["memory"]["default_category"],
                space=body.get("space") or None,
                tags=body.get("tags") or [],
                valid_from=body.get("valid_from") or None,
                valid_to=body.get("valid_to") or None,
                source="user_typed",
                client="web-ui",
                writer="human",
            )
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome, status_code=201)

    async def api_get_memory(request):
        denied = _require_auth(request)
        if denied:
            return denied
        memory_id = int(request.path_params["memory_id"])
        try:
            return JSONResponse(_service().get_memory(memory_id))
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=404)

    async def api_revise_memory(request):
        denied = _require_auth(request)
        if denied:
            return denied
        memory_id = int(request.path_params["memory_id"])
        body = await request.json()
        kwargs = {}
        for key in ("content", "category", "space", "tags", "valid_from", "valid_to", "pinned", "reason"):
            if key in body:
                kwargs[key] = body[key]
        try:
            outcome = _service().revise(memory_id, client="web-ui", writer="human", **kwargs)
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_archive_memory(request):
        denied = _require_auth(request)
        if denied:
            return denied
        memory_id = int(request.path_params["memory_id"])
        body = await request.json() if await request.body() else {}
        try:
            outcome = _service().forget(memory_id, client="web-ui", writer="human", reason=body.get("reason"))
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_restore_memory(request):
        denied = _require_auth(request)
        if denied:
            return denied
        memory_id = int(request.path_params["memory_id"])
        body = await request.json() if await request.body() else {}
        try:
            outcome = _service().restore(memory_id, client="web-ui", writer="human", reason=body.get("reason"))
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_revert_memory(request):
        denied = _require_auth(request)
        if denied:
            return denied
        memory_id = int(request.path_params["memory_id"])
        body = await request.json()
        try:
            version_position = int(body["version_position"])
            outcome = _service().revert_to_version(memory_id, version_position, client="web-ui", writer="human")
        except (KeyError, ValueError, ServiceError) as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_history(request):
        denied = _require_auth(request)
        if denied:
            return denied
        return JSONResponse(_service().history())

    async def api_undo(request):
        denied = _require_auth(request)
        if denied:
            return denied
        position = int(request.path_params["position"])
        try:
            outcome = _service().undo(position, client="web-ui", writer="human")
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_clients(request):
        denied = _require_auth(request)
        if denied:
            return denied
        return JSONResponse({"clients": detect_clients(settings, user_home=user_home), "status": _service().status()})

    async def api_client_connect(request):
        denied = _require_auth(request)
        if denied:
            return denied
        client_id = request.path_params["client_id"]
        try:
            outcome = connect_client(client_id, settings, user_home=user_home)
        except SetupError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_client_disconnect(request):
        denied = _require_auth(request)
        if denied:
            return denied
        client_id = request.path_params["client_id"]
        try:
            outcome = disconnect_client(client_id, settings, user_home=user_home)
        except SetupError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome)

    async def api_doctor(request):
        denied = _require_auth(request)
        if denied:
            return denied
        live = request.query_params.get("live", "0") == "1"
        return JSONResponse(run_doctor(home, settings, live=live, user_home=user_home))

    async def api_insights(request):
        denied = _require_auth(request)
        if denied:
            return denied
        return JSONResponse(_service().insights())

    async def _service_action(request, action, status_code=200):
        denied = _require_auth(request)
        if denied:
            return denied
        try:
            return JSONResponse(await action(), status_code=status_code)
        except KeyError as error:
            return JSONResponse({"error": f"missing field {error}"}, status_code=400)
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)

    async def api_related_insights(request):
        async def action():
            return _service().related_insights(request.query_params.get("topic", ""))

        return await _service_action(request, action)

    async def api_start_insights(request):
        async def action():
            body = await request.json()
            return _service().start_from_insights(body["topic"], body["ids"], space=body["space"], locale=body.get("locale"), client="web-ui")

        return await _service_action(request, action, 201)

    async def api_merge(request):
        async def action():
            body = await request.json()
            return _service().merge(
                body["ids"], body["content"], space=body.get("space") or None, tags=body.get("tags"), client="web-ui"
            )

        return await _service_action(request, action, 201)

    async def api_unmerge(request):
        async def action():
            return _service().unmerge(int(request.path_params["memory_id"]), client="web-ui")

        return await _service_action(request, action)

    async def api_suggestions(request):
        async def action():
            return _service().suggestions()

        return await _service_action(request, action)

    async def api_keep_suggestion(request):
        async def action():
            return _service().keep_suggestion((await request.json())["key"])

        return await _service_action(request, action)

    async def api_get_document(request):
        async def action():
            return _service().get_document(int(request.path_params["document_id"]))

        return await _service_action(request, action)

    async def api_list_documents(request):
        denied = _require_auth(request)
        if denied:
            return denied
        params = request.query_params
        return JSONResponse(
            _service().list_documents(
                space=params.get("space") or None,
                status=params.get("status") or "active",
            )
        )

    async def api_upload_document(request):
        denied = _require_auth(request)
        if denied:
            return denied
        params = request.query_params
        filename = params.get("filename") or "upload.txt"
        space = params.get("space") or None
        use_ocr = params.get("use_ocr", "0") == "1"
        keep_audio = True if params.get("keep_audio", "0") == "1" else None
        raw_bytes = await request.body()
        try:
            outcome = _service().ingest_bytes(
                filename,
                raw_bytes,
                source_kind="upload",
                source_uri=filename,
                space=space,
                client="web-ui",
                writer="human",
                use_ocr=use_ocr,
                keep_audio=keep_audio,
            )
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome, status_code=201)

    async def api_ingest_url(request):
        denied = _require_auth(request)
        if denied:
            return denied
        body = await request.json()
        url = (body.get("url") or "").strip()
        try:
            outcome = _service().ingest_url(
                url,
                space=body.get("space") or None,
                tags=body.get("tags") or [],
                client="web-ui",
                writer="human",
            )
        except ServiceError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome, status_code=201)

    async def api_resolve_problem(request):
        denied = _require_auth(request)
        if denied:
            return denied
        problem_id = int(request.path_params["problem_id"])
        _service().problems_store.resolve(problem_id)
        return JSONResponse({"resolved": problem_id})

    async def api_list_watch_folders(request):
        denied = _require_auth(request)
        if denied:
            return denied
        mgr = WatchManager(_service())
        return JSONResponse({"folders": mgr.list_folders(), "backups": list_backups(home, settings)})

    async def api_add_watch_folder(request):
        denied = _require_auth(request)
        if denied:
            return denied
        body = await request.json()
        mgr = WatchManager(_service())
        try:
            reg = mgr.add_folder(body.get("path", ""), space=body.get("space") or None)
            sync_res = mgr.sync_folder(reg["id"])
        except WatchError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse({"folder": reg, "sync": sync_res}, status_code=201)

    async def api_sync_watch_folder(request):
        denied = _require_auth(request)
        if denied:
            return denied
        folder_id = int(request.path_params["folder_id"])
        try:
            res = WatchManager(_service()).sync_folder(folder_id)
        except WatchError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(res)

    async def api_remove_watch_folder(request):
        denied = _require_auth(request)
        if denied:
            return denied
        folder_id = int(request.path_params["folder_id"])
        removed = WatchManager(_service()).remove_folder(folder_id)
        return JSONResponse({"removed": removed})

    async def api_create_backup(request):
        denied = _require_auth(request)
        if denied:
            return denied
        try:
            outcome = create_backup(home, _service().store.connection, settings)
        except WatchError as error:
            return JSONResponse({"error": str(error)}, status_code=400)
        return JSONResponse(outcome, status_code=201)

    async def api_semantic(request):
        denied = _require_auth(request)
        if denied:
            return denied
        from gonlith.semantic import download_bytes

        return JSONResponse(
            {**_service().semantic_status(), "download_bytes": download_bytes(settings), "install": dict(semantic_install)}
        )

    async def api_enable_semantic(request):
        denied = _require_auth(request)
        if denied:
            return denied
        from gonlith.semantic import SemanticError, install_model

        def progress(done, total):
            semantic_install.update(done=done, total=total)

        def run():
            try:
                install_model(home, settings, progress)
                semantic_install.update(running=False)
            except SemanticError as error:
                semantic_install.update(running=False, error=str(error))

        if not semantic_install["running"]:
            semantic_install.update(running=True, done=0, total=0, error=None)
            threading.Thread(target=run, name="gonlith-semantic-install", daemon=True).start()
        return JSONResponse({"install": dict(semantic_install)}, status_code=202)

    async def api_disable_semantic(request):
        denied = _require_auth(request)
        if denied:
            return denied
        from gonlith.semantic import remove_model

        if semantic_install["running"]:
            return JSONResponse({"error": "the model is still being installed"}, status_code=409)
        _service().close_semantic()
        remove_model(home, settings)
        return JSONResponse(_service().semantic_status())

    async def api_preferences(request):
        async def action():
            try:
                return save_preferences(home, settings, await request.json())
            except ValueError as error:
                raise ServiceError(str(error)) from error

        return await _service_action(request, action)

    async def api_facts(request):
        denied = _require_auth(request)
        if denied:
            return denied
        from gonlith.facts import installed_models

        models = await run_in_threadpool(installed_models, settings) if "models" in request.query_params else None
        return JSONResponse({"run": dict(facts_run), "models": models})

    async def api_extract_facts(request):
        async def action():
            from gonlith.facts import FactsError, extract_facts

            document_id = int(request.path_params["document_id"])
            model = (await request.json())["model"]
            if not isinstance(model, str) or not model:
                raise ServiceError("choose a model")
            document = _service().conversation(document_id)
            if facts_run["running"]:
                raise ServiceError("another conversation is being read; try again when it is done")

            def progress(done, total):
                facts_run.update(done=done, total=total)

            def run():
                try:
                    facts_run.update(extract_facts(home, settings, document_id, document["content"], model, progress=progress))
                except (FactsError, sqlite3.Error) as error:
                    facts_run.update(error=str(error))
                finally:
                    facts_run.update(running=False)

            facts_run.update(running=True, document=document_id, done=0, total=0, found=0, failed=0, error=None)
            threading.Thread(target=run, name="gonlith-facts", daemon=True).start()
            return {"run": dict(facts_run)}

        return await _service_action(request, action, 202)

    async def api_resolve_facts(request):
        async def action():
            chosen = (await request.json())["ids"]
            return _service().resolve_facts(int(request.path_params["document_id"]), chosen, client="web-ui")

        return await _service_action(request, action)

    routes = [
        Route("/api/preferences", api_preferences, methods=["PUT"]),
        Route("/api/facts", api_facts, methods=["GET"]),
        Route("/api/documents/{document_id:int}/facts", api_extract_facts, methods=["POST"]),
        Route("/api/documents/{document_id:int}/facts/resolve", api_resolve_facts, methods=["POST"]),
        Route("/auth", auth_exchange, methods=["GET"]),
        Route("/", index_page, methods=["GET"]),
        Route("/api/status", api_status, methods=["GET"]),
        Route("/api/about-me", api_about_me, methods=["GET"]),
        Route("/api/memories", api_list_memories, methods=["GET"]),
        Route("/api/memories", api_create_memory, methods=["POST"]),
        Route("/api/memories/{memory_id:int}", api_get_memory, methods=["GET"]),
        Route("/api/memories/{memory_id:int}", api_revise_memory, methods=["PATCH"]),
        Route("/api/memories/{memory_id:int}/archive", api_archive_memory, methods=["POST"]),
        Route("/api/memories/{memory_id:int}/restore", api_restore_memory, methods=["POST"]),
        Route("/api/memories/{memory_id:int}/revert", api_revert_memory, methods=["POST"]),
        Route("/api/history", api_history, methods=["GET"]),
        Route("/api/history/{position:int}/undo", api_undo, methods=["POST"]),
        Route("/api/clients", api_clients, methods=["GET"]),
        Route("/api/clients/{client_id:str}/connect", api_client_connect, methods=["POST"]),
        Route("/api/clients/{client_id:str}/disconnect", api_client_disconnect, methods=["POST"]),
        Route("/api/doctor", api_doctor, methods=["GET"]),
        Route("/api/semantic", api_semantic, methods=["GET"]),
        Route("/api/semantic", api_enable_semantic, methods=["POST"]),
        Route("/api/semantic", api_disable_semantic, methods=["DELETE"]),
        Route("/api/insights", api_insights, methods=["GET"]),
        Route("/api/insights/related", api_related_insights, methods=["GET"]),
        Route("/api/insights/start", api_start_insights, methods=["POST"]),
        Route("/api/memories/merge", api_merge, methods=["POST"]),
        Route("/api/memories/{memory_id:int}/unmerge", api_unmerge, methods=["POST"]),
        Route("/api/suggestions", api_suggestions, methods=["GET"]),
        Route("/api/suggestions/keep", api_keep_suggestion, methods=["POST"]),
        Route("/api/documents", api_list_documents, methods=["GET"]),
        Route("/api/documents/{document_id:int}", api_get_document, methods=["GET"]),
        Route("/api/documents/upload", api_upload_document, methods=["POST"]),
        Route("/api/documents/url", api_ingest_url, methods=["POST"]),
        Route("/api/documents/problems/{problem_id:int}/resolve", api_resolve_problem, methods=["POST"]),
        Route("/api/watch-folders", api_list_watch_folders, methods=["GET"]),
        Route("/api/watch-folders", api_add_watch_folder, methods=["POST"]),
        Route("/api/watch-folders/{folder_id:int}/sync", api_sync_watch_folder, methods=["POST"]),
        Route("/api/watch-folders/{folder_id:int}", api_remove_watch_folder, methods=["DELETE"]),
        Route("/api/backups", api_create_backup, methods=["POST"]),
    ]
    app = Starlette(routes=routes, lifespan=lifespan)
    app.add_middleware(LocalSecurityMiddleware)
    app.state.launch_token = launch_token
    app.state.launch_url = f"http://{bound_host}:{bound_port}/auth?token={launch_token}"
    return app
