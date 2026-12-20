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
        self.assertEqual(policy.decision('bash', command=('git', 'status')), 'allow')
        self.assertEqual(policy.decision('bash', command=('git', '-C', 'repo', 'push', 'origin')), 'deny')
        self.assertEqual(policy.decision('bash', command=('git', 'diff', '--', 'push')), 'allow')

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

            exposed = project / 'config.json'
            exposed.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'outside the editable workspace'):
                load_config(exposed)

            config.pop('oauthClientSecret')
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'oauthClientSecret'):
                load_config(path)

    def test_audit_log_must_stay_outside_workspace(self):
        from local_dev_mcp.config import load_config

        with tempfile.TemporaryDirectory() as folder:
            base = Path(folder)
            project = base / 'project'
            project.mkdir()
            config = config_data(project)
            config['auditLog'] = 'logs/audit.jsonl'
            path = base / 'config.json'
            path.write_text(json.dumps(config), encoding='utf-8')
            loaded = load_config(path)
            self.assertEqual(loaded.audit_log, (base / 'logs/audit.jsonl').resolve())

            config['auditLog'] = str(project / 'audit.jsonl')
            path.write_text(json.dumps(config), encoding='utf-8')
            with self.assertRaisesRegex(ValueError, 'audit log outside the editable workspace'):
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
        config.update(gitExecutable=git)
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
            self.assertIn('ts', entry)
        for entry in (authorize, token):
            self.assertEqual(set(entry) - {'source'}, {'ts', 'method', 'route', 'status', 'duration_ms'})
        self.assertEqual((read['mcp_method'], read['tool'], read['id']), ('tools/call', 'read_file', 1))
        self.assertEqual(read['args'], {'path': 'src/example.txt'})
        self.assertEqual(read['permission'], 'allow')
        self.assertFalse(read['is_error'])
        self.assertGreater(read['response_bytes'], 0)
        self.assertEqual(read['result']['content'][0]['text'], 'original')
        self.assertTrue(large['response_truncated'])
        self.assertGreater(large['response_bytes'], 4096)
        self.assertNotIn('end of large result', large['response_preview'])
        self.assertTrue(failed['is_error'])
        self.assertTrue(failed['result']['isError'])
        output = '\n'.join(logs.output)
        for secret in (CLIENT_SECRET, tokens['access_token'], tokens['refresh_token']):
            self.assertNotIn(secret, output)

    async def test_request_log_covers_audit_file_bash_start_block_reason_and_sanitization(self):
        from local_dev_mcp.config import load_config
        from local_dev_mcp.server import create_app

        # 构造一个最小合法 1x1 PNG 图片
        png_bytes = base64.b64decode(
            'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+X2dIAAAAASUVORK5CYII='
        )
        (self.project / 'src/pixel.png').write_bytes(png_bytes)

        base = self.config.oauth_database.parent
        audit_path = base / 'audit' / 'requests.jsonl'
        config = config_data(self.project)
        config.update(
            gitExecutable=str(self.config.git_executable),
            auditLog=str(audit_path),
            permissions={
                'allow': ['Read', 'Write', 'Bash(git:status)'],
                'deny': [],
                'ask': ['Delete'],
            },
        )
        config_path = base / 'audit-config.json'
        config_path.write_text(json.dumps(config), encoding='utf-8')
        app = create_app(load_config(config_path))

        async with app.router.lifespan_context(app), httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=f'http://127.0.0.1:{PORT}'
        ) as client:
            with self.assertLogs('uvicorn.error', level='INFO') as logs:
                tokens = await self.token(client)
                headers = {
                    'Authorization': f'Bearer {tokens["access_token"]}',
                    'Accept': 'application/json, text/event-stream',
                    'CF-Connecting-IP': '203.0.113.10',
                    'CF-Ray': 'abc123-NRT',
                }
                # 1. tools/list 应精简为工具名列表
                resp = await client.post('/mcp', headers=headers, json={
                    'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list',
                })
                self.assertEqual(resp.status_code, 200)
                # 2. write_file 入参摘要只记录字节数，不记录敏感正文
                secret_body = 'TOP_SECRET_FILE_BODY_NOT_IN_LOG'
                resp = await client.post('/mcp', headers=headers, json={
                    'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
                    'params': {'name': 'write_file', 'arguments': {'path': 'src/new.txt', 'content': secret_body}},
                })
                self.assertEqual(resp.status_code, 200)
                # 3. read_file 图片应脱敏 base64
                resp = await client.post('/mcp', headers=headers, json={
                    'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                    'params': {'name': 'read_file', 'arguments': {'path': 'src/pixel.png'}},
                })
                self.assertEqual(resp.status_code, 200)
                # 4. bash 应记录 RequestStart 和 command
                resp = await client.post('/mcp', headers=headers, json={
                    'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call',
                    'params': {'name': 'bash', 'arguments': {'command': 'git status --short'}},
                })
                self.assertEqual(resp.status_code, 200)
                # 5. delete_file 触发 ask（非 TTY 被拒绝 -> ask:denied）
                resp = await client.post('/mcp', headers=headers, json={
                    'jsonrpc': '2.0', 'id': 5, 'method': 'tools/call',
                    'params': {'name': 'delete_file', 'arguments': {'path': 'src/new.txt'}},
                })
                self.assertEqual(resp.status_code, 200)
                # 6. 非法 Origin 触发 403 并记录 block_reason
                resp = await client.post('/mcp', headers=headers | {'Origin': 'https://evil.example'})
                self.assertEqual(resp.status_code, 403)

        starts = [
            json.loads(msg.removeprefix('RequestStart '))
            for record in logs.records
            if (msg := record.getMessage()).startswith('RequestStart ')
        ]
        self.assertEqual(len(starts), 1)
        self.assertEqual(starts[0]['tool'], 'bash')
        self.assertEqual(starts[0]['args'], {'command': 'git status --short'})

        entries = [
            json.loads(msg.removeprefix('Request '))
            for record in logs.records
            if (msg := record.getMessage()).startswith('Request ')
        ]
        by_id = {e['id']: e for e in entries if 'id' in e}

        # tools/list 精简
        self.assertIsInstance(by_id[1]['result']['tools'], list)
        self.assertIn('read_file', by_id[1]['result']['tools'])
        self.assertEqual(by_id[1]['source']['cf_ip'], '203.0.113.10')
        self.assertEqual(by_id[1]['source']['cf_ray'], 'abc123-NRT')

        # write_file 入参摘要
        self.assertEqual(by_id[2]['args'], {'path': 'src/new.txt', 'content_bytes': len(secret_body)})
        self.assertEqual(by_id[2]['permission'], 'allow')
        self.assertNotIn(secret_body, json.dumps(by_id[2]))

        # 图片 base64 脱敏
        image_item = by_id[3]['result']['content'][0]
        self.assertTrue(image_item['data'].startswith('<image/png,'))

        # bash 记录
        self.assertEqual(by_id[4]['args'], {'command': 'git status --short'})
        self.assertEqual(by_id[4]['permission'], 'allow')
        self.assertFalse(by_id[4]['is_error'])

        # ask:denied 记录
        self.assertEqual(by_id[5]['args'], {'path': 'src/new.txt'})
        self.assertEqual(by_id[5]['permission'], 'ask:denied')
        self.assertTrue(by_id[5]['is_error'])

        # 403 block_reason
        blocked = [e for e in entries if e['status'] == 403][0]
        self.assertEqual(blocked['block_reason'], 'invalid_origin')

        # JSONL 审计文件落盘且无密钥泄露
        audit_lines = audit_path.read_text(encoding='utf-8').splitlines()
        self.assertEqual(len(audit_lines), len(entries))
        audit_text = audit_path.read_text(encoding='utf-8')
        for secret in (CLIENT_SECRET, tokens['access_token'], tokens['refresh_token'], secret_body):
            self.assertNotIn(secret, audit_text)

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
            'allowed_tools': {'find_files', 'read_file', 'write_file', 'bash'},
        }))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    tools = await mcp.list_tools()
                    self.assertEqual({tool.name for tool in tools.tools},
                                     {'find_files', 'read_file', 'write_file', 'bash'})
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
                    for command, line in [('git diff -- src/example.txt', '+更新'), ('git diff --staged -- src/example.txt', '+original')]:
                        result = await mcp.call_tool('bash', {'command': command})
                        self.assertIn(line, result.content[0].text)
                    result = await mcp.call_tool('bash', {
                        'command': 'python -c "import sys; sys.stdout.buffer.write(open(\'src/example.txt\', \'rb\').read())"',
                    })
                    self.assertFalse(result.isError, result.content[0].text)
                    self.assertEqual(result.content[0].text.strip(), '更新')
                    for command, message in [
                        ('python -c "import sys; sys.exit(\'failing check\')"', 'failing check'),
                        ('python -c "import sys; sys.stdout.buffer.write(b\'a\' * (16 * 1024 * 1024))"', 'exceeded'),
                    ]:
                        async with asyncio.timeout(5):
                            result = await mcp.call_tool('bash', {'command': command})
                        self.assertTrue(result.isError, command)
                        self.assertIn(message, result.content[0].text)

    async def test_bash_runs_allowed_commands_and_enforces_boundaries(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.server import create_app

        self.app = create_app(self.config.model_copy(update={'permissions': PermissionConfig(
            allow=['Read', 'Bash(python -c *)', 'Bash(git:*)'],
            deny=['Bash(git:push)'],
            ask=['Bash(python -m *)'],
        )}))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    self.assertIn('bash', {tool.name for tool in (await mcp.list_tools()).tools})
                    for command, expected in [
                        ('python -c "print(open(\'src/example.txt\').read())"', 'original'),
                        ('git status --short', 'A  src/example.txt'),
                        ('git diff --staged -- src/example.txt', '+original'),
                    ]:
                        result = await mcp.call_tool('bash', {'command': command})
                        self.assertFalse(result.isError, result.content[0].text)
                        self.assertIn(expected, result.content[0].text)
                    for command in [
                        'python -c "print(1)" > out.txt',
                        'python -c "print(1)" | more',
                        'rm -rf src',
                        'git -C . push',
                        './local.exe',
                    ]:
                        result = await mcp.call_tool('bash', {'command': command})
                        self.assertTrue(result.isError, command)
                    with patch('sys.stdin.isatty', return_value=False):
                        denied = await mcp.call_tool('bash', {'command': 'python -m platform'})
                    self.assertTrue(denied.isError)
                    self.assertIn('approval', denied.content[0].text.lower())
                    with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='y'):
                        approved = await mcp.call_tool('bash', {'command': 'python -m platform'})
                    self.assertFalse(approved.isError, approved.content[0].text)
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
            (None, 'bash', {'command': 'git status'}),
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
                    self.assertEqual(
                        {tool['name'] for tool in tools},
                        allowed if allowed is not None else {
                            'find_files', 'search_text', 'read_file', 'edit_file', 'write_file', 'move_file', 'delete_file',
                        },
                    )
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

    async def test_edit_file_and_nested_write_file(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.server import create_app

        rules = PermissionConfig(
            allow=['Read', 'Edit(./src/**)', 'Write(./src/**)'],
            deny=['Read(./src/blocked.txt)'],
            ask=['Write(./src/review/**)'],
        )
        (self.project / 'src/blocked.txt').write_text('secret\n', encoding='utf-8')
        (self.project / 'src/crlf.txt').write_bytes(b'alpha\r\nbeta\r\nalpha\r\n')
        self.app = create_app(self.config.model_copy(update={'permissions': rules}))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    # write_file 自动创建多层父目录
                    result = await mcp.call_tool('write_file', {'path': 'src/nested/deep/app.py', 'content': 'x = 1\ny = 2\n'})
                    self.assertFalse(result.isError, result.content[0].text)
                    self.assertEqual((self.project / 'src/nested/deep/app.py').read_text(encoding='utf-8'), 'x = 1\ny = 2\n')

                    # 未批准或被拒绝的写入不得提前创建父目录
                    with patch('sys.stdin.isatty', return_value=False):
                        denied = await mcp.call_tool('write_file', {'path': 'src/review/sub/file.txt', 'content': 'nope'})
                    self.assertTrue(denied.isError)
                    self.assertFalse((self.project / 'src/review').exists())
                    for bad_path in ('outside/nested/escape.txt', 'src/.git/hooks.txt'):
                        bad = await mcp.call_tool('write_file', {'path': bad_path, 'content': 'nope'})
                        self.assertTrue(bad.isError, bad_path)

                    # edit_file 单次替换
                    res = await mcp.call_tool('edit_file', {
                        'path': 'src/nested/deep/app.py', 'old_text': 'x = 1', 'new_text': 'x = 42',
                    })
                    self.assertFalse(res.isError, res.content[0].text)
                    self.assertEqual((self.project / 'src/nested/deep/app.py').read_text(encoding='utf-8'), 'x = 42\ny = 2\n')

                    # 多次命中默认拒绝，replace_all=True 时全部替换
                    ambiguous = await mcp.call_tool('edit_file', {
                        'path': 'src/crlf.txt', 'old_text': 'alpha', 'new_text': 'ALPHA',
                    })
                    self.assertTrue(ambiguous.isError)
                    self.assertIn('matched 2 times', ambiguous.content[0].text)
                    all_ok = await mcp.call_tool('edit_file', {
                        'path': 'src/crlf.txt', 'old_text': 'alpha', 'new_text': 'ALPHA', 'replace_all': True,
                    })
                    self.assertFalse(all_ok.isError, all_ok.content[0].text)
                    # 传入 LF 片段编辑 CRLF 文件时保持 CRLF 换行
                    crlf_ok = await mcp.call_tool('edit_file', {
                        'path': 'src/crlf.txt', 'old_text': 'ALPHA\nbeta', 'new_text': 'ONE\nTWO',
                    })
                    self.assertFalse(crlf_ok.isError, crlf_ok.content[0].text)
                    self.assertEqual((self.project / 'src/crlf.txt').read_bytes(), b'ONE\r\nTWO\r\nALPHA\r\n')

                    # 未命中、受限路径、硬链接与目录联接均拒绝
                    for args in [
                        {'path': 'src/crlf.txt', 'old_text': 'missing', 'new_text': 'x'},
                        {'path': 'src/blocked.txt', 'old_text': 'secret', 'new_text': 'x'},
                        {'path': 'linked.txt', 'old_text': 'outside', 'new_text': 'x'},
                        {'path': 'outside/outside.txt', 'old_text': 'outside', 'new_text': 'x'},
                    ]:
                        err = await mcp.call_tool('edit_file', args)
                        self.assertTrue(err.isError, str(args))

    async def test_ranged_read_file_and_search_text(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.server import create_app

        rules = PermissionConfig(allow=['Read'], deny=['Read(./src/private.py)'])
        # 构造超过 128 KiB 的大文件，验证全文读报错但分段读正常
        big_lines = [f'line-{i:04d} ' + ('x' * 70) for i in range(1, 2201)]
        (self.project / 'src/big.log').write_text('\n'.join(big_lines) + '\n', encoding='utf-8')
        (self.project / 'src/code.py').write_text('def Foo():\n    return 123\n# foo_bar = 456\n', encoding='utf-8')
        (self.project / 'src/private.py').write_text('def Foo():\n    return 999\n', encoding='utf-8')
        (self.project / 'src/bin.dat').write_bytes(b'\x00\x01Foo\x02')
        self.app = create_app(self.config.model_copy(update={'permissions': rules}))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    full_err = await mcp.call_tool('read_file', {'path': 'src/big.log'})
                    self.assertTrue(full_err.isError)
                    self.assertIn('start_line', full_err.content[0].text)

                    sliced = await mcp.call_tool('read_file', {'path': 'src/big.log', 'start_line': 1500, 'end_line': 1502})
                    self.assertFalse(sliced.isError, sliced.content[0].text)
                    self.assertEqual(
                        sliced.content[0].text.splitlines(),
                        [f'1500: {big_lines[1499]}', f'1501: {big_lines[1500]}', f'1502: {big_lines[1501]}'],
                    )
                    bad_range = await mcp.call_tool('read_file', {'path': 'src/code.py', 'start_line': 5, 'end_line': 2})
                    self.assertTrue(bad_range.isError)
                    oob = await mcp.call_tool('read_file', {'path': 'src/code.py', 'start_line': 99})
                    self.assertTrue(oob.isError)

                    # search_text: 字面大小写不敏感、正则、glob、单文件、max_results 及权限过滤
                    found = await mcp.call_tool('search_text', {'query': 'foo', 'glob': '*.py'})
                    self.assertFalse(found.isError, found.content[0].text)
                    self.assertIn('src/code.py:1:def Foo():', found.content[0].text)
                    self.assertIn('src/code.py:3:# foo_bar = 456', found.content[0].text)
                    self.assertNotIn('private.py', found.content[0].text)
                    self.assertNotIn('bin.dat', found.content[0].text)

                    cs = await mcp.call_tool('search_text', {'query': 'Foo', 'path': 'src/code.py', 'case_sensitive': True})
                    self.assertFalse(cs.isError, cs.content[0].text)
                    self.assertEqual(cs.content[0].text, 'src/code.py:1:def Foo():')

                    rx = await mcp.call_tool('search_text', {'query': r'return\s+\d+', 'regex': True, 'glob': '*.py'})
                    self.assertFalse(rx.isError, rx.content[0].text)
                    self.assertEqual(rx.content[0].text, 'src/code.py:2:    return 123')

                    capped = await mcp.call_tool('search_text', {'query': 'line-', 'path': 'src/big.log', 'max_results': 2})
                    self.assertFalse(capped.isError, capped.content[0].text)
                    self.assertIn('stopped at 2 matches', capped.content[0].text)

                    bad_rx = await mcp.call_tool('search_text', {'query': '[unclosed', 'regex': True})
                    self.assertTrue(bad_rx.isError)

                    # read_file 读取图片返回原生 ImageContent，并拒绝行号参数
                    png_bytes = b'\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR'
                    (self.project / 'src/preview.png').write_bytes(png_bytes)
                    img = await mcp.call_tool('read_file', {'path': 'src/preview.png'})
                    self.assertFalse(img.isError, str(img.content))
                    self.assertEqual(img.content[0].type, 'image')
                    self.assertEqual(img.content[0].mimeType, 'image/png')
                    self.assertEqual(base64.b64decode(img.content[0].data), png_bytes)
                    img_range = await mcp.call_tool('read_file', {'path': 'src/preview.png', 'start_line': 1})
                    self.assertTrue(img_range.isError)

                    # 超过 1 MiB 的 2K+ PNG 自动缩放到长边 <= 2048 并转为 WebP
                    import io
                    from PIL import Image

                    big_img = Image.frombytes('RGB', (2400, 1600), os.urandom(2400 * 1600 * 3))
                    big_img.save(self.project / 'src/big2k.png', format='PNG', compress_level=1)
                    raw_size = (self.project / 'src/big2k.png').stat().st_size
                    self.assertGreater(raw_size, 1024 * 1024)
                    compressed = await mcp.call_tool('read_file', {'path': 'src/big2k.png'})
                    self.assertFalse(compressed.isError, str(compressed.content))
                    self.assertEqual(compressed.content[0].mimeType, 'image/webp')
                    decoded = base64.b64decode(compressed.content[0].data)
                    self.assertLess(len(decoded), raw_size)
                    with Image.open(io.BytesIO(decoded)) as out_img:
                        self.assertLessEqual(max(out_img.size), 2048)

                    # image_as_text=True 返回压缩后的 WebP data_uri 文本，兼容不支持 ImageContent 的客户端
                    as_text = await mcp.call_tool('read_file', {'path': 'src/big2k.png', 'image_as_text': True})
                    self.assertFalse(as_text.isError, str(as_text.content))
                    self.assertEqual(as_text.content[0].type, 'text')
                    text_payload = json.loads(as_text.content[0].text)
                    self.assertEqual(text_payload['mime'], 'image/webp')
                    self.assertTrue(text_payload['data_uri'].startswith('data:image/webp;base64,'))
                    text_img_bytes = base64.b64decode(text_payload['data_uri'].split(',', 1)[1])
                    self.assertLessEqual(len(text_img_bytes), 96 * 1024)
                    with Image.open(io.BytesIO(text_img_bytes)) as text_img:
                        self.assertLessEqual(max(text_img.size), 1024)

    async def test_move_file_and_delete_file(self):
        from local_dev_mcp.permissions import PermissionConfig
        from local_dev_mcp.server import create_app

        rules = PermissionConfig(
            allow=['Read', 'Edit(./src/**)', 'Write(./src/**)'],
            deny=['Read(./src/blocked.txt)'],
            ask=['Delete'],
        )
        (self.project / 'src/blocked.txt').write_text('secret', encoding='utf-8')
        (self.project / 'src/existing.txt').write_text('keep', encoding='utf-8')
        self.app = create_app(self.config.model_copy(update={'permissions': rules}))
        async with self.app.router.lifespan_context(self.app), self.http_client() as client:
            token = (await self.token(client))['access_token']
            client.headers['Authorization'] = f'Bearer {token}'
            async with streamable_http_client(str(client.base_url.join('/mcp')), http_client=client) as (reader, writer, _):
                async with ClientSession(reader, writer) as mcp:
                    await mcp.initialize()
                    # move_file 自动创建目标父目录
                    moved = await mcp.call_tool('move_file', {
                        'source': 'src/example.txt', 'destination': 'src/moved/sub/renamed.txt',
                    })
                    self.assertFalse(moved.isError, moved.content[0].text)
                    self.assertFalse((self.project / 'src/example.txt').exists())
                    self.assertEqual((self.project / 'src/moved/sub/renamed.txt').read_text(encoding='utf-8'), 'original')

                    # 目标已存在时默认拒绝覆盖，overwrite=True 时允许覆盖
                    clash = await mcp.call_tool('move_file', {
                        'source': 'src/moved/sub/renamed.txt', 'destination': 'src/existing.txt',
                    })
                    self.assertTrue(clash.isError)
                    self.assertIn('overwrite=True', clash.content[0].text)
                    replaced = await mcp.call_tool('move_file', {
                        'source': 'src/moved/sub/renamed.txt', 'destination': 'src/existing.txt', 'overwrite': True,
                    })
                    self.assertFalse(replaced.isError, replaced.content[0].text)
                    self.assertEqual((self.project / 'src/existing.txt').read_text(encoding='utf-8'), 'original')

                    # 拒绝越权目标、目录、硬链接与联接，且越权时不创建目录
                    for src, dst in [
                        ('src/existing.txt', 'out-of-scope/newdir/file.txt'),
                        ('src/blocked.txt', 'src/escape.txt'),
                        ('src', 'src-renamed'),
                        ('linked.txt', 'src/from-link.txt'),
                        ('outside/outside.txt', 'src/from-junction.txt'),
                        ('src/existing.txt', 'outside/new.txt'),
                    ]:
                        err = await mcp.call_tool('move_file', {'source': src, 'destination': dst})
                        self.assertTrue(err.isError, f'{src} -> {dst}')
                    self.assertFalse((self.project / 'out-of-scope').exists())

                    # delete_file 受 ask=['Delete'] 保护
                    with patch('sys.stdin.isatty', return_value=False):
                        need_ok = await mcp.call_tool('delete_file', {'path': 'src/existing.txt'})
                    self.assertTrue(need_ok.isError)
                    self.assertIn('approval', need_ok.content[0].text.lower())
                    self.assertTrue((self.project / 'src/existing.txt').exists())

                    with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='y'):
                        deleted = await mcp.call_tool('delete_file', {'path': 'src/existing.txt'})
                    self.assertFalse(deleted.isError, deleted.content[0].text)
                    self.assertFalse((self.project / 'src/existing.txt').exists())

                    # delete_file 拒绝目录、受保护文件、硬链接与目录联接
                    for bad in ('src', 'src/blocked.txt', '.env', 'linked.txt', 'outside/outside.txt'):
                        with patch('sys.stdin.isatty', return_value=True), patch('builtins.input', return_value='y'):
                            err = await mcp.call_tool('delete_file', {'path': bad})
                        self.assertTrue(err.isError, bad)
                    self.assertTrue((self.project / 'src/blocked.txt').exists())
                    self.assertTrue((self.outside / 'outside.txt').exists())
