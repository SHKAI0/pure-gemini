#!/usr/bin/env python3
"""Fixed local commands for the native Pure-Gemini companion."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys

from ag_v4_lib.desktop_service import DesktopService
from ag_v4_lib.desktop_state import DesktopPaths
from ag_v4_lib.platform_compat import configure_utf8_stdio, real_user_home


def main(argv: list[str] | None = None) -> int:
    configure_utf8_stdio()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation')
    parser.add_argument('--source-app', type=Path, help='Source PureGemini.app for installation')
    parser.add_argument('--repo', type=Path, help='Absolute Git repository root for project entry')
    parser.add_argument('--folder', type=Path, help='Folder path for folder-adopt / inspect-any-folder / open-any-folder')
    parser.add_argument('--path', type=Path, help='File or directory path for share-file / relay-add-dir / relay-remove-dir')
    parser.add_argument('--project', default='', help='Target project/slot name for per-project actions')
    parser.add_argument('--scope', default='', help='Secret vault scope (global or project name)')
    parser.add_argument('--key', default='', help='Secret vault key name')
    parser.add_argument('--dotenv-stdin', action='store_true', help='Read KEY=VALUE lines safely from stdin')
    parser.add_argument('--dry-run', action='store_true', help='Preview sync-back diff without modifying files')
    parser.add_argument('--ttl-minutes', type=int, default=0, help='Timed unlock duration in minutes before auto-relock')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args(argv)
    if args.source_app is not None and args.operation != 'install':
        result = {'ok': False, 'message': '--source-app is accepted only with install.'}
    elif args.repo is not None and args.operation not in ('project-inspect', 'project-open'):
        result = {'ok': False, 'message': '--repo is accepted only with project-inspect or project-open.'}
    elif args.operation in ('project-inspect', 'project-open'):
        if args.repo is None:
            result = {'ok': False, 'message': '请选择 Git 仓库根目录。'}
        else:
            from ag_v4_lib.project_entry import ProjectEntry
            entry = ProjectEntry(DesktopPaths(real_user_home()))
            result = entry.inspect(args.repo) if args.operation == 'project-inspect' else entry.open(args.repo)
    else:
        dotenv_text = sys.stdin.read() if args.dotenv_stdin else ''
        service = DesktopService(DesktopPaths(real_user_home()), source_app=args.source_app)
        result = service.dispatch(
            args.operation,
            project=args.project,
            folder=args.folder,
            path=args.path,
            scope=args.scope,
            key=args.key,
            dotenv_text=dotenv_text,
            dry_run=args.dry_run,
            ttl_minutes=args.ttl_minutes,
        )
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(result['message'])
        if result.get('details'):
            print(result['details'])
        if result.get('backup_path'):
            print('Backup: ' + result['backup_path'])
    return 0 if result['ok'] else 1


if __name__ == '__main__':
    raise SystemExit(main())
