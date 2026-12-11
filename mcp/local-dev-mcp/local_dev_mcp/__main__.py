import argparse
import logging
import sqlite3
from pathlib import Path

import uvicorn

from .config import load_config
from .server import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description='Serve local development tools over MCP.')
    parser.add_argument('path', nargs='?', type=Path, help='Configuration file or project directory.')
    parser.add_argument('workspace', nargs='?', type=Path, help='Project directory when a configuration file is given.')
    args = parser.parse_args()
    try:
        config_path = Path('config.local.json')
        workspace = args.workspace
        if args.path is not None:
            if workspace is not None or args.path.is_file():
                config_path = args.path
            elif args.path.is_dir() or args.path.suffix.lower() != '.json':
                workspace = args.path
            else:
                config_path = args.path
        config = load_config(config_path, workspace=workspace.absolute() if workspace is not None else None)
        app = create_app(config)
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        parser.exit(1, f'MCP startup failed: {error}\n')
    logging.getLogger('mcp.server.streamable_http').setLevel(logging.WARNING)
    logging.getLogger('mcp.server.lowlevel.server').setLevel(logging.WARNING)
    lines = [
        f'MCP URL: {config.public_url}',
        f'Client ID: {config.oauth_client_id}',
        f'Client Secret: {config.oauth_client_secret.get_secret_value()}',
        f'Workspace: {config.root}',
    ]
    if config.audit_log is not None:
        lines.append(f'Audit Log: {config.audit_log}')
    print('\n'.join(lines), flush=True)
    uvicorn.run(app, host='127.0.0.1', port=config.port, http='httptools',
                proxy_headers=False, access_log=False, workers=1)


if __name__ == '__main__':
    main()
