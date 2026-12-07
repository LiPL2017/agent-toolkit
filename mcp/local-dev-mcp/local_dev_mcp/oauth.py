import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import time
from contextlib import closing
from typing import TypeVar
from urllib.parse import urlsplit

import jwt
from mcp.server.auth.provider import (
    AccessToken, AuthorizationCode, AuthorizationParams, AuthorizeError, RefreshToken, TokenError,
    construct_redirect_uri,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from .config import Config


ACCESS_LIFETIME = 15 * 60
REFRESH_LIFETIME = 7 * 24 * 60 * 60
CODE_LIFETIME = 90
SCOPE = 'mcp'
Record = TypeVar('Record', AccessToken, RefreshToken)
GOOGLE_CALLBACK_HOSTS = {
    'oauth-redirect.googleusercontent.com',
    'oauth-redirect-test.googleusercontent.com',
    'oauth-redirect-sandbox.googleusercontent.com',
}


class GeminiClient(OAuthClientInformationFull):
    def validate_redirect_uri(self, redirect_uri: AnyUrl | None) -> AnyUrl:
        if redirect_uri is not None:
            url = urlsplit(str(redirect_uri))
            if (url.scheme == 'https' and url.netloc in GOOGLE_CALLBACK_HOSTS
                    and re.fullmatch(r'/[ra]/[A-Za-z0-9._~-]+', url.path)
                    and not url.query and not url.fragment):
                return redirect_uri
        raise InvalidRedirectUriError('Expected a Google Gemini OAuth callback URI.')


class SignedAuthorizationCode(AuthorizationCode):
    nonce: str


class StaticOAuth:
    def __init__(self, config: Config):
        self.resource = config.public_url
        self.path = config.oauth_database
        secret = config.oauth_client_secret.get_secret_value()
        namespace = f'{config.oauth_client_id} {self.resource}'.encode()
        self.hash_key = hmac.digest(secret.encode(), b'mcp token storage ' + namespace, 'sha256')
        self.code_key = hmac.digest(secret.encode(), b'mcp authorization code ' + namespace, 'sha256')
        self.client = GeminiClient(
            client_id=config.oauth_client_id, client_secret=secret, redirect_uris=None,
            token_endpoint_auth_method='client_secret_post', scope=SCOPE,
        )
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('''CREATE TABLE IF NOT EXISTS oauth (
                digest BLOB PRIMARY KEY, kind TEXT NOT NULL, family TEXT,
                expires_at INTEGER NOT NULL, payload TEXT NOT NULL
            )''')

    def digest(self, handle: str) -> bytes:
        return hmac.digest(self.hash_key, handle.encode(), hashlib.sha256)

    def save(self, db, kind: str, handle: str, record: Record, family: str | None = None):
        db.execute('INSERT INTO oauth VALUES (?, ?, ?, ?, ?)', (
            self.digest(handle), kind, family, record.expires_at,
            record.model_dump_json(exclude={'token', 'code'}),
        ))

    def load(self, kind: str, handle: str, record_type: type[Record]) -> Record | None:
        with closing(sqlite3.connect(self.path)) as db, db:
            row = db.execute('SELECT payload FROM oauth WHERE digest = ? AND kind = ? AND expires_at > ?',
                             (self.digest(handle), kind, time.time())).fetchone()
        if row is None:
            return None
        return record_type.model_validate(json.loads(row[0]) | {'token': handle})

    async def get_client(self, client_id: str) -> OAuthClientInformationFull | None:
        return self.client if self.client.client_id == client_id else None

    async def register_client(self, client_info: OAuthClientInformationFull) -> None:
        raise NotImplementedError

    async def authorize(self, client: OAuthClientInformationFull, params: AuthorizationParams) -> str:
        if params.resource not in (None, self.resource):
            raise AuthorizeError('invalid_request', 'Unknown MCP resource.')
        if not re.fullmatch(r'[A-Za-z0-9_-]{43}', params.code_challenge):
            raise AuthorizeError('invalid_request', 'Expected an S256 PKCE challenge.')

        # Front-channel requests do not allocate database entries before the client proves its secret.
        code = jwt.encode({
            'exp': int(time.time()) + CODE_LIFETIME, 'aud': self.resource, 'jti': secrets.token_urlsafe(18),
            'scopes': params.scopes or [SCOPE], 'challenge': params.code_challenge,
            'redirect_uri': str(params.redirect_uri),
        }, self.code_key, algorithm='HS256')
        return construct_redirect_uri(str(params.redirect_uri), code=code, state=params.state)

    async def load_authorization_code(self, client: OAuthClientInformationFull,
                                      authorization_code: str) -> SignedAuthorizationCode | None:
        try:
            claims = jwt.decode(authorization_code, self.code_key, algorithms=['HS256'],
                                audience=self.resource, options={'require': ['exp', 'aud', 'jti']})
        except jwt.PyJWTError:
            return None
        return SignedAuthorizationCode(
            code=authorization_code, scopes=claims['scopes'], expires_at=claims['exp'],
            client_id=client.client_id, code_challenge=claims['challenge'], redirect_uri=claims['redirect_uri'],
            redirect_uri_provided_explicitly=True, resource=self.resource, nonce=claims['jti'],
        )

    async def load_refresh_token(self, client: OAuthClientInformationFull, refresh_token: str):
        return self.load('refresh', refresh_token, RefreshToken)

    async def load_access_token(self, token: str):
        return self.load('access', token, AccessToken)

    def exchange(self, grant: SignedAuthorizationCode | RefreshToken, scopes: list[str]) -> OAuthToken:
        access = secrets.token_urlsafe(32)
        refresh = secrets.token_urlsafe(32)
        family = secrets.token_urlsafe(18)
        now = int(time.time())
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM oauth WHERE expires_at <= ?', (now,))
            if isinstance(grant, SignedAuthorizationCode):
                consumed = db.execute('INSERT OR IGNORE INTO oauth VALUES (?, ?, NULL, ?, ?)',
                                      (self.digest(grant.nonce), 'consumed', grant.expires_at, '')).rowcount
                if consumed != 1 or grant.expires_at <= now:
                    raise TokenError('invalid_grant', 'Authorization expired or already used.')
            else:
                row = db.execute('DELETE FROM oauth WHERE digest = ? AND kind = ? RETURNING family',
                                 (self.digest(grant.token), 'refresh')).fetchone()
                if row is None:
                    raise TokenError('invalid_grant', 'Refresh token expired or already used.')
                db.execute('DELETE FROM oauth WHERE family = ?', (row[0],))
            self.save(db, 'access', access, AccessToken(
                token=access, client_id=self.client.client_id, scopes=scopes,
                expires_at=now + ACCESS_LIFETIME, resource=self.resource,
            ), family)
            self.save(db, 'refresh', refresh, RefreshToken(
                token=refresh, client_id=self.client.client_id, scopes=scopes,
                expires_at=now + REFRESH_LIFETIME, resource=self.resource,
            ), family)
        return OAuthToken(access_token=access, expires_in=ACCESS_LIFETIME, refresh_token=refresh, scope=' '.join(scopes))

    async def exchange_authorization_code(self, client: OAuthClientInformationFull, authorization_code: SignedAuthorizationCode):
        return self.exchange(authorization_code, authorization_code.scopes)

    async def exchange_refresh_token(self, client: OAuthClientInformationFull, refresh_token: RefreshToken, scopes: list[str]):
        return self.exchange(refresh_token, scopes)

    async def revoke_token(self, token: AccessToken | RefreshToken) -> None:
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('DELETE FROM oauth WHERE family = (SELECT family FROM oauth WHERE digest = ?)',
                       (self.digest(token.token),))
