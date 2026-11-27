#!/usr/bin/env python3
"""
Package Pure-Gemini open-source release artifacts cleanly into `dist/`:
1. `pure-gemini-v4-skill.zip` — multi-file Skill ZIP ready for Gemini Desktop Skills Manager
   (bundles `SKILL.md` + built-in `references/*.md` engineering workflow playbooks).
2. `PureGemini-<version>-macos-<arch>.zip` — optional macOS arm64/x86_64 `.app` archive
   when `--app` is supplied (using `ditto` on macOS to preserve symlinks & exec bits).
3. `SHA256SUMS` — deterministic SHA-256 checksums for all packaged artifacts.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import platform
import subprocess
import sys
import zipfile

PROJECT_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import ag_v4_lib  # noqa: E402
from ag_v4_lib import release_feed  # noqa: E402


def _sha256_file(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def build_skill_zip(skill_dir: pathlib.Path, out_zip: pathlib.Path) -> pathlib.Path:
    if not (skill_dir / "SKILL.md").is_file():
        raise FileNotFoundError(f"Missing SKILL.md in {skill_dir}")
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(skill_dir.rglob("*")):
            if path.is_dir() or path.name == ".DS_Store" or "__pycache__" in path.parts:
                continue
            arcname = str(pathlib.PurePosixPath(skill_dir.name) / path.relative_to(skill_dir).as_posix())
            zf.write(path, arcname=arcname)
    return out_zip


def build_macos_app_zip(app_bundle: pathlib.Path, out_zip: pathlib.Path) -> pathlib.Path:
    app = app_bundle.resolve(strict=True)
    if app.suffix != ".app" or not app.is_dir():
        raise ValueError(f"Expected a .app bundle directory: {app}")
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    out_zip.unlink(missing_ok=True)
    if sys.platform == "darwin":
        subprocess.run(
            ["/usr/bin/ditto", "-c", "-k", "--sequesterRsrc", "--keepParent", str(app), str(out_zip)],
            check=True,
        )
    else:
        with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
            for path in sorted(app.rglob("*")):
                if path.is_dir():
                    continue
                zf.write(path, arcname=str(pathlib.PurePosixPath(app.name) / path.relative_to(app).as_posix()))
    return out_zip


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--output-dir", type=pathlib.Path, default=PROJECT_ROOT / "dist")
    ap.add_argument("--app", type=pathlib.Path, default=None, help="Optional built PureGemini.app bundle to zip")
    ap.add_argument("--app-zip", type=pathlib.Path, default=None, help="Optional pre-built PureGemini-*.zip to include in desktop manifest")
    ap.add_argument("--skill-only", action="store_true", help="Emit only pure-gemini-v4-skill-v<ver>.zip without SHA256SUMS")
    args = ap.parse_args(argv)

    out_dir = args.output_dir.resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    version = ag_v4_lib.__version__
    arch = platform.machine().lower()

    artifacts: list[pathlib.Path] = []
    skill_zip = build_skill_zip(
        PROJECT_ROOT / "skills" / "pure-gemini-v4",
        out_dir / f"pure-gemini-v4-skill-v{version}.zip",
    )
    artifacts.append(skill_zip)
    if args.skill_only:
        print(f"PACKAGED: {skill_zip} ({skill_zip.stat().st_size} bytes)")
        return 0

    app_zip: pathlib.Path | None = None
    if args.app is not None:
        app_zip = build_macos_app_zip(
            args.app,
            out_dir / f"PureGemini-{version}-macos-{arch}.zip",
        )
        artifacts.append(app_zip)
    elif args.app_zip is not None:
        app_zip = args.app_zip.resolve(strict=True)
        artifacts.append(app_zip)

    if app_zip is not None:
        app_sha = _sha256_file(app_zip)
        manifest_path = out_dir / release_feed._MANIFEST
        manifest_payload = {
            "schema": 1,
            "releases": [
                {
                    "version": version,
                    "channel": "stable",
                    "platform": "darwin",
                    "arch": arch,
                    "required_capabilities": [],
                    "url": f"{release_feed._DOWNLOAD}v{version}/{app_zip.name}",
                    "sha256": app_sha,
                }
            ],
        }
        manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")
        print(f"MANIFEST: {manifest_path}")

    checksum_lines = [f"{_sha256_file(p)}  {p.name}" for p in artifacts]
    sums_path = out_dir / "SHA256SUMS"
    sums_path.write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

    for p in artifacts:
        print(f"PACKAGED: {p} ({p.stat().st_size} bytes)")
    print(f"CHECKSUMS: {sums_path}")
    for line in checksum_lines:
        print(f"  {line}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
