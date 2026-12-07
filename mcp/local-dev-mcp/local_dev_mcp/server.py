import json
from functools import partial
from typing import Annotated, Literal
from urllib.parse import urlsplit

from anyio import to_thread
from mcp.server.auth.handlers.metadata import MetadataHandler
from mcp.server.auth.middleware.bearer_auth import RequireAuthMiddleware
from mcp.server.auth.routes import build_metadata, build_resource_metadata_url, cors_middleware
from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions, RevocationOptions
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import CallToolResult, ToolAnnotations
from pydantic import Field, StringConstraints
from starlette.applications import Starlette
from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.routing import Route
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .bash import run_bash
from .commands import git_diff_args, run_command, run_git_readonly, text_result
from .config import Config
from .oauth import SCOPE, StaticOAuth
from .permissions import command_arguments
from .request_log import MAX_MCP_BODY_BYTES, RequestLog
from .workspace import MAX_FILE_BYTES, Workspace, file_action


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
        if headers.get('Host') not in (self.host, self.local_host) or headers.get('Origin') not in (None, self.origin):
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
        instructions='Work inside the configured local development workspace. Use relative paths and read existing files before replacing their contents.',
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

    async def read_file(path: FilePath) -> str:
        """Read the full UTF-8 text of a workspace file, up to 128 KiB."""
        return await file_action(workspace.read, path)

    async def write_file(path: FilePath, content: Annotated[str, StringConstraints(max_length=MAX_FILE_BYTES)]) -> str:
        """Create a UTF-8 file or replace its entire contents. The parent directory must already exist."""
        return await file_action(workspace.write, path, content)

    if permissions.discoverable('find_files'):
        mcp.add_tool(find_files, annotations=READ_ONLY, structured_output=False)
    if permissions.discoverable('read_file'):
        mcp.add_tool(read_file, annotations=READ_ONLY, structured_output=False)
    if permissions.discoverable('write_file'):
        mcp.add_tool(write_file, annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True,
                     idempotentHint=True, openWorldHint=False), structured_output=False)

    if permissions.discoverable('bash'):
        @mcp.tool(annotations=READ_ONLY)
        async def bash(command: Annotated[str, StringConstraints(min_length=1, max_length=4096)]) -> CallToolResult:
            """Run one read-only command in the workspace. Supports pwd, ls, cat, find, grep and selected Git queries."""
            return await run_bash(workspace, config.git_executable, command)

    if permissions.discoverable('git_diff') and config.git_executable is not None:
        @mcp.tool(annotations=READ_ONLY)
        async def git_diff(path: FilePath, staged: bool = False) -> CallToolResult:
            """Show the unstaged or staged Git diff for a single workspace file."""
            resolved = await file_action(workspace.diff_path, path)
            args = git_diff_args(resolved, staged)
            command = command_arguments(config.git_executable, args)
            await to_thread.run_sync(partial(permissions.require, 'git_diff', path=resolved, command=command))
            return await run_git_readonly(config.git_executable, args, config.root)

    if permissions.discoverable('run_task') and config.tasks:
        TaskName = Literal[tuple(config.tasks)]

        @mcp.tool(annotations=ToolAnnotations(readOnlyHint=False, destructiveHint=True, openWorldHint=True))
        async def run_task(name: TaskName) -> CallToolResult:
            """Run a locally configured development task with its fixed arguments from the workspace directory."""
            task = config.tasks[name]
            command = command_arguments(task.executable, task.args)
            await to_thread.run_sync(partial(permissions.require, 'run_task', command=command))
            return await run_command(task.executable, task.args, config.root)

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
    app.add_middleware(RequestLog)
    return app
