import os
import re
import stat
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import NamedTemporaryFile

from anyio import to_thread

from .permissions import PermissionDenied, Permissions


MAX_FILE_BYTES = 128 * 1024
BLOCKED_NAME = re.compile(r'^(?:\.git|node_modules|\.npmrc|\.env(?:\..*)?)$', re.I)
DEVICE_NAME = re.compile(r'^(?:con|prn|aux|nul|com[1-9¹²³]|lpt[1-9¹²³]) *(?:\.|$)', re.I)
FORBIDDEN_CHAR = re.compile(r'[<>:"\\|?*\x00-\x1f]')


class WorkspaceError(ValueError):
    """A workspace error safe to return over MCP."""


async def file_action(action: Callable, *args):
    try:
        return await to_thread.run_sync(action, *args)
    except FileNotFoundError as error:
        raise WorkspaceError('Workspace path was not found.') from error
    except PermissionError as error:
        raise WorkspaceError('Access to the workspace path was denied.') from error
    except OSError as error:
        raise WorkspaceError('Workspace operation failed.') from error


def allowed_segment(name: str) -> bool:
    return bool(name and not name.endswith(('.', ' ')) and not FORBIDDEN_CHAR.search(name)
                and not DEVICE_NAME.match(name) and not BLOCKED_NAME.fullmatch(name))


def is_reparse_point(info: os.stat_result) -> bool:
    return bool(getattr(info, 'st_file_attributes', 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT)


def is_local_file(info: os.stat_result) -> bool:
    return stat.S_ISREG(info.st_mode) and info.st_nlink == 1 and not is_reparse_point(info)


class Workspace:
    def __init__(self, root: Path, permissions: Permissions):
        self.root = root
        self.permissions = permissions

    def _canonical(self, path: Path) -> Path:
        canonical = path.resolve(strict=True)
        if not canonical.is_relative_to(self.root) or not all(
            allowed_segment(part) for part in canonical.relative_to(self.root).parts
        ):
            raise WorkspaceError('Use an allowed workspace-relative path.')
        return canonical

    def _resolve(self, name: str, tool: str, *, directory: bool = False,
                 missing_file: bool = False) -> tuple[Path, os.stat_result | None]:
        parts = [] if name == '.' and directory else name.split('/')
        if not all(map(allowed_segment, parts)):
            raise WorkspaceError('Use an allowed workspace-relative path.')
        if self.permissions.decision(tool, path=name) == 'deny':
            raise PermissionDenied(f'Permission denied for {tool}.')
        if not parts:
            return self.root, None
        path = self.root
        for index, part in enumerate(parts):
            path = path / part
            last = index == len(parts) - 1
            try:
                info = path.lstat()
            except FileNotFoundError:
                if last and missing_file:
                    return self._canonical(path.parent) / part, None
                raise
            if directory or not last:
                if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
                    raise WorkspaceError('Expected a directory within the workspace.')
            elif not is_local_file(info):
                raise WorkspaceError('Expected a regular file within the workspace.')
        return self._canonical(path), info

    def find(self, name: str, query: str, limit: int, *, recursive: bool = True,
             include_directories: bool = False, include_hidden: bool = True, name_pattern: str = '*') -> list[str]:
        path, _ = self._resolve(name, 'find_files', directory=True)
        directory = path.relative_to(self.root).as_posix()
        decision = self.permissions.decision('find_files', path=directory)
        approval = None
        if decision in ('deny', 'ask'):
            approval = self.permissions.require('find_files', path=directory)
        pending = [path]
        results = []
        query = query.lower()
        while pending and len(results) < limit:
            with os.scandir(pending.pop()) as entries:
                for entry in entries:
                    if not allowed_segment(entry.name) or (not include_hidden and entry.name.startswith('.')):
                        continue
                    entry_path = Path(entry.path)
                    relative = entry_path.relative_to(self.root).as_posix()
                    if entry.is_dir(follow_symlinks=False):
                        if is_reparse_point(entry.stat(follow_symlinks=False)):
                            continue
                        if recursive:
                            pending.append(entry_path)
                        if not include_directories:
                            continue
                    elif not entry.is_file(follow_symlinks=False) or not is_local_file(entry_path.lstat()):
                        continue
                    if (query in relative.lower() and fnmatchcase(entry.name, name_pattern)
                            and self.permissions.decision('find_files', path=relative, approval=approval) == 'allow'):
                        results.append(relative)
                        if len(results) == limit:
                            break
        return sorted(results)

    def can_list(self, name: str) -> bool:
        return (all(map(allowed_segment, name.split('/')))
                and self.permissions.decision('find_files', path=name) == 'allow')

    def read(self, name: str) -> str:
        path, _ = self._resolve(name, 'read_file')
        self.permissions.require('read_file', path=path.relative_to(self.root).as_posix())
        with path.open('rb') as stream:
            content = stream.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:
            raise WorkspaceError('File exceeds the 128 KiB limit.')
        if b'\x00' in content:
            raise WorkspaceError('Only UTF-8 text files are supported.')
        try:
            return content.decode('utf-8')
        except UnicodeDecodeError as error:
            raise WorkspaceError('Only UTF-8 text files are supported.') from error

    def write(self, name: str, content: str) -> str:
        data = content.encode('utf-8')
        if len(data) > MAX_FILE_BYTES or b'\x00' in data:
            raise WorkspaceError('Supply UTF-8 text up to 128 KiB.')
        path, info = self._resolve(name, 'write_file', missing_file=True)
        self.permissions.require('write_file', path=path.relative_to(self.root).as_posix())
        stream = NamedTemporaryFile(dir=path.parent, prefix='.mcp-', suffix='.tmp', delete=False)
        temporary = Path(stream.name)
        try:
            with stream:
                stream.write(data)
            if info is not None and os.name != 'nt':
                temporary.chmod(stat.S_IMODE(info.st_mode))
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)
        return f'Wrote {name}'

    def diff_path(self, name: str) -> str:
        path, _ = self._resolve(name, 'git_diff', missing_file=True)
        return path.relative_to(self.root).as_posix()
