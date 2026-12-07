import re
import shlex
from collections.abc import Iterable
from functools import partial
from pathlib import Path

from anyio import to_thread
from mcp.types import CallToolResult

from .commands import MAX_OUTPUT_BYTES, git_diff_args, run_git_readonly, text_result
from .workspace import Workspace, WorkspaceError, file_action


MAX_RESULTS = 200
QUOTED_TEXT = re.compile(r'''(?:'[^']*'|"(?:[^"\\]|\\.)*"|\\.)''')


def command_words(command: str) -> list[str]:
    if any(character in command for character in '\r\n\0'):
        raise ValueError('Send one command per call.')
    unquoted = QUOTED_TEXT.sub('', command)
    words = shlex.split(command)
    if not words or any(character in unquoted for character in ';&|<>()'):
        raise ValueError('Send one command without pipelines, redirections or shell operators.')
    return words


def relative(name: str) -> str:
    while name.startswith('./'):
        name = name[2:] or '.'
    return name.rstrip('/') if name != '/' else name


def short_options(args: list[str], allowed: str) -> tuple[set[str], list[str]]:
    flags = set()
    for index, arg in enumerate(args):
        if arg == '--':
            return flags, args[index + 1:]
        if not arg.startswith('-') or arg == '-':
            return flags, args[index:]
        if not set(arg[1:]).issubset(allowed):
            raise ValueError(f'Unsupported option {arg!r}.')
        flags.update(arg[1:])
    return flags, []


def bounded_text(items: Iterable[str], separator: str = '\n') -> str:
    output = []
    remaining = MAX_OUTPUT_BYTES
    for item in items:
        remaining -= len(item.encode()) + (len(separator) if output else 0)
        if remaining < 0:
            raise ValueError('Command output exceeded the limit. Narrow the query.')
        output.append(item)
    return separator.join(output)


def pwd(workspace: Workspace, args: list[str]) -> str:
    if args:
        raise ValueError('Usage: pwd')
    return str(workspace.root)


def ls(workspace: Workspace, args: list[str]) -> str:
    flags, paths = short_options(args, 'a')
    if len(paths) > 1:
        raise ValueError('Usage: ls [-a] [directory]')
    entries = workspace.find(relative(paths[0]) if paths else '.', '', MAX_RESULTS,
                             recursive=False, include_directories=True, include_hidden='a' in flags)
    return bounded_text(path.rsplit('/', 1)[-1] for path in entries)


def cat(workspace: Workspace, args: list[str]) -> str:
    _, paths = short_options(args, '')
    if not paths:
        raise ValueError('Usage: cat FILE...')
    return bounded_text((workspace.read(relative(path)) for path in paths), separator='')


def find(workspace: Workspace, args: list[str]) -> str:
    path = '.'
    if args and not args[0].startswith('-'):
        path, *args = args
    pattern = '*'
    while args:
        if len(args) < 2 or args[0] not in ('-type', '-name') or (args[0] == '-type' and args[1] != 'f'):
            raise ValueError('Usage: find [directory] [-type f] [-name PATTERN]')
        if args[0] == '-name':
            pattern = args[1]
        args = args[2:]
    return bounded_text(workspace.find(relative(path), '', MAX_RESULTS, name_pattern=pattern))


def grep(workspace: Workspace, args: list[str]) -> str:
    flags, operands = short_options(args, 'nFirR')
    if len(operands) < 2:
        raise ValueError('Usage: grep [-nFi] [-r] TEXT FILE...')
    query, *operands = operands
    ignore_case = 'i' in flags
    if ignore_case:
        query = query.casefold()
    files = [relative(path) for path in operands]
    recursive = bool(flags & {'r', 'R'})
    if recursive:
        directories, files = files, []
        for directory in directories:
            files.extend(workspace.find(directory, '', MAX_RESULTS + 1 - len(files)))
            if len(files) > MAX_RESULTS:
                raise ValueError('Recursive grep is limited to 200 files. Choose a narrower directory.')

    def lines():
        for file in files:
            try:
                content = workspace.read(file)
            except WorkspaceError:
                if not recursive:
                    raise
                continue
            for number, line in enumerate(content.splitlines(), 1):
                if query in (line.casefold() if ignore_case else line):
                    prefix = f'{file}:' if recursive or len(files) > 1 else ''
                    yield prefix + (f'{number}:' if 'n' in flags else '') + line

    return bounded_text(lines())


FILE_COMMANDS = {'pwd': pwd, 'ls': ls, 'cat': cat, 'find': find, 'grep': grep}


def git_status_text(workspace: Workspace, content: str) -> str:
    entries = iter(content.split('\0'))
    lines = []
    for entry in entries:
        if len(entry) < 4 or entry[2] != ' ':
            continue
        state, path = entry[:2], entry[3:]
        source = next(entries, '') if any(flag in state for flag in 'RC') else ''
        if workspace.can_list(path) and (not source or workspace.can_list(source)):
            lines.append(f'{state} {source} -> {path}' if source else entry)
    return bounded_text(lines)


async def git(workspace: Workspace, executable: Path, args: list[str]) -> CallToolResult:
    if not args:
        raise ValueError('Use git status, git diff, git log or git branch --show-current.')
    subcommand, *options = args
    if subcommand == 'status' and set(options) <= {'-s', '--short', '--porcelain'}:
        result = await run_git_readonly(executable, ['status', '--porcelain=v1', '-z', '--untracked-files=all',
                                                     '--ignore-submodules=all'],
                                        workspace.root, empty_output=True)
        if result.isError:
            return result
        return text_result(git_status_text(workspace, result.content[0].text) or 'No visible status entries.')
    if subcommand == 'diff':
        staged = bool(options and options[0] in ('--staged', '--cached'))
        paths = options[1:] if staged else options
        if paths[:1] == ['--']:
            paths = paths[1:]
        if len(paths) != 1 or paths[0].startswith('-'):
            raise ValueError('Usage: git diff [--staged] -- FILE')
        path = await file_action(workspace.diff_path, relative(paths[0]))
        await to_thread.run_sync(partial(workspace.permissions.require, 'read_file', path=path))
        return await run_git_readonly(executable, git_diff_args(path, staged), workspace.root)
    if subcommand == 'log':
        short = options[:1] == ['--oneline']
        count = options[1:] if short else options
        if count and not (len(count) == 2 and count[0] == '-n' and count[1].isascii()
                          and count[1].isdigit() and len(count[1]) <= 2 and 1 <= int(count[1]) <= 50):
            raise ValueError('Usage: git log [--oneline] [-n 1..50]')
        log_args = ['log', '--no-ext-diff', '--no-textconv', '--no-show-signature', '--no-color',
                    *(count or ['-n', '20'])]
        if short:
            log_args.append('--oneline')
        return await run_git_readonly(executable, log_args, workspace.root)
    if subcommand == 'branch' and options == ['--show-current']:
        return await run_git_readonly(executable, ['branch', '--show-current'], workspace.root)
    raise ValueError('Supported Git commands are status, diff, log and branch --show-current.')


async def run_bash(workspace: Workspace, git_executable: Path | None, command: str) -> CallToolResult:
    words = command_words(command)
    name, *args = words
    if name != 'git' and name not in FILE_COMMANDS:
        raise ValueError('Supported commands are pwd, ls, cat, find, grep and git.')
    await to_thread.run_sync(lambda: workspace.permissions.require('bash', command=tuple(words)))
    if name == 'git':
        if git_executable is None:
            raise ValueError('Set gitExecutable before using Git commands.')
        return await git(workspace, git_executable, args)
    output = await file_action(FILE_COMMANDS[name], workspace, args)
    return text_result(output)
