import os
import re
import subprocess
import sys
import threading
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

from .request_log import record_permission


Effect = Literal['deny', 'ask', 'allow']
RULE = re.compile(r'([a-zA-Z0-9_*]+)(?:\((.+)\))?')
TOOL_ALIASES = {
    'find_files': ('Read', 'Glob'),
    'search_text': ('Read', 'Grep'),
    'read_file': ('Read',),
    'edit_file': ('Edit', 'Write'),
    'write_file': ('Write', 'Edit'),
    'move_file': ('Edit', 'Write'),
    'delete_file': ('Delete', 'Write'),
    'bash': ('Bash',),
}
GIT_GLOBAL_OPTIONS = {'-C', '-c', '--config-env', '--git-dir', '--work-tree', '--namespace', '--super-prefix', '--attr-source'}
DESTRUCTIVE_PROGRAMS = {'rm', 'del', 'erase', 'rd', 'rmdir', 'remove-item', 'clear-content'}
APPROVAL_LOCK = threading.Lock()


class PermissionDenied(ValueError):
    """A policy rejection that can be shown to the MCP client."""


def command_arguments(executable: Path, args: list[str]) -> tuple[str, ...]:
    name = executable.name.casefold()
    for suffix in ('.exe', '.cmd', '.bat'):
        name = name.removesuffix(suffix)
    return (name, *args)


def git_subcommand(args: tuple[str, ...]) -> tuple[str, ...]:
    index = 1
    while index < len(args) and args[index].startswith('-'):
        index += 2 if args[index] in GIT_GLOBAL_OPTIONS else 1
    return args[index:]


def blocked_command(args: tuple[str, ...]) -> bool:
    return args[0] in DESTRUCTIVE_PROGRAMS or (args[0] == 'git' and git_subcommand(args)[:1] == ('push',))


def path_matches(pattern: str, path: str) -> bool:
    pattern = pattern.replace('\\', '/')
    if pattern.startswith('./'):
        pattern = pattern[2:]
    elif '/' not in pattern:
        pattern = '**/' + pattern
    tokens = {'**/': '(?:.*/)?', '**': '.*', '*': '[^/]*', '?': '[^/]'}
    expression = ''.join(tokens.get(part, re.escape(part)) for part in re.split(r'(\*\*/|\*\*|\*|\?)', pattern))
    return re.fullmatch(expression, path, re.IGNORECASE if os.name == 'nt' else 0) is not None


def command_matches(pattern: str, args: tuple[str, ...]) -> bool:
    prefix, separator, suffix = pattern.partition(':')
    if separator and re.fullmatch(r'[a-zA-Z0-9_.-]+', prefix):
        pattern = f'{prefix} {suffix}' + (' *' if '*' not in suffix else '')
    forms = [subprocess.list2cmdline(args)]
    if args[0] == 'git':
        forms.append(subprocess.list2cmdline(('git', *git_subcommand(args))))
    if os.name == 'nt':
        pattern = pattern.casefold()
        forms = [form.casefold() for form in forms]
    expression = re.escape(pattern).replace(r'\*', '.*')
    return any(
        re.fullmatch(expression, form) or (pattern.endswith(' *') and pattern.count('*') == 1 and form == pattern[:-2])
        for form in forms
    )


def tool_aliases(tool: str, effect: Effect) -> tuple[str, ...]:
    aliases = (tool, *TOOL_ALIASES[tool])
    if effect != 'allow' and tool in ('find_files', 'search_text', 'write_file', 'edit_file', 'move_file', 'delete_file'):
        return (*aliases, 'read_file', 'Read')
    return aliases


@dataclass(frozen=True)
class Rule:
    tool: str
    selector: str | None

    def matches_tool(self, aliases: tuple[str, ...]) -> bool:
        return any(fnmatchcase(alias.casefold(), self.tool.casefold()) for alias in aliases)

    def matches(self, aliases: tuple[str, ...], path: str | None, command: tuple[str, ...] | None) -> bool:
        for alias in aliases:
            if not self.matches_tool((alias,)):
                continue
            if self.selector is None:
                return True
            if alias == 'Bash' and command is not None and command_matches(self.selector, command):
                return True
            if alias != 'Bash' and path is not None and path_matches(self.selector, path):
                return True
        return False


class PermissionConfig(BaseModel):
    model_config = ConfigDict(extra='forbid')

    allow: list[str] = Field(default_factory=list)
    deny: list[str] = Field(default_factory=list)
    ask: list[str] = Field(default_factory=list)

    @field_validator('allow', 'deny', 'ask')
    @classmethod
    def validate_rules(cls, rules: list[str]) -> list[str]:
        if any(RULE.fullmatch(rule) is None for rule in rules):
            raise ValueError('Use permission rules in Tool or Tool(pattern) form.')
        return rules

    def policy(self) -> 'Permissions':
        return Permissions(self)


class Permissions:
    def __init__(self, config: PermissionConfig):
        self.rules: dict[Effect, list[Rule]] = {}
        for effect in ('deny', 'ask', 'allow'):
            self.rules[effect] = [Rule(*RULE.fullmatch(raw).groups()) for raw in getattr(config, effect)]

    def discoverable(self, tool: str) -> bool:
        blocked = any(rule.selector is None and rule.matches_tool(tool_aliases(tool, 'deny'))
                      for rule in self.rules['deny'])
        return not blocked and any(rule.matches_tool(tool_aliases(tool, effect))
                                   for effect in ('ask', 'allow') for rule in self.rules[effect])

    def _match(self, tool: str, path: str | None, command: tuple[str, ...] | None) -> tuple[Effect | None, Rule | None]:
        if command is not None and blocked_command(command):
            return 'deny', None
        for effect, rules in self.rules.items():
            aliases = tool_aliases(tool, effect)
            for rule in rules:
                if rule.matches(aliases, path, command):
                    return effect, rule
        return None, None

    def decision(self, tool: str, *, path: str | None = None, command: tuple[str, ...] | None = None,
                 approval: Rule | None = None) -> Effect | None:
        effect, rule = self._match(tool, path, command)
        return 'allow' if effect == 'ask' and rule is approval else effect

    def require(self, tool: str, *, path: str | None = None, command: tuple[str, ...] | None = None) -> Rule | None:
        decision, rule = self._match(tool, path, command)
        if decision == 'allow':
            record_permission('allow')
            return None
        if decision == 'ask':
            if sys.stdin is not None and sys.stdin.isatty():
                with APPROVAL_LOCK:
                    try:
                        answer = input(f'Approve MCP {tool} for {path or command!r}? [y/N] ')
                    except EOFError:
                        answer = ''
                    if answer.strip().casefold() == 'y':
                        record_permission('ask:approved')
                        return rule
            record_permission('ask:denied')
            raise PermissionDenied(f'{tool} requires approval in the local console.')
        record_permission('deny')
        raise PermissionDenied(f'Permission denied for {tool}.')
