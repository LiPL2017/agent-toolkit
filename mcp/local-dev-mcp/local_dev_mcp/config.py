import json
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, PrivateAttr, SecretStr, StringConstraints, field_validator

from .permissions import PermissionConfig, Permissions


ClientId = Annotated[str, StringConstraints(pattern=r'^[a-zA-Z0-9._~-]{1,128}$')]
ToolName = Literal['find_files', 'search_text', 'read_file', 'edit_file', 'write_file', 'move_file', 'delete_file', 'bash']


class Config(BaseModel):
    model_config = ConfigDict(extra='forbid', hide_input_in_errors=True)

    public_url: str = Field(alias='publicUrl')
    oauth_client_id: ClientId = Field(alias='oauthClientId')
    oauth_client_secret: SecretStr = Field(alias='oauthClientSecret', min_length=32, max_length=256)
    root: Path = Field(alias='workspace')
    port: int = Field(default=8765, strict=True, ge=1, le=65535)
    allowed_tools: set[ToolName] = Field(
        default_factory=lambda: {'find_files', 'search_text', 'read_file', 'edit_file', 'write_file', 'move_file', 'delete_file'},
        alias='allowedTools',
    )
    permissions: PermissionConfig | None = None
    git_executable: Path | None = Field(default=None, alias='gitExecutable')
    audit_log: Path | None = Field(default=None, alias='auditLog')
    image_text_fallback: bool = Field(default=False, alias='imageTextFallback')
    _oauth_database: Path = PrivateAttr()

    @field_validator('public_url')
    @classmethod
    def https_url(cls, value: str) -> str:
        url = urlsplit(value)
        if (url.scheme != 'https' or not url.hostname or url.username is not None or url.password is not None
                or '?' in value or '#' in value or any(char.isspace() for char in value)):
            raise ValueError('Expected an HTTPS URL without credentials, query or fragment.')
        return url.geturl()

    @field_validator('public_url')
    @classmethod
    def mcp_url(cls, value: str) -> str:
        url = urlsplit(value)
        if url.path != '/mcp':
            raise ValueError('Expected an MCP URL ending in /mcp.')
        return str(AnyHttpUrl(value))

    @property
    def oauth_database(self) -> Path:
        return self._oauth_database

    def tool_permissions(self) -> Permissions:
        rules = self.permissions or PermissionConfig(allow=sorted(self.allowed_tools))
        return rules.policy()


def load_config(config_file: Path, *, workspace: Path | None = None) -> Config:
    source = config_file.resolve(strict=True)
    data = json.loads(source.read_text(encoding='utf-8-sig'))
    if workspace is not None and isinstance(data, dict):
        data['workspace'] = workspace
    config = Config.model_validate(data)
    if not config.root.is_absolute():
        raise ValueError('workspace must be an absolute path.')
    try:
        root = config.root.resolve(strict=True)
    except FileNotFoundError as error:
        raise ValueError(
            f'The workspace directory does not exist at {config.root}. '
            f'Set workspace in {source.name} to an existing project directory.'
        ) from error
    if not root.is_dir():
        raise ValueError('workspace must point to an existing directory.')
    app_root = Path(__file__).resolve().parent.parent
    if root.is_relative_to(app_root) or app_root.is_relative_to(root):
        raise ValueError('workspace must be separate from the MCP server installation.')
    if source.is_relative_to(root):
        raise ValueError('Place the server configuration outside the editable workspace.')
    database = source.with_suffix('.oauth.sqlite3').resolve()
    if database.is_relative_to(root):
        raise ValueError('Place the OAuth token database outside the editable workspace.')
    config._oauth_database = database
    if config.audit_log is not None:
        audit_path = config.audit_log if config.audit_log.is_absolute() else (source.parent / config.audit_log)
        audit_path = audit_path.resolve()
        if audit_path.is_relative_to(root):
            raise ValueError('Place the audit log outside the editable workspace.')
        config.audit_log = audit_path

    def trusted_executable(path: Path) -> Path:
        if not path.is_absolute():
            raise ValueError('Expected an absolute executable path.')
        executable = path.resolve(strict=True)
        if not executable.is_file() or (executable.drive and executable.suffix.lower() != '.exe'):
            raise ValueError('Expected an executable file (.exe on Windows).')
        if executable.is_relative_to(root):
            raise ValueError('Place task executables outside the editable workspace.')
        return executable

    config.root = root
    permissions = config.tool_permissions()
    if config.git_executable is not None and permissions.discoverable('bash'):
        config.git_executable = trusted_executable(config.git_executable)
    return config
