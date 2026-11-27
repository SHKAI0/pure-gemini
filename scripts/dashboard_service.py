#!/usr/bin/env python3
"""Pure-Gemini 看板的 macOS 日常入口；默认确保后台服务健康后打开浏览器。"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess
import sys


PROJECT_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = PROJECT_ROOT / "local-service.json"
MAX_MANIFEST_BYTES = 64 * 1024


def real_home() -> Path:
    import pwd
    return Path(pwd.getpwuid(os.getuid()).pw_dir)


def read_manifest() -> dict | None:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(MANIFEST_PATH, flags)
    except FileNotFoundError:
        return None
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_size > MAX_MANIFEST_BYTES:
            raise ValueError("INVALID_MANIFEST: 清单必须是小于 64 KiB 的普通 JSON 文件。")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(MAX_MANIFEST_BYTES + 1)
        if len(raw) > MAX_MANIFEST_BYTES:
            raise ValueError("INVALID_MANIFEST: 清单超过 64 KiB。")
        value = json.loads(raw)
        if not isinstance(value, dict):
            raise ValueError("INVALID_MANIFEST: 清单的根节点必须是 JSON 对象。")
        return value
    finally:
        os.close(fd)


def desired_manifest(program: str, port: int) -> dict:
    if not isinstance(program, str) or not Path(program).is_absolute():
        raise ValueError("INVALID_PYTHON: --python 必须是 Python 可执行文件的绝对路径。")
    if not Path(program).is_file() or not os.access(program, os.X_OK):
        raise ValueError(f"INVALID_PYTHON: Python 不存在或不可执行：{program}")
    if type(port) is not int or not 1024 <= port <= 65535:
        raise ValueError("INVALID_PORT: --port 必须在 1024 到 65535 之间。")
    suffix = hashlib.sha256(str(PROJECT_ROOT).encode("utf-8")).hexdigest()[:8]
    slug = f"pure-gemini-dashboard-{suffix}"
    return {
        "schema_version": 1,
        "label": f"com.puregemini.localapp.{slug}",
        "name": "Pure-Gemini Dashboard",
        "program": program,
        "arguments": ["-m", "ag_v4_lib.dashboard", "--port", str(port)],
        "working_directory": str(PROJECT_ROOT),
        "host": "127.0.0.1",
        "port": port,
        "frontend_url": f"http://127.0.0.1:{port}/",
        "health_url": f"http://127.0.0.1:{port}/health",
        "log_slug": slug,
    }


def prepare_manifest(command: str, program: str | None, port: int | None) -> dict:
    current = read_manifest()
    expected = desired_manifest(
        program if program is not None else (current.get("program", "/usr/bin/python3") if current else "/usr/bin/python3"),
        port if port is not None else (current.get("port", 18443) if current else 18443),
    )
    if current is None:
        if command in {"status", "uninstall"}:
            raise ValueError("MANIFEST_MISSING: 本项目没有 local-service.json；未创建或修改任何配置。")
        # Exclusive creation is deliberate: this launcher never replaces an existing
        # user manifest. Existing manifests need an external backup before manual edits.
        raw = (json.dumps(expected, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        try:
            fd = os.open(MANIFEST_PATH, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o644)
        except FileExistsError:
            current = read_manifest()
            if current is None:
                raise ValueError("MANIFEST_RACE: 清单在并发变化，请重试。")
        else:
            with os.fdopen(fd, "wb") as stream:
                stream.write(raw)
                stream.flush()
                os.fsync(stream.fileno())
            print(f"Created manifest: {MANIFEST_PATH}", flush=True)
            return expected
    mismatched = [key for key, value in expected.items() if current.get(key) != value]
    if mismatched:
        raise ValueError(
            "CONFIG_DRIFT: 现有 local-service.json 与请求配置不一致（"
            + ", ".join(mismatched)
            + "）。未覆盖清单或修改服务；先查看既有配置，修改前备份至 ~/.codex/backups/，再显式安装。"
        )
    return current


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", nargs="?", default="open", choices=("open", "install", "ensure", "status", "uninstall"))
    parser.add_argument("--python", dest="python_path", help="服务 Python 的绝对路径；新清单默认 /usr/bin/python3，已有清单默认沿用")
    parser.add_argument("--port", type=int, help="回环端口；新清单默认 18443，已有清单默认沿用")
    parser.add_argument("--service-manager", type=Path, help="durable-local-frontend 的 service_manager.py 绝对路径")
    args = parser.parse_args()
    if sys.platform != "darwin":
        parser.exit(1, "此服务入口仅支持 macOS。临时运行可在项目根目录执行：python3 -m ag_v4_lib.dashboard --port 18443\n")
    try:
        home = real_home()
        if Path.home().resolve() != home.resolve():
            raise ValueError("HOME_MISMATCH: 当前 HOME 不是实际用户目录；请在用户终端运行服务管理。")
        manager = args.service_manager or home / ".codex/skills/durable-local-frontend/scripts/service_manager.py"
        if not manager.is_absolute() or not manager.is_file():
            raise ValueError("MANAGER_MISSING: 找不到 durable-local-frontend 服务管理器；安装该技能，或用 --service-manager 指定绝对路径。")
        manifest = prepare_manifest(args.command, args.python_path, args.port)
        operation = "ensure" if args.command == "open" else args.command
        result = subprocess.run([sys.executable, str(manager), operation, str(MANIFEST_PATH)], shell=False, check=False)
        if result.returncode:
            return result.returncode
        if args.command == "open":
            return subprocess.run(["/usr/bin/open", manifest["frontend_url"]], shell=False, check=False).returncode
        return 0
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    raise SystemExit(main())
