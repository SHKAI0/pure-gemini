#!/usr/bin/env python3
"""Install a built PureGemini.app bundle for the current macOS login."""
from __future__ import annotations

import argparse
from pathlib import Path
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('app', type=Path, help='Path to the built PureGemini.app bundle')
    parser.add_argument('--json', action='store_true')
    args = parser.parse_args()
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from pure_gemini_desktop import main as desktop_main

    arguments = ['install', '--source-app', str(args.app.absolute())]
    if args.json:
        arguments.append('--json')
    return desktop_main(arguments)


if __name__ == '__main__':
    raise SystemExit(main())
