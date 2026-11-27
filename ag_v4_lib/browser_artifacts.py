"""Validated delivery of screenshots produced by the managed browser."""
from __future__ import annotations

import re
import uuid
import zlib
from pathlib import Path

from .git_ops import ensure_safe_ctl_path, safe_ctl_write_bytes
from .review_board import _bounded_review_read


def read_browser_screenshot(state_root: Path, name: str, remaining: int) -> bytes:
    if not isinstance(name, str) or not re.fullmatch(r"screenshot-[a-zA-Z0-9_-]{1,64}\.png", name):
        raise ValueError("Invalid screenshot name")
    data = _bounded_review_read(state_root, "_browser/artifacts/" + name, min(5 << 20, remaining))
    if (len(data) < 45 or data[:16] != b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR"
            or int.from_bytes(data[29:33], "big") != zlib.crc32(data[12:29])
            or data[-12:] != b"\x00\x00\x00\x00IEND\xae\x42\x60\x82"):
        raise ValueError("Invalid screenshot PNG")
    width, height = int.from_bytes(data[16:20], "big"), int.from_bytes(data[20:24], "big")
    if not width or not height or width * height > 32_000_000:
        raise ValueError("Invalid screenshot dimensions")
    return data


def publish_browser_screenshots(state_root: Path, ctl: Path, names: list[str], steps: list, body: str) -> str:
    if not names:
        return body
    requested = sum(isinstance(step, dict) and step.get("action") == "screenshot" for step in steps)
    if len(names) > min(8, requested):
        raise ValueError("Unexpected number of captures")
    images = []
    remaining = 10 << 20
    for name in names:
        data = read_browser_screenshot(state_root, name, remaining)
        remaining -= len(data)
        images.append((name, ctl / "artifacts" / ("browser_" + uuid.uuid4().hex + ".png"), data))

    receipts, published = [], []
    try:
        for name, path, data in images:
            safe_ctl_write_bytes(ctl, path, data, mode=0o600)
            published.append((path, path.lstat()))
            relative = path.relative_to(ctl.parent.parent).as_posix()
            # Substitute only known generated source names when formatting the receipt.
            body = body.replace(str(state_root / "_browser/artifacts" / name), relative)
            receipts.append(relative)
    except (OSError, ValueError):
        for path, written in published:
            try:
                safe = ensure_safe_ctl_path(ctl, path)
                now = safe.lstat()
                if (now.st_dev, now.st_ino) == (written.st_dev, written.st_ino):
                    safe.unlink()
            except (OSError, ValueError):
                pass
        raise
    return body + "\nConnected Folder screenshots\n" + "\n".join(receipts)
