# MCP 서버: remember·search·forget 도구와 상태 리소스, 결과를 텍스트와 구조화 출력에 함께 담는다 (docs/design.md §11, §14.2)
import json
import secrets
from importlib.metadata import version
from typing import Literal

from mcp.server.apps import Apps, client_supports_apps
from mcp.server.mcpserver import Context, MCPServer
from mcp.types import CallToolResult, TextContent, ToolAnnotations

from gonlith.entries import SOURCES
from gonlith.service import ServiceError
from gonlith.web import render_ui_html


def _client_name(ctx):
    try:
        params = ctx.request_context.session.client_params
    except (AttributeError, ValueError):
        return None
    info = getattr(params, "client_info", None)
    return getattr(info, "name", None)


def _error(message):
    return CallToolResult(content=[TextContent(type="text", text=f"error: {message}")], is_error=True)


def _result(text, structured):
    return CallToolResult(content=[TextContent(type="text", text=text)], structured_content=structured)


def _render_memory(memory, text_settings, nonce):
    meta = " · ".join(
        str(part)
        for part in (
            f"#{memory['id']}",
            memory["category"],
            memory["space"],
            memory["client"] or "unknown client",
            memory["recorded_at"][:10],
            f"source: {memory['source']}",
        )
    )
    body = memory["content"]
    if memory["origin"] == "external":
        body = "\n".join(
            [text_settings["external_open"].format(nonce=nonce), body, text_settings["external_close"].format(nonce=nonce)]
        )
    return f"{meta}\n{body}"


def _public_fields(memory):
    keys = (
        "id",
        "content",
        "category",
        "space",
        "tags",
        "origin",
        "source",
        "client",
        "recorded_at",
        "valid_from",
        "valid_to",
        "pinned",
        "version",
        "score",
    )
    return {key: memory[key] for key in keys}


def _render_search_text(spaces, notices, blocks, omitted, text_settings):
    header = f"{len(blocks)} result(s) in spaces {spaces}"
    lines = [header, *notices]
    if omitted:
        lines.append(text_settings["omitted_notice"].format(count=omitted))
    return "\n\n".join(["\n".join(lines), *blocks])


def _render_profile(profile_data, text_settings, max_output_chars):
    nonce = secrets.token_hex(text_settings["nonce_bytes"])
    notices = list(profile_data["warnings"])
    all_items = [item for items in profile_data["categories"].values() for item in items]
    if any(item["origin"] == "external" for item in all_items):
        notices.append(text_settings["external_notice"])
    header = f"Profile for spaces {profile_data['spaces']} ({profile_data['total_active']} active)"
    sections = []
    omitted = 0
    for category in sorted(profile_data["categories"]):
        heading = f"## {category}"
        lines = [heading]
        for memory in profile_data["categories"][category]:
            line = f"- {_render_memory(memory, text_settings, nonce)}"
            candidate_sections = [*sections, "\n".join([*lines, line])]
            candidate_notices = [*notices]
            if omitted:
                candidate_notices.append(text_settings["omitted_notice"].format(count=omitted))
            candidate = "\n\n".join(["\n".join([header, *candidate_notices]), *candidate_sections])
            if len(candidate) > max_output_chars:
                omitted += 1
                continue
            lines.append(line)
        if len(lines) > 1:
            sections.append("\n".join(lines))
    if omitted:
        notices.append(text_settings["omitted_notice"].format(count=omitted))
    return "\n\n".join(["\n".join([header, *notices]), *sections])


def build_server(service, settings):
    server_settings, text_settings = settings["server"], settings["text"]
    search_settings, memory_settings = settings["search"], settings["memory"]
    prompt_settings, profile_settings = settings["prompts"], settings["profile"]
    app_uri = server_settings["ui_app_uri"]
    apps = Apps()
    apps.add_html_resource(
        app_uri,
        render_ui_html(settings),
        name="gonlith-manager",
        title=server_settings["ui_app_title"],
        description=server_settings["manage_description"],
        prefers_border=True,
    )

    @apps.tool(
        resource_uri=app_uri,
        visibility=["model", "app"],
        name="manage",
        description=server_settings["manage_description"],
        annotations=ToolAnnotations(
            title=server_settings["ui_app_title"],
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def manage(ctx: Context, space: str | None = None) -> CallToolResult:
        summary = service.status()
        supports_ui = client_supports_apps(ctx)
        payload = {"status": summary, "space": space or service.default_space, "apps_ui": supports_ui}
        if supports_ui:
            text = f"Opened Gonlith Manager ({summary['active']} active, {summary['archived']} in trash)."
        else:
            host, port = settings["web"]["host"], settings["web"]["port"]
            text = (
                f"Gonlith status: {summary['active']} active, {summary['archived']} in trash, "
                f"spaces={summary['spaces']}, integrity_ok={summary['integrity_ok']}.\n"
                f"Run `gonlith` to open the local management UI at http://{host}:{port}/."
            )
        return _result(text, payload)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_about_me",
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    )
    async def ui_about_me() -> CallToolResult:
        data = service.about_me()
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_list",
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    )
    async def ui_list(
        space: str | None = None,
        category: str | None = None,
        status: str = "active",
        origin: str | None = None,
        query: str | None = None,
    ) -> CallToolResult:
        try:
            data = service.list_memories(space=space, category=category, status=status, origin=origin, query=query)
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_get",
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    )
    async def ui_get(id: int) -> CallToolResult:
        try:
            data = service.get_memory(id)
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_create",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    )
    async def ui_create(
        content: str,
        ctx: Context,
        category: str | None = None,
        space: str | None = None,
        tags: list[str] | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
    ) -> CallToolResult:
        try:
            data = service.remember(
                content,
                category=category or memory_settings["default_category"],
                space=space,
                tags=tags or [],
                valid_from=valid_from,
                valid_to=valid_to,
                source="user_typed",
                client=_client_name(ctx) or "mcp-app",
                writer="human",
            )
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_revise",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    )
    async def ui_revise(
        id: int,
        ctx: Context,
        content: str | None = None,
        category: str | None = None,
        space: str | None = None,
        tags: list[str] | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        pinned: bool | None = None,
        reason: str | None = None,
    ) -> CallToolResult:
        kwargs = {}
        if content is not None:
            kwargs["content"] = content
        if category is not None:
            kwargs["category"] = category
        if space is not None:
            kwargs["space"] = space
        if tags is not None:
            kwargs["tags"] = tags
        if valid_from is not None:
            kwargs["valid_from"] = valid_from
        if valid_to is not None:
            kwargs["valid_to"] = valid_to
        if pinned is not None:
            kwargs["pinned"] = pinned
        if reason is not None:
            kwargs["reason"] = reason
        try:
            data = service.revise(id, client=_client_name(ctx) or "mcp-app", writer="human", **kwargs)
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_archive",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    )
    async def ui_archive(id: int, ctx: Context, reason: str | None = None) -> CallToolResult:
        try:
            data = service.forget(id, client=_client_name(ctx) or "mcp-app", writer="human", reason=reason)
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_restore",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    )
    async def ui_restore(id: int, ctx: Context, reason: str | None = None) -> CallToolResult:
        try:
            data = service.restore(id, client=_client_name(ctx) or "mcp-app", writer="human", reason=reason)
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_revert",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    )
    async def ui_revert(id: int, version_position: int, ctx: Context) -> CallToolResult:
        try:
            data = service.revert_to_version(id, version_position, client=_client_name(ctx) or "mcp-app", writer="human")
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_history",
        annotations=ToolAnnotations(read_only_hint=True, destructive_hint=False, idempotent_hint=True, open_world_hint=False),
    )
    async def ui_history() -> CallToolResult:
        data = service.history()
        return _result(json.dumps(data, ensure_ascii=False), data)

    @apps.tool(
        resource_uri=app_uri,
        visibility=["app"],
        name="ui_undo",
        annotations=ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False),
    )
    async def ui_undo(position: int, ctx: Context) -> CallToolResult:
        try:
            data = service.undo(position, client=_client_name(ctx) or "mcp-app", writer="human")
        except ServiceError as error:
            return _error(str(error))
        return _result(json.dumps(data, ensure_ascii=False), data)

    server = MCPServer(
        name=server_settings["name"],
        version=version("gonlith"),
        instructions=server_settings["instructions"],
        extensions=[apps],
    )

    Category = Literal[tuple(memory_settings["categories"])]
    Source = Literal[SOURCES]

    @server.tool(
        name="remember",
        description=server_settings["remember_description"],
        annotations=ToolAnnotations(
            title="Remember",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def remember(
        content: str,
        ctx: Context,
        category: Category | None = None,
        space: str | None = None,
        tags: list[str] | None = None,
        valid_from: str | None = None,
        valid_to: str | None = None,
        source: Source | None = None,
    ) -> CallToolResult:
        category = category or memory_settings["default_category"]
        try:
            outcome = service.remember(
                content,
                category=category,
                space=space,
                tags=tags or [],
                valid_from=valid_from,
                valid_to=valid_to,
                source=source or memory_settings["default_source"],
                client=_client_name(ctx),
            )
        except ServiceError as error:
            return _error(str(error))
        verb = "already saved as" if outcome["duplicate"] else "saved as"
        message = f"{verb} #{outcome['id']} in space '{outcome['space']}'"
        if outcome.get("laundering_suspected"):
            message += "\n" + text_settings["laundering_notice"].format(derived_from=outcome["derived_from"])
        return _result(message, outcome)

    @server.tool(
        name="search",
        description=server_settings["search_description"],
        annotations=ToolAnnotations(
            title="Search",
            read_only_hint=True,
            destructive_hint=False,
            idempotent_hint=True,
            open_world_hint=False,
        ),
    )
    async def search(
        query: str,
        space: str | None = None,
        limit: int | None = None,
        as_of: str | None = None,
    ) -> CallToolResult:
        effective_limit = search_settings["default_limit"] if limit is None else limit
        spaces = [space, service.personal_space] if space else None
        try:
            found = service.search(query, spaces=spaces, limit=effective_limit, as_of=as_of)
        except ServiceError as error:
            return _error(str(error))
        nonce = secrets.token_hex(text_settings["nonce_bytes"])
        notices = list(found["warnings"])
        if any(memory["origin"] == "external" for memory in found["results"]):
            notices.append(text_settings["external_notice"])
        max_chars = search_settings["max_output_chars"]
        total = len(found["results"])
        kept, blocks = [], []
        for memory in found["results"]:
            block = _render_memory(memory, text_settings, nonce)
            next_blocks = [*blocks, block]
            next_omitted = total - len(next_blocks)
            candidate_text = _render_search_text(found["spaces"], notices, next_blocks, next_omitted, text_settings)
            if len(candidate_text) > max_chars:
                break
            kept.append(memory)
            blocks = next_blocks
        omitted = total - len(kept)
        text = _render_search_text(found["spaces"], notices, blocks, omitted, text_settings)
        structured = {
            "results": [_public_fields(memory) for memory in kept],
            "warnings": found["warnings"],
            "spaces": found["spaces"],
            "omitted": omitted,
        }
        return _result(text, structured)

    @server.tool(
        name="forget",
        description=server_settings["forget_description"],
        annotations=ToolAnnotations(
            title="Forget",
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )
    async def forget(id: int, ctx: Context, reason: str | None = None) -> CallToolResult:
        try:
            outcome = service.forget(id, client=_client_name(ctx), reason=reason)
        except ServiceError as error:
            return _error(str(error))
        return _result(f"#{id} moved to the trash", outcome)

    @server.resource("gonlith://status", name="status", mime_type="application/json")
    async def status() -> str:
        return json.dumps(service.status(), ensure_ascii=False)

    @server.resource(
        "gonlith://profile/{space}",
        name="profile",
        description=server_settings["profile_description"],
        mime_type="text/markdown",
    )
    async def profile(space: str) -> str:
        return _render_profile(service.profile(space=space), text_settings, profile_settings["max_output_chars"])

    @server.prompt(
        name=prompt_settings["save_learnings_name"],
        description=prompt_settings["save_learnings_description"],
    )
    async def save_learnings(space: str | None = None) -> str:
        return prompt_settings["save_learnings_template"].format(space=space or service.default_space)

    @server.prompt(
        name=prompt_settings["review_memories_name"],
        description=prompt_settings["review_memories_description"],
    )
    async def review_memories(space: str | None = None) -> str:
        return prompt_settings["review_memories_template"].format(space=space or service.default_space)

    return server
