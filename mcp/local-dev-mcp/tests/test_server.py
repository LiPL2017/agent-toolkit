import asyncio
import base64
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from pydantic import SecretStr


PORT = 8765
ISSUER = 'https://mcp.example.com'
CLIENT_ID = 'gemini-dev'
CLIENT_SECRET = 'test-fixture-not-a-deployed-secret-' * 2
CALLBACK = 'https://oauth-redirect.googleusercontent.com/r/example-mcp'
VERIFIER = 'a' * 43
CHALLENGE = base64.urlsafe_b64encode(hashlib.sha256(VERIFIER.encode()).digest()).rstrip(b'=').decode()


def config_data(project):
    return {
        'publicUrl': f'{ISSUER}/mcp', 'oauthClientId': CLIENT_ID,
        'oauthClientSecret': CLIENT_SECRET, 'workspace': str(project), 'port': PORT,
    }


class ConfigTests(unittest.TestCase):
    def test_command_rules_match_legacy_prefixes_and_git_global_options(self):
        from local_dev_mcp.permissions import PermissionConfig

        policy = PermissionConfig(allow=['Bash(git:*)'], deny=['Bash(git:push)']).policy()
        self.assertEqual(policy.decision('run_task', command=('git', 'status')), 'allow')
        self.assertEqual(policy.decision('run_task', command=('git', '-C', 'repo', 'push', 'origin')), 'deny')
        self.assertEqual(policy.decision('run_task', command=('git', 'diff', '--', 'push')), 'allow')

    def test_file_patterns_respect_root_and_directory_depth(self):
        from local_dev_mcp.permissions import PermissionConfig

        policy = PermissionConfig(allow=['Read(./*)', 'Write(./src/**)']).policy()
        self.assertEqual(policy.decision('read_file', path='README.md'), 'allow')
        self.assertIsNone(policy.decision('read_file', path='src/main.py'))
        self.assertEqual(policy.decision('write_file', path='src/sub/main.py'), 'allow')
        self.assertIsNone(policy.decision('write_file', path='other/src/main.py'))

    def test_search_approval_covers_only_the_matching_rule(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.workspace import Workspace

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder).resolve()
            for name in ('public.txt', 'protected.txt'):
                (root / name).touch()
            policy = PermissionConfig(allow=['Read'], ask=['Read(./protected.txt)', 'Read']).policy()
            with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='y') as prompt:
                self.assertEqual(Workspace(root, policy).find('.', '', 60), ['public.txt'])
            prompt.assert_called_once()

    def test_startup_workspace_overrides_configured_path(self):
        from local_dev_mcp.config import load_config

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            selected_project = base / 'selected project'
            selected_project.mkdir()
            path = base / 'config.json'
            config = config_data(base / 'missing-project')
            path.write_text(json.dumps(config), encoding='utf-8')

            self.assertEqual(load_config(path, workspace=selected_project).root, selected_project.resolve())
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), config)

            config.pop('workspace')
            path.write_text(json.dumps(config), encoding='utf-8')
            self.assertEqual(load_config(path, workspace=selected_project).root, selected_project.resolve())

    def test_missing_workspace_reports_the_setting_to_fix(self):
        from local_dev_mcp.config import load_config

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            path = base / 'config.json'
            path.write_text(json.dumps(config_data(base / 'missing-project')), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'workspace directory does not exist.*missing-project'):
                load_config(path)

    def test_config_requires_oauth_credentials_and_a_separate_location(self):
        from local_dev_mcp.config import load_config

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            project = base / 'project'
            project.mkdir()
            config = config_data(project)
            config.pop('port')
            config['publicUrl'] = 'https://mcp.example.com:443/mcp'
            path = base / 'config.json'
            path.write_text(json.dumps(config), encoding='utf-8-sig')
            loaded = load_config(path)
            self.assertEqual(loaded.oauth_client_id, CLIENT_ID)
            self.assertEqual(loaded.public_url, f'{ISSUER}/mcp')
            self.assertEqual(loaded.port, PORT)
            self.assertEqual(loaded.tasks, {})

            exposed = project / 'config.json'
            exposed.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'outside the editable workspace'):
                load_config(exposed)

            config.pop('oauthClientSecret')
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'oauthClientSecret'):
                load_config(path)


class ServerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        from local_dev_mcp.config import load_config
        from local_dev_mcp.server import create_app

        base = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.project = base / 'project'
        (self.project / 'src').mkdir(parents=True)
        (self.project / 'src/example.txt').write_text('original', encoding='utf-8')
        (self.project / '.env').write_text('secret', encoding='utf-8')
        self.outside = base / 'outside'
        self.outside.mkdir()
        (self.outside / 'outside.txt').write_text('outside', encoding='utf-8')
        os.link(self.outside / 'outside.txt', self.project / 'linked.txt')
        link = self.project / 'outside'
        if os.name == 'nt':
            import _winapi

            _winapi.CreateJunction(str(self.outside), str(link))
            self.addCleanup(link.rmdir)
        else:
            link.symlink_to(self.outside, target_is_directory=True)

        git = shutil.which('git')
        self.assertIsNotNone(git, 'Install Git to run the integration tests.')
        subprocess.run([git, 'init', '--quiet'], cwd=self.project, check=True)
        subprocess.run([git, '-c', f'core.excludesFile={base / "git-ignore"}', 'add', '--', 'src/example.txt'],
                       cwd=self.project, check=True)
        config = config_data(self.project)
        config.update(gitExecutable=git, tasks={
            'test': {'executable': sys.executable, 'args': ['-c', 'import sys; sys.stdout.buffer.write(open("src/example.txt", "rb").read())']},
            'fail': {'executable': sys.executable, 'args': ['-c', 'import sys; sys.exit("failing check")']},
            'verbose': {'executable': sys.executable, 'args': ['-c', 'import sys; sys.stdout.buffer.write(b"a" * (16 * 1024 * 1024))']},
        })
        config_path = base / 'config.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        self.config = load_config(config_path)
        self.app = create_app(self.config)

    def http_client(self):
        return httpx.AsyncClient(transport=httpx.ASGITransport(app=self.app),
                                 base_url=f'http://127.0.0.1:{PORT}')

    def authorization_params(self, **changes):
        return {'client_id': CLIENT_ID, 'redirect_uri': CALLBACK, 'response_type': 'code',
                'code_challenge': CHALLENGE, 'code_challenge_method': 'S256', 'state': 'client-state',
                'resource': f'{ISSUER}/mcp', **changes}

    async def authorize(self, client):
        response = await client.get('/authorize', params=self.authorization_params())
        self.assertEqual(response.status_code, 302, response.text)
        location = response.headers['location']
        self.assertEqual(location.split('?')[0], CALLBACK)
        query = parse_qs(urlsplit(location).query)
        self.assertEqual(query['state'], ['client-state'])
        return query['code'][0]

    def token_form(self, **changes):
        return {'client_id': CLIENT_ID, 'client_secret': CLIENT_SECRET, **changes}

    async def token(self, client):
        code = await self.authorize(client)
        response = await client.post('/token', data=self.token_form(grant_type='authorization_code',
                                     code=code, code_verifier=VERIFIER, redirect_uri=CALLBACK))
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    async def test_request_log_records_mcp_results_and_oauth_metadata(self):
        (self.project / 'src/large.txt').write_text('a' * 5000 + 'end of large result', encoding='utf-8')
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            with self.assertLogs('uvicorn.error', level='INFO') as logs:
                tokens = await self.token(client)
                headers = {'Authorization': f'Bearer {tokens["access_token"]}',
                           'Accept': 'application/json, text/event-stream'}
                for request_id, path in enumerate(('src/example.txt', 'src/large.txt', 'missing.txt'), start=1):
                    response = await client.post('/mcp', headers=headers, json={
                        'jsonrpc': '2.0', 'id': request_id, 'method': 'tools/call',
                        'params': {'name': 'read_file', 'arguments': {'path': path}},
                    })
                    self.assertEqual(response.status_code, 200, response.text)

        prefix = 'Request '
        authorize, token, read, large, failed = [
            json.loads(message.removeprefix(prefix)) for record in logs.records
            if (message := record.getMessage()).startswith(prefix)
        ]
        for entry, method, route, status in ((authorize, 'GET', '/authorize', 302),
                                             (token, 'POST', '/token', 200),
                                             (read, 'POST', '/mcp', 200)):
            self.assertEqual((entry['method'], entry['route'], entry['status']), (method, route, status))
            self.assertGreaterEqual(entry['duration_ms'], 0)
        for entry in (authorize, token):
            self.assertEqual(set(entry), {'method', 'route', 'status', 'duration_ms'})
        self.assertEqual((read['mcp_method'], read['tool'], read['id']), ('tools/call', 'read_file', 1))
        self.assertEqual(read['result']['content'][0]['text'], 'original')
        self.assertTrue(large['response_truncated'])
        self.assertNotIn('end of large result', large['response_preview'])
        self.assertTrue(failed['result']['isError'])
        output = '\n'.join(logs.output)
        for secret in (CLIENT_SECRET, tokens['access_token'], tokens['refresh_token']):
            self.assertNotIn(secret, output)

    async def test_oauth_discovery_and_request_boundaries(self):
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            response = await client.post('/mcp', content='invalid body')
            self.assertEqual(response.status_code, 401)
            self.assertIn(f'{ISSUER}/.well-known/oauth-protected-resource/mcp', response.headers['www-authenticate'])
            response = await client.get('/.well-known/oauth-protected-resource/mcp')
            self.assertEqual(response.json()['resource'], f'{ISSUER}/mcp')
            response = await client.get('/.well-known/oauth-authorization-server')
            self.assertEqual(response.json()['token_endpoint'], f'{ISSUER}/token')
            self.assertEqual(response.json()['token_endpoint_auth_methods_supported'], ['client_secret_post'])
            self.assertNotIn('registration_endpoint', response.json())
            response = await client.post('/mcp', headers={'Authorization': 'Bearer invalid'})
            self.assertEqual(response.status_code, 401)

            valid = (await self.token(client))['access_token']
            headers = {'Authorization': f'Bearer {valid}'}
            for extra in [{'Origin': 'https://other.example'}, {'Host': 'other.example'}]:
                response = await client.get('/mcp', headers=headers | extra)
                self.assertEqual(response.status_code, 403)
            response = await client.get('/mcp', headers=headers | {'Host': 'mcp.example.com'})
            self.assertEqual(response.status_code, 405)
            self.assertEqual(response.headers['Allow'], 'POST')
            response = await client.post('/mcp', content=b' ' * (1024 * 1024 + 1), headers=headers | {
                'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream',
            })
            self.assertEqual(response.status_code, 413)

    async def test_fixed_client_authorizes_without_login_and_rotates_tokens(self):
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            for redirect in ['https://example.net/r/app', 'https://oauth-redirect.googleusercontent.com/other/app',
                             'https://oauth-redirect.googleusercontent.com/r/app?next=https://example.net']:
                response = await client.get('/authorize', params=self.authorization_params(redirect_uri=redirect))
                self.assertEqual(response.status_code, 400)
            code = await self.authorize(client)
            form = self.token_form(grant_type='authorization_code', code=code,
                                   code_verifier=VERIFIER, redirect_uri=CALLBACK)
            response = await client.post('/token', data=form | {'client_secret': 'wrong'})
            self.assertEqual(response.status_code, 401)
            response = await client.post('/token', data=form | {'code_verifier': 'b' * 43})
            self.assertEqual(response.json()['error'], 'invalid_grant')
            response = await client.post('/token', data=form)
            self.assertEqual(response.status_code, 200)
            tokens = response.json()
            response = await client.post('/token', data=form)
            self.assertEqual(response.json()['error'], 'invalid_grant')
            refresh = self.token_form(grant_type='refresh_token', refresh_token=tokens['refresh_token'])
            response = await client.post('/token', data=refresh)
            self.assertEqual(response.status_code, 200)
            new = response.json()
            self.assertNotEqual(new['refresh_token'], tokens['refresh_token'])
            response = await client.post('/token', data=refresh)
            self.assertEqual(response.json()['error'], 'invalid_grant')
            response = await client.post('/mcp', headers={'Authorization': f"Bearer {tokens['access_token']}"})
            self.assertEqual(response.status_code, 401)
            response = await client.post('/revoke', data=self.token_form(token=new['refresh_token']))
            self.assertEqual(response.status_code, 200)
            response = await client.post('/mcp', headers={'Authorization': f"Bearer {new['access_token']}"})
            self.assertEqual(response.status_code, 401)

    async def test_saved_tokens_survive_restart_and_expire_on_credential_change(self):
        from local_dev_mcp.server import create_app

        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            tokens = await self.token(client)

        self.app = create_app(self.config)
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            response = await client.post('/token', data=self.token_form(grant_type='refresh_token',
                                         refresh_token=tokens['refresh_token']))
            self.assertEqual(response.status_code, 200)
            renewed = response.json()

        new_secret = SecretStr('a-different-configured-client-secret' * 2)
        self.app = create_app(self.config.model_copy(update={'oauth_client_secret': new_secret}))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            response = await client.post('/mcp', headers={'Authorization': f"Bearer {renewed['access_token']}"})
            self.assertEqual(response.status_code, 401)

    async def test_authenticated_mcp_tools(self):
        from local_dev_mcp.server import create_app

        self.app = create_app(self.config.model_copy(update={
            'allowed_tools': {'find_files', 'read_file', 'write_file', 'git_diff', 'run_task'},
        }))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    tools = await mcp.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools},
                                     {'find_files', 'read_file', 'write_file', 'git_diff', 'run_task'})
                    result = await mcp.call_tool('find_files', {'query': '.txt'})
                    self.assertEqual(json.loads(result.content[0].text), ['src/example.txt'])
                    for path in ['../outside/outside.txt', '.env', 'linked.txt', 'outside/outside.txt', 'src/example.txt:stream']:
                        result = await mcp.call_tool('read_file', {'path': path})
                        self.assertTrue(result.isError, path)
                    result = await mcp.call_tool('read_file', {'path': 'src/example.txt'})
                    self.assertEqual(result.content[0].text, 'original')
                    result = await mcp.call_tool('write_file', {'path': 'src/example.txt', 'content': '更新\r\n'})
                    self.assertFalse(result.isError)
                    self.assertEqual((self.project / 'src/example.txt').read_bytes(), '更新\r\n'.encode())
                    result = await mcp.call_tool('write_file', {'path': 'outside/outside.txt', 'content': 'blocked'})
                    self.assertTrue(result.isError)
                    self.assertEqual((self.outside / 'outside.txt').read_bytes(), b'outside')
                    result = await mcp.call_tool('write_file', {'path': 'src/new.txt', 'content': 'new'})
                    self.assertFalse(result.isError)
                    self.assertEqual((self.project / 'src/new.txt').read_bytes(), b'new')
                    for staged, line in [(False, '+更新'), (True, '+original')]:
                        result = await mcp.call_tool('git_diff', {'path': 'src/example.txt', 'staged': staged})
                        self.assertIn(line, result.content[0].text)
                    result = await mcp.call_tool('run_task', {'name': 'test'})
                    self.assertFalse(result.isError)
                    self.assertEqual(result.content[0].text.strip(), '更新')
                    for name, message in [('unconfigured', ''), ('fail', 'failing check'), ('verbose', 'exceeded')]:
                        async with asyncio.timeout(5):
                            result = await mcp.call_tool('run_task', {'name': name})
                        self.assertTrue(result.isError, name)
                        self.assertIn(message, result.content[0].text)

    async def test_bash_supports_workspace_queries_and_read_only_git(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.server import create_app

        self.app = create_app(self.config.model_copy(update={'permissions': PermissionConfig(
            allow=['Read', 'Bash(cat:*)', 'Bash(ls:*)', 'Bash(find:*)', 'Bash(grep:*)', 'Bash(git:*)'],
            deny=['Read(./src/private.txt)'],
        )}))
        (self.project / 'src/private.txt').write_text('private', encoding='utf-8')
        (self.project / 'new-dir').mkdir()
        (self.project / 'new-dir/pipes.txt').write_text('one|two', encoding='utf-8')
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    self.assertIn('bash', {tool.name for tool in (await mcp.list_tools()).tools})
                    for command, expected in [
                        ('ls src', 'example.txt'),
                        ('find src -type f -name "*.txt"', 'src/example.txt'),
                        ('cat "src/example.txt"', 'original'),
                        ("grep -n -F 'origin' src/example.txt", '1:original'),
                        ("grep -F '|' new-dir/pipes.txt", 'one|two'),
                        ('git status --short', 'A  src/example.txt'),
                        ('git status --short', '?? new-dir/pipes.txt'),
                        ('git diff --staged -- src/example.txt', '+original'),
                    ]:
                        result = await mcp.call_tool('bash', {'command': command})
                        self.assertFalse(result.isError, result.content[0].text)
                        self.assertIn(expected, result.content[0].text)
                        self.assertNotIn('private.txt', result.content[0].text)
                    for command in ['pwd', 'cat src/private.txt', 'cat ../outside/outside.txt',
                                    'cat src/example.txt > out.txt', 'rm -rf src', 'git -C . push',
                                    'find . -delete', 'git log --output=out.txt']:
                        result = await mcp.call_tool('bash', {'command': command})
                        self.assertTrue(result.isError, command)
                    result = await mcp.call_tool('bash', {'command': 'cat src/missing.txt'})
                    self.assertIn('Workspace path was not found', result.content[0].text)
                    self.assertNotIn(str(self.project), result.content[0].text)
                    self.assertEqual((self.project / 'src/example.txt').read_text(encoding='utf-8'), 'original')
                    self.assertFalse((self.project / 'out.txt').exists())
                    subprocess.run([self.config.git_executable, '-c', f'core.hooksPath={self.outside / "no-hooks"}',
                                    '-c', 'user.name=MCP Fixture', '-c', 'user.email=mcp@example.invalid',
                                    'commit', '--no-gpg-sign', '-m', 'Bash fixture commit'],
                                   cwd=self.project, check=True, stdout=subprocess.DEVNULL)
                    result = await mcp.call_tool('bash', {'command': 'git log --oneline -n 1'})
                    self.assertFalse(result.isError, result.content[0].text)
                    self.assertIn('Bash fixture commit', result.content[0].text)
                    result = await mcp.call_tool('bash', {'command': 'git branch --show-current'})
                    self.assertFalse(result.isError, result.content[0].text)
                    self.assertTrue(result.content[0].text.strip())

    async def test_git_query_runs_with_repository_filters_disabled(self):
        from local_dev_mcp.commands import run_git_readonly

        executable = self.config.git_executable
        subprocess.run([executable, 'config', 'filter.fixture.clean', 'missing-filter-program-for-local-test'],
                       cwd=self.project, check=True)
        subprocess.run([executable, 'config', 'filter.fixture.required', 'true'], cwd=self.project, check=True)
        (self.project / '.gitattributes').write_text('src/example.txt filter=fixture\n', encoding='utf-8')
        (self.project / 'src/example.txt').write_text('modified since staging', encoding='utf-8')
        result = await run_git_readonly(executable, ['status', '--short', '--ignore-submodules=all'], self.project)
        self.assertFalse(result.isError, result.content[0].text)
        self.assertIn('AM src/example.txt', result.content[0].text)

    async def test_tool_allowlist_limits_discovery_and_direct_calls(self):
        from local_dev_mcp.server import create_app

        for allowed, blocked_tool, arguments in [
            (None, 'run_task', {'name': 'test'}),
            ({'read_file'}, 'write_file', {'path': 'src/example.txt', 'content': 'blocked'}),
        ]:
            with self.subTest(blocked_tool=blocked_tool):
                if allowed is not None:
                    self.app = create_app(self.config.model_copy(update={'allowed_tools': allowed}))
                async with self.app.router.lifespan_context(self.app), self.http_client() as client:
                    token = (await self.token(client))['access_token']
                    client.headers.update({'Authorization': f'Bearer {token}',
                                           'Accept': 'application/json, text/event-stream'})
                    listing = await client.post('/mcp', json={'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'})
                    self.assertEqual(listing.status_code, 200)
                    tools = listing.json()['result']['tools']
                    self.assertEqual({tool['name'] for tool in tools},
                                     allowed if allowed is not None else {'find_files', 'read_file', 'write_file'})
                    response = await client.post('/mcp', json={'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                                                              'params': {'name': blocked_tool, 'arguments': arguments}})
                    self.assertEqual(response.status_code, 200)
                    self.assertTrue(response.json()['result']['isError'])
                    self.assertEqual((self.project / 'src/example.txt').read_text(encoding='utf-8'), 'original')

    async def test_permission_rules_apply_to_paths_and_approval(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.server import create_app

        rules = PermissionConfig(
            allow=['Read', 'Write(./src/**)'], deny=['Read(./src/blocked*.txt)'],
            ask=['Write(./src/needs-review.txt)', 'Write(./src/blocked.txt)'],
        )
        (self.project / 'src/blocked.txt').write_text('private', encoding='utf-8')
        self.app = create_app(self.config.model_copy(update={'permissions': rules}))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    result = await mcp.call_tool('find_files', {'path': 'src'})
                    self.assertEqual(json.loads(result.content[0].text), ['src/example.txt'])
                    result = await mcp.call_tool('read_file', {'path': 'src/blocked.txt'})
                    self.assertTrue(result.isError)
                    missing = await mcp.call_tool('read_file', {'path': 'src/blocked-missing.txt'})
                    self.assertEqual(missing.content[0].text, result.content[0].text)
                    for path in ['src/blocked.txt', 'outside-scope.txt']:
                        result = await mcp.call_tool('write_file', {'path': path, 'content': 'denied'})
                        self.assertTrue(result.isError)
                    with patch('sys.stdin.isatty', return_value=False):
                        result = await mcp.call_tool('write_file', {'path': 'src/needs-review.txt', 'content': 'review'})
                    self.assertTrue(result.isError)
                    self.assertIn('approval', result.content[0].text.lower())
                    self.assertFalse((self.project / 'src/needs-review.txt').exists())
                    with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='y'):
                        result = await mcp.call_tool('write_file', {'path': 'src/needs-review.txt', 'content': 'approved'})
                    self.assertFalse(result.isError)
                    self.assertEqual((self.project / 'src/needs-review.txt').read_text(encoding='utf-8'), 'approved')
                    result = await mcp.call_tool('write_file', {'path': 'src/allowed.txt', 'content': 'allowed'})
                    self.assertFalse(result.isError)
