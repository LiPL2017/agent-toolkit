import os
import re
import shutil
import shlex
from pathlib import Path

from anyio import to_thread
from mcp.types import CallToolResult

from .commands import run_command, run_git_readonly
from .permissions import command_arguments, git_subcommand
from .workspace import Workspace


QUOTED_TEXT = re.compile(r'''(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.)''')
CMD_UNSAFE_CHARS = set('&|<>^%!\r\n')
GIT_READONLY_SUBCOMMANDS = {'status', 'diff', 'log', 'show', 'branch'}


def command_words(command: str) -> list[str]:
    if any(character in command for character in '\r\n\0'):
        raise ValueError('Send one command per call.')
    unquoted = QUOTED_TEXT.sub('', command)
    words = shlex.split(command)
    if not words or any(character in unquoted for character in ';&|<>()'):
        raise ValueError('Send one command without pipelines, redirections or shell operators.')
    return words


def resolve_executable(name: str, workspace_root: Path, git_executable: Path | None) -> Path:
    """按裸命令名解析工作区外的可执行文件，避免路径注入或执行工作区内文件。"""
    if any(sep in name for sep in ('/', '\\', ':')) or name in ('.', '..'):
        raise ValueError('Use a bare command name on PATH without directory separators.')
    if name.casefold() in ('git', 'git.exe') and git_executable is not None:
        return git_executable
    found = shutil.which(name)
    if not found:
        raise ValueError(f'Command not found on PATH: {name}')
    executable = Path(found).resolve(strict=True)
    if not executable.is_file():
        raise ValueError(f'Command is not an executable file: {name}')
    if executable.is_relative_to(workspace_root):
        raise ValueError('Refusing to run an executable located inside the workspace.')
    return executable


async def run_bash(workspace: Workspace, git_executable: Path | None, command: str) -> CallToolResult:
    """按权限白名单在工作区执行单条受控命令（shell=False）。"""
    words = command_words(command)
    name, *args = words
    executable = resolve_executable(name, workspace.root, git_executable)
    normalized = command_arguments(executable, args)
    await to_thread.run_sync(lambda: workspace.permissions.require('bash', command=normalized))
    if os.name == 'nt' and executable.suffix.casefold() in ('.cmd', '.bat'):
        if any(any(ch in arg for ch in CMD_UNSAFE_CHARS) for arg in args):
            raise ValueError('Unsupported shell metacharacter for batch command.')
    if normalized[0] == 'git' and git_subcommand(normalized)[:1] in {(sub,) for sub in GIT_READONLY_SUBCOMMANDS}:
        return await run_git_readonly(executable, args, workspace.root)
    return await run_command(executable, args, workspace.root)
