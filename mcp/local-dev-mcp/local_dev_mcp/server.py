import json
from functools import partial
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.middleware.bearer_auth import RequireAuthMiddleware
from mcp.server.auth.routes import build_metadata, build_resource_metadata_url, cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ImageContent, TextContent, ToolAnnotations
from pydantic import Field, StringConstraints
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .bash import run_bash
from .commands import text_result
from .config import Config
from .oauth import SCOPE, StaticOAuth
from .request_log import MAX_MCP_BODY_BYTES, RequestLog, record_block_reason
from .workspace import IMAGE_MIME_TYPES, MAX_FILE_BYTES, Workspace, file_action


READ_ONLY = ToolAnnotations(readOnlyHint=True, openWorldHint=False)
FilePath = Annotated[str, Field(min_length=1, max_length=1024,
                               description='Path relative to the workspace, with forward slashes')]


class RequestBoundary:
    def __init__(self, app: ASGIApp, config: Config):
        self.app = app
        self.host = urlsplit(config.public_url).netloc
        self.local_host = f'127.0.0.1:{config.port}'
        self.origin = f'https://{self.host}'

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope['type'] != 'http':
            await self.app(scope, receive, send)
            return

        async def no_store(message: Message) -> None:
            if message['type'] == 'http.response.start':
                MutableHeaders(scope=message)['Cache-Control'] = 'no-store'
            await send(message)

        headers = Headers(scope=scope)
        bad_host = headers.get('Host') not in (self.host, self.local_host)
        bad_origin = headers.get('Origin') not in (None, self.origin)
        if bad_host or bad_origin:
            if bad_host and bad_origin:
                record_block_reason('invalid_host_and_origin')
            elif bad_host:
                record_block_reason('invalid_host')
            else:
                record_block_reason('invalid_origin')
            await Response(status_code=403)(scope, receive, no_store)
            return
        await self.app(scope, receive, no_store)


def create_app(config: Config) -> Starlette:
    auth = AuthSettings(
        issuer_url=config.public_url.removesuffix('/mcp'), resource_server_url=config.public_url,
        client_registration_options=ClientRegistrationOptions(valid_scopes=[SCOPE]),
        required_scopes=[SCOPE], validate_token_resource=True,
        revocation_options=RevocationOptions(enabled=True),
    )
    mcp = FastMCP(
        'local-dev-mcp',
        instructions=(
            'Work inside the configured local development workspace. Use relative paths, prefer edit_file '
            'for targeted modifications, and read existing files before replacing their contents.'
        ),
        json_response=True, stateless_http=True, max_request_body_size=MAX_MCP_BODY_BYTES,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        auth_server_provider=StaticOAuth(config),
        auth=auth,
    )
    permissions = config.tool_permissions()
    workspace = Workspace(config.root, permissions)

    async def find_files(path: FilePath = '.', query: Annotated[str, StringConstraints(max_length=200)] = '',
                         limit: Annotated[int, Field(ge=1, le=200)] = 60) -> str:
        """Find workspace files by a case-insensitive substring of their relative path."""
        paths = await file_action(workspace.find, path, query, limit)
        return json.dumps(paths, ensure_ascii=False)

    async def search_text(
        query: Annotated[str, StringConstraints(min_length=1, max_length=500)],
        path: FilePath = '.',
        regex: bool = False,
        case_sensitive: bool = False,
        glob: Annotated[str, StringConstraints(min_length=1, max_length=200)] = '*',
        max_results: Annotated[int, Field(ge=1, le=200)] = 50,
    ) -> str:
        """Search UTF-8 workspace files by literal text or regular expression, returning path:line:text matches."""
        return await file_action(
            partial(workspace.search, query, path, regex=regex, case_sensitive=case_sensitive,
                    glob=glob, max_results=max_results)
        )

    async def read_file(
        path: FilePath,
        start_line: Annotated[int, Field(ge=1)] | None = None,
        end_line: Annotated[int, Field(ge=1)] | None = None,
        image_as_text: bool = False,
    ) -> CallToolResult:
        """Read a UTF-8 text file (full up to 128 KiB, or numbered start_line/end_line slice) or an image (.png/.jpg/.jpeg/.webp/.gif; files >1 MiB are auto-resized and WebP-compressed). Set image_as_text=True to return a compressed WebP data URI inside TextContent for clients that drop ImageContent."""
        if Path(path).suffix.casefold() in IMAGE_MIME_TYPES:
            if image_as_text:
                payload = await file_action(
                    partial(workspace.read_image_text, path, start_line=start_line, end_line=end_line)
                )
                return text_result(payload)
            data, mime = await file_action(partial(workspace.read_image, path, start_line=start_line, end_line=end_line))
            content: list[ImageContent | TextContent] = [ImageContent(type='image', data=data, mimeType=mime)]
            if config.image_text_fallback:
                payload = await file_action(
                    partial(workspace.read_image_text, path, start_line=start_line, end_line=end_line)
                )
                content.append(TextContent(type='text', text=payload))
            return CallToolResult(content=content)
        text = await file_action(partial(workspace.read, path, start_line=start_line, end_line=end_line))
        return text_result(text)

    async def edit_file(
        path: FilePath,
        old_text: Annotated[str, StringConstraints(min_length=1, max_length=MAX_FILE_BYTES)],
        new_text: Annotated[str, StringConstraints(max_length=MAX_FILE_BYTES)],
        replace_all: bool = False,
    ) -> str:
        """Replace an exact text snippet inside an existing UTF-8 workspace file."""
        return await file_action(partial(workspace.edit, path, old_text, new_text, replace_all=replace_all))

    async def write_file(path: FilePath, content: Annotated[str, StringConstraints(max_length=MAX_FILE_BYTES)]) -> str:
        """Create a UTF-8 file (auto-creating missing parent directories) or replace its entire contents."""
        return await file_action(workspace.write, path, content)

    async def move_file(source: FilePath, destination: FilePath, overwrite: bool = False) -> str:
        """Move or rename a single regular file within the workspace, creating missing parent directories."""
        return await file_action(partial(workspace.move, source, destination, overwrite=overwrite))

    async def delete_file(path: FilePath) -> str:
        """Delete a single regular file within the workspace."""
        return await file_action(workspace.delete, path)

    if permissions.discoverable('find_files'):
        mcp.add_tool(find_files, annotations=READ_ONLY, structured_output=False)
    if permissions.discoverable('search_text'):
        mcp.add_tool(search_text, annotations=READ_ONLY, structured_output=False)
    if permissions.discoverable('read_file'):
        mcp.add_tool(read_file, annotations=READ_ONLY, structured_output=False)
    if permissions.discoverable('edit_file'):
        mcp.add_tool(edit_file, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                     idempotentHint=False, openWorldHint=False), structured_output=False)
    if permissions.discoverable('write_file'):
        mcp.add_tool(write_file, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                     idempotentHint=True, openWorldHint=False), structured_output=False)
    if permissions.discoverable('move_file'):
        mcp.add_tool(move_file, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                     idempotentHint=False, openWorldHint=False), structured_output=False)
    if permissions.discoverable('delete_file'):
        mcp.add_tool(delete_file, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                     idempotentHint=False, openWorldHint=False), structured_output=False)

    if permissions.discoverable('bash'):
        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
        async def bash(command: Annotated[str, StringConstraints(min_length=1, max_length=4096)]) -> CallToolResult:
            """Run one permission-controlled command in the workspace without shell chaining or redirection."""
            return await run_bash(workspace, config.git_executable, command)

    app = mcp.streamable_http_app()
    app.router.redirect_slashes = False
    metadata = build_metadata(auth.issuer_url, None, auth.client_registration_options, auth.revocation_options)
    metadata.token_endpoint_auth_methods_supported = ['client_secret_post']
    metadata.revocation_endpoint_auth_methods_supported = ['client_secret_post']
    metadata_path = '/.well-known/oauth-authorization-server'
    app.routes[:] = [
        Route(metadata_path, cors_middleware(MetadataHandler(metadata).handle, ['GET', 'OPTIONS']),
              methods=['GET', 'OPTIONS']) if route.path == metadata_path else route
        for route in app.routes
    ]
    method_not_allowed = Response(status_code=405, headers={'Allow': 'POST'})
    app.routes.insert(0, Route('/mcp', RequireAuthMiddleware(
        method_not_allowed, [SCOPE], build_resource_metadata_url(auth.resource_server_url),
    ), methods=['GET', 'DELETE']))
    app.add_middleware(RequestBoundary, config=config)
    app.add_middleware(RequestLog, audit_log=config.audit_log)
    return app
