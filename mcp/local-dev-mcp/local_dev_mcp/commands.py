import asyncio
import os
import subprocess
from pathlib import Path

from anyio import open_process
from anyio.abc import ByteReceiveStream
from mcp.types import CallToolResult, TextContent


MAX_OUTPUT_BYTES = 256 * 1024
TIMEOUT_SECONDS = 45


class OutputLimitError(Exception):
    pass


def text_result(text: str, *, error: bool = False) -> CallToolResult:
    return CallToolResult(content=[TextContent(type='text', text=text)], isError=error)


async def bounded_output(stream: ByteReceiveStream) -> str:
    output = bytearray()
    async for chunk in stream:
        if len(output) + len(chunk) > MAX_OUTPUT_BYTES:
            raise OutputLimitError
        output.extend(chunk)
    return output.decode('utf-8', errors='replace')


async def run_command(executable: Path, args: list[str], cwd: Path, *,
                      success_codes: tuple[int, ...] = (0,), empty_output: bool = False,
                      env: dict[str, str] | None = None) -> CallToolResult:
    try:
        process = await open_process(
            [str(executable), *args], cwd=cwd, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            env=env,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0,
        )
    except OSError:
        return text_result('Command could not start.', error=True)

    async with process:
        readers = [asyncio.create_task(bounded_output(stream)) for stream in (process.stdout, process.stderr)]
        try:
            async with asyncio.timeout(TIMEOUT_SECONDS):
                stdout, stderr = await asyncio.gather(*readers)
                status = await process.wait()
        except OutputLimitError:
            return text_result('Command output exceeded the limit.', error=True)
        except TimeoutError:
            return text_result(f'Command exceeded {TIMEOUT_SECONDS} seconds.', error=True)
        finally:
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            for reader in readers:
                reader.cancel()
            await asyncio.gather(*readers, return_exceptions=True)

    output = '\n'.join(filter(None, (stdout, stderr)))
    if status not in success_codes:
        return text_result(f'Exit code {status}\n{output}', error=True)
    return text_result(output if output or empty_output else 'Completed successfully.')


def git_diff_args(path: str, staged: bool) -> list[str]:
    args = ['diff', '--no-ext-diff', '--no-textconv', '--no-color', '--ignore-submodules=all']
    if staged:
        args.append('--cached')
    return [*args, '--', path]


async def run_git_readonly(executable: Path, args: list[str], cwd: Path, *, empty_output: bool = False) -> CallToolResult:
    if not (cwd / '.git').exists():
        return text_result('Select a Git repository root as the workspace.', error=True)
    base = ['--no-pager', '--no-optional-locks', '--literal-pathspecs', '--git-dir=.git', '--work-tree=.',
            '-c', 'core.fsmonitor=false', '-c', 'submodule.recurse=false']
    env = {key: value for key, value in os.environ.items() if not key.upper().startswith('GIT_')}
    env['GIT_NO_LAZY_FETCH'] = '1'
    # A working-tree query can invoke a configured clean filter through .gitattributes.
    result = await run_command(executable, [*base, 'config', '--null', '--name-only', '--get-regexp',
                               r'^filter\..*\.(clean|smudge|process|required)$'], cwd,
                               success_codes=(0, 1), empty_output=True, env=env)
    if result.isError:
        return result
    for key in result.content[0].text.split('\0'):
        if key.startswith('filter.'):
            base.extend(('-c', f'{key}={"false" if key.endswith(".required") else ""}'))
    return await run_command(executable, [*base, *args], cwd, empty_output=empty_output, env=env)
