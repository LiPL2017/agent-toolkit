import base64
import io
import json
import os
import re
import stat
from collections.abc import Callable
from fnmatch import fnmatchcase
from pathlib import Path
from tempfile import NamedTemporaryFile

from anyio import to_thread
from PIL import Image, ImageOps, UnidentifiedImageError

from .permissions import PermissionDenied, Permissions


MAX_FILE_BYTES = 128 * 1024
MAX_IMAGE_BYTES = 1024 * 1024
MAX_RAW_IMAGE_BYTES = 20 * 1024 * 1024
MAX_COMPRESSED_IMAGE_BYTES = 4 * 1024 * 1024
MAX_IMAGE_DIMENSION = 2048
MAX_TEXT_IMAGE_BYTES = 96 * 1024
TEXT_IMAGE_STEPS = ((1024, 78), (1024, 64), (768, 68), (768, 52), (512, 56), (512, 42))
MAX_EDIT_FILE_BYTES = 1024 * 1024
IMAGE_MIME_TYPES = {
    '.png': 'image/png',
    '.jpg': 'image/jpeg',
    '.jpeg': 'image/jpeg',
    '.webp': 'image/webp',
    '.gif': 'image/gif',
}
MAX_SCAN_BYTES = 16 * 1024 * 1024
MAX_SEARCH_FILES = 5000
MAX_SEARCH_OUTPUT_BYTES = 64 * 1024
MAX_SEARCH_LINE_CHARS = 500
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


def _atomic_write(path: Path, info: os.stat_result | None, data: bytes) -> None:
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

    def _resolve_writable(self, name: str, tool: str, *, allow_existing: bool = True,
                          same_source: Path | None = None) -> tuple[Path, os.stat_result | None]:
        """解析可写文件路径，并在权限校验通过后自动创建缺失的父目录。"""
        parts = name.split('/')
        if not parts or not all(map(allowed_segment, parts)):
            raise WorkspaceError('Use an allowed workspace-relative path.')
        relative = '/'.join(parts)
        if self.permissions.decision(tool, path=relative) == 'deny':
            raise PermissionDenied(f'Permission denied for {tool}.')
        path = self.root
        missing_index: int | None = None
        for index, part in enumerate(parts[:-1]):
            candidate = path / part
            try:
                info = candidate.lstat()
            except FileNotFoundError:
                missing_index = index
                break
            if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
                raise WorkspaceError('Expected a directory within the workspace.')
            path = candidate
        if missing_index is None:
            target = path / parts[-1]
            try:
                info = target.lstat()
            except FileNotFoundError:
                canonical_parent = self._canonical(path)
                self.permissions.require(tool, path=relative)
                return canonical_parent / parts[-1], None
            if not is_local_file(info):
                raise WorkspaceError('Expected a regular file within the workspace.')
            canonical = self._canonical(target)
            if not allow_existing and (same_source is None or canonical != same_source):
                raise WorkspaceError('Destination already exists; set overwrite=True to replace it.')
            self.permissions.require(tool, path=canonical.relative_to(self.root).as_posix())
            return canonical, info
        canonical_ancestor = self._canonical(path)
        self.permissions.require(tool, path=relative)
        parent = canonical_ancestor
        for part in parts[missing_index:-1]:
            parent = parent / part
            parent.mkdir(exist_ok=True)
        return self._canonical(parent) / parts[-1], None

    def read_image(self, name: str, *, start_line: int | None = None, end_line: int | None = None) -> tuple[str, str]:
        """读取工作区内的图片文件；超过 1 MiB 时自动缩放（长边 <= 2048）并转 WebP 压缩。"""
        path, _ = self._resolve(name, 'read_file')
        self.permissions.require('read_file', path=path.relative_to(self.root).as_posix())
        if start_line is not None or end_line is not None:
            raise WorkspaceError('Line ranges are not supported for image files.')
        mime = IMAGE_MIME_TYPES.get(path.suffix.casefold())
        if mime is None:
            raise WorkspaceError('Unsupported image format.')
        with path.open('rb') as stream:
            raw = stream.read(MAX_RAW_IMAGE_BYTES + 1)
        if len(raw) > MAX_RAW_IMAGE_BYTES:
            raise WorkspaceError('Image exceeds the 20 MiB raw file limit.')
        if len(raw) > MAX_IMAGE_BYTES:
            try:
                with Image.open(io.BytesIO(raw)) as img:
                    img = ImageOps.exif_transpose(img)
                    img.thumbnail((MAX_IMAGE_DIMENSION, MAX_IMAGE_DIMENSION))
                    buf = io.BytesIO()
                    img.save(buf, format='WEBP', quality=82)
                    raw = buf.getvalue()
                    mime = 'image/webp'
            except (UnidentifiedImageError, OSError) as error:
                raise WorkspaceError('Image could not be decoded.') from error
            if len(raw) > MAX_COMPRESSED_IMAGE_BYTES:
                raise WorkspaceError('Compressed image exceeds the 4 MiB limit.')
        return base64.b64encode(raw).decode('ascii'), mime

    def read_image_text(self, name: str, *, start_line: int | None = None, end_line: int | None = None) -> str:
        """读取图片并压缩为适合 TextContent 透传的 WebP data URI JSON（体积 <= 96 KiB）。"""
        path, _ = self._resolve(name, 'read_file')
        self.permissions.require('read_file', path=path.relative_to(self.root).as_posix())
        if start_line is not None or end_line is not None:
            raise WorkspaceError('Line ranges are not supported for image files.')
        mime = IMAGE_MIME_TYPES.get(path.suffix.casefold())
        if mime is None:
            raise WorkspaceError('Unsupported image format.')
        with path.open('rb') as stream:
            raw = stream.read(MAX_RAW_IMAGE_BYTES + 1)
        if len(raw) > MAX_RAW_IMAGE_BYTES:
            raise WorkspaceError('Image exceeds the 20 MiB raw file limit.')

        width: int | None = None
        height: int | None = None
        out_bytes: bytes | None = None
        out_mime = mime
        try:
            with Image.open(io.BytesIO(raw)) as src_img:
                src_img = ImageOps.exif_transpose(src_img)
                for max_dim, quality in TEXT_IMAGE_STEPS:
                    resized = src_img.copy()
                    resized.thumbnail((max_dim, max_dim))
                    buf = io.BytesIO()
                    resized.save(buf, format='WEBP', quality=quality)
                    candidate = buf.getvalue()
                    width, height = resized.size
                    out_bytes = candidate
                    out_mime = 'image/webp'
                    if len(candidate) <= MAX_TEXT_IMAGE_BYTES:
                        break
        except (UnidentifiedImageError, OSError) as error:
            if len(raw) <= MAX_TEXT_IMAGE_BYTES:
                out_bytes = raw
            else:
                raise WorkspaceError('Image could not be decoded.') from error

        if out_bytes is None or len(out_bytes) > MAX_TEXT_IMAGE_BYTES:
            raise WorkspaceError('Compressed image exceeds the text fallback size limit.')

        encoded = base64.b64encode(out_bytes).decode('ascii')
        payload: dict[str, object] = {
            'path': path.relative_to(self.root).as_posix(),
            'mime': out_mime,
            'bytes': len(out_bytes),
            'data_uri': f'data:{out_mime};base64,{encoded}',
        }
        if width is not None and height is not None:
            payload['width'] = width
            payload['height'] = height
        return json.dumps(payload, ensure_ascii=False)

    def read(self, name: str, *, start_line: int | None = None, end_line: int | None = None) -> str:
        path, _ = self._resolve(name, 'read_file')
        self.permissions.require('read_file', path=path.relative_to(self.root).as_posix())
        if start_line is None and end_line is None:
            with path.open('rb') as stream:
                content = stream.read(MAX_FILE_BYTES + 1)
            if len(content) > MAX_FILE_BYTES:
                raise WorkspaceError('File exceeds the 128 KiB limit. Pass start_line and end_line to read a range.')
            if b'\x00' in content:
                raise WorkspaceError('Only UTF-8 text files are supported.')
            try:
                return content.decode('utf-8')
            except UnicodeDecodeError as error:
                raise WorkspaceError('Only UTF-8 text files are supported.') from error

        start = start_line or 1
        if end_line is not None and end_line < start:
            raise WorkspaceError('end_line must be greater than or equal to start_line.')
        scanned_bytes = 0
        line_no = 0
        output_lines: list[str] = []
        output_bytes = 0
        truncated = False
        with path.open('rb') as stream:
            for raw_line in stream:
                scanned_bytes += len(raw_line)
                if b'\x00' in raw_line:
                    raise WorkspaceError('Only UTF-8 text files are supported.')
                if scanned_bytes > MAX_SCAN_BYTES:
                    raise WorkspaceError('File exceeds the scan limit for ranged reads.')
                try:
                    decoded = raw_line.decode('utf-8')
                except UnicodeDecodeError as error:
                    raise WorkspaceError('Only UTF-8 text files are supported.') from error
                line_no += 1
                if line_no < start:
                    continue
                if end_line is not None and line_no > end_line:
                    break
                line_text = decoded.rstrip('\r\n')
                formatted = f'{line_no}: {line_text}'
                added = len(formatted.encode('utf-8')) + (1 if output_lines else 0)
                if output_bytes + added > MAX_FILE_BYTES:
                    if not output_lines:
                        raise WorkspaceError('Selected line exceeds the 128 KiB limit.')
                    truncated = True
                    break
                output_lines.append(formatted)
                output_bytes += added
        if line_no == 0 and start == 1:
            return ''
        if start > line_no:
            raise WorkspaceError(f'start_line {start} exceeds file length ({line_no} lines).')
        result = '\n'.join(output_lines)
        if truncated:
            result += '\n... (truncated at 128 KiB; request a smaller line range)'
        return result

    def write(self, name: str, content: str) -> str:
        data = content.encode('utf-8')
        if len(data) > MAX_FILE_BYTES or b'\x00' in data:
            raise WorkspaceError('Supply UTF-8 text up to 128 KiB.')
        path, info = self._resolve_writable(name, 'write_file')
        _atomic_write(path, info, data)
        return f'Wrote {name}'

    def edit(self, name: str, old_text: str, new_text: str, *, replace_all: bool = False) -> str:
        """精确替换工作区文件中的指定文本片段。"""
        if not old_text:
            raise WorkspaceError('old_text must not be empty.')
        if old_text == new_text:
            raise WorkspaceError('old_text and new_text must differ.')
        if b'\x00' in old_text.encode('utf-8') or b'\x00' in new_text.encode('utf-8'):
            raise WorkspaceError('Only UTF-8 text files are supported.')
        path, info = self._resolve(name, 'edit_file')
        relative = path.relative_to(self.root).as_posix()
        self.permissions.require('edit_file', path=relative)
        with path.open('rb') as stream:
            raw = stream.read(MAX_EDIT_FILE_BYTES + 1)
        if len(raw) > MAX_EDIT_FILE_BYTES:
            raise WorkspaceError('File exceeds the 1 MiB limit for edit_file.')
        if b'\x00' in raw:
            raise WorkspaceError('Only UTF-8 text files are supported.')
        try:
            content = raw.decode('utf-8')
        except UnicodeDecodeError as error:
            raise WorkspaceError('Only UTF-8 text files are supported.') from error

        target, replacement = old_text, new_text
        count = content.count(target)
        # 兼容 Windows CRLF 文件：当原样未命中且传入 LF 文本时，按 CRLF 再匹配一次
        if count == 0 and '\r\n' in content and '\r' not in old_text and '\r' not in new_text and '\n' in old_text:
            crlf_target = old_text.replace('\n', '\r\n')
            crlf_count = content.count(crlf_target)
            if crlf_count > 0:
                target = crlf_target
                replacement = new_text.replace('\n', '\r\n')
                count = crlf_count

        if count == 0:
            raise WorkspaceError('old_text was not found in the file.')
        if count > 1 and not replace_all:
            raise WorkspaceError(
                f'old_text matched {count} times; provide more surrounding context or set replace_all=True.'
            )
        updated = content.replace(target, replacement) if replace_all else content.replace(target, replacement, 1)
        data = updated.encode('utf-8')
        if len(data) > MAX_EDIT_FILE_BYTES:
            raise WorkspaceError('Updated file exceeds the 1 MiB limit.')
        _atomic_write(path, info, data)
        replaced = count if replace_all else 1
        return f'Updated {relative} ({replaced} replacement{"s" if replaced != 1 else ""})'

    def move(self, source: str, destination: str, *, overwrite: bool = False) -> str:
        """在工作区内移动或重命名单个普通文件，必要时自动创建目标父目录。"""
        source_path, _ = self._resolve(source, 'move_file')
        source_rel = source_path.relative_to(self.root).as_posix()
        if source_rel == destination:
            raise WorkspaceError('source and destination must differ.')
        self.permissions.require('move_file', path=source_rel)
        dest_path, dest_info = self._resolve_writable(
            destination, 'move_file', allow_existing=overwrite, same_source=source_path,
        )
        # 兼容 Windows 仅修改大小写的重命名场景
        final_path = dest_path.parent / destination.rsplit('/', 1)[-1]
        if dest_info is not None and not overwrite and dest_path != source_path:
            raise WorkspaceError('Destination already exists; set overwrite=True to replace it.')
        if overwrite or dest_path == source_path:
            source_path.replace(final_path)
        else:
            source_path.rename(final_path)
        dest_rel = final_path.relative_to(self.root).as_posix()
        return f'Moved {source_rel} to {dest_rel}'

    def delete(self, name: str) -> str:
        """删除工作区内的单个普通文件（拒绝目录、链接与受保护文件）。"""
        path, _ = self._resolve(name, 'delete_file')
        relative = path.relative_to(self.root).as_posix()
        self.permissions.require('delete_file', path=relative)
        path.unlink()
        return f'Deleted {relative}'

    def search(self, query: str, name: str = '.', *, regex: bool = False, case_sensitive: bool = False,
               glob: str = '*', max_results: int = 50) -> str:
        """在工作区文件或目录中按字面文本或正则表达式搜索匹配行。"""
        if not query:
            raise WorkspaceError('query must not be empty.')
        pattern: re.Pattern[str] | None = None
        needle = query if case_sensitive else query.casefold()
        if regex:
            try:
                pattern = re.compile(query, 0 if case_sensitive else re.IGNORECASE)
            except re.error as error:
                raise WorkspaceError(f'Invalid regular expression: {error}') from error

        parts = [] if name == '.' else name.split('/')
        if not all(map(allowed_segment, parts)):
            raise WorkspaceError('Use an allowed workspace-relative path.')
        if self.permissions.decision('search_text', path=name) == 'deny':
            raise PermissionDenied('Permission denied for search_text.')

        target = self.root
        target_is_dir = True
        for index, part in enumerate(parts):
            target = target / part
            info = target.lstat()
            last = index == len(parts) - 1
            if not last:
                if not stat.S_ISDIR(info.st_mode) or is_reparse_point(info):
                    raise WorkspaceError('Expected a directory within the workspace.')
            elif stat.S_ISDIR(info.st_mode) and not is_reparse_point(info):
                target_is_dir = True
            elif is_local_file(info):
                target_is_dir = False
            else:
                raise WorkspaceError('Expected a regular file or directory within the workspace.')
        canonical = self._canonical(target)
        target_rel = canonical.relative_to(self.root).as_posix()
        decision = self.permissions.decision('search_text', path=target_rel)
        approval = None
        if decision in ('deny', 'ask'):
            approval = self.permissions.require('search_text', path=target_rel)

        matches: list[str] = []
        output_bytes = 0
        scanned_files = 0
        stop_reason: str | None = None
        match_full_path = '/' in glob

        def scan_file(file_path: Path, relative: str, *, strict: bool) -> None:
            nonlocal output_bytes, scanned_files, stop_reason
            scanned_files += 1
            try:
                with file_path.open('rb') as stream:
                    raw = stream.read(MAX_EDIT_FILE_BYTES + 1)
            except OSError:
                if strict:
                    raise
                return
            if len(raw) > MAX_EDIT_FILE_BYTES or b'\x00' in raw:
                if strict:
                    raise WorkspaceError('Only UTF-8 text files up to 1 MiB can be searched.')
                return
            try:
                text = raw.decode('utf-8')
            except UnicodeDecodeError as error:
                if strict:
                    raise WorkspaceError('Only UTF-8 text files are supported.') from error
                return
            for line_no, line in enumerate(text.splitlines(), 1):
                matched = (pattern.search(line) is not None) if pattern is not None else (
                    needle in (line if case_sensitive else line.casefold())
                )
                if not matched:
                    continue
                snippet = line if len(line) <= MAX_SEARCH_LINE_CHARS else line[:MAX_SEARCH_LINE_CHARS] + '...'
                entry_text = f'{relative}:{line_no}:{snippet}'
                added = len(entry_text.encode('utf-8')) + (1 if matches else 0)
                if output_bytes + added > MAX_SEARCH_OUTPUT_BYTES:
                    stop_reason = 'output size limit'
                    return
                matches.append(entry_text)
                output_bytes += added
                if len(matches) >= max_results:
                    stop_reason = f'{max_results} matches'
                    return

        if not target_is_dir:
            if self.permissions.decision('search_text', path=target_rel, approval=approval) != 'allow':
                raise PermissionDenied('Permission denied for search_text.')
            scan_file(canonical, target_rel, strict=True)
        else:
            pending = [canonical]
            while pending and stop_reason is None:
                current = pending.pop()
                with os.scandir(current) as entries:
                    items = sorted(entries, key=lambda item: item.name)
                subdirs: list[Path] = []
                for entry in items:
                    if not allowed_segment(entry.name):
                        continue
                    entry_path = Path(entry.path)
                    relative = entry_path.relative_to(self.root).as_posix()
                    if entry.is_dir(follow_symlinks=False):
                        if not is_reparse_point(entry.stat(follow_symlinks=False)):
                            subdirs.append(entry_path)
                        continue
                    if not entry.is_file(follow_symlinks=False) or not is_local_file(entry_path.lstat()):
                        continue
                    if not fnmatchcase(relative if match_full_path else entry.name, glob):
                        continue
                    if self.permissions.decision('search_text', path=relative, approval=approval) != 'allow':
                        continue
                    if scanned_files >= MAX_SEARCH_FILES:
                        stop_reason = f'{MAX_SEARCH_FILES} files scanned'
                        break
                    scan_file(entry_path, relative, strict=False)
                    if stop_reason is not None:
                        break
                pending.extend(reversed(subdirs))

        if not matches:
            return 'No matches found.'
        result = '\n'.join(matches)
        if stop_reason is not None:
            result += f'\n... (stopped at {stop_reason}; narrow path, glob or query for more)'
        return result
