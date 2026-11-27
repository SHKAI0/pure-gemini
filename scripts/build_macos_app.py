#!/usr/bin/env python3
"""Build the local AppKit companion with a supplied relocatable Python runtime."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile


PROJECT_ROOT = Path(__file__).resolve().parents[1]
NATIVE_SOURCE = PROJECT_ROOT / "desktop" / "macos"
CORE_ENTRYPOINTS = (
    "pure_gemini_desktop.py",
    "pure_gemini_v4.py",
    "pure_gemini_supervisor.py",
    "pure_gemini_mcp.py",
    "pure_gemini_client.py",
)
IGNORED_NAMES = {".git", ".DS_Store", "__pycache__", ".pytest_cache", ".mypy_cache"}


def _ignored_runtime_files(_directory: str, names: list[str]) -> set[str]:
    return {name for name in names if name in IGNORED_NAMES or name.endswith((".pyc", ".pyo"))}


def _copy_python_runtime(source: Path, target: Path) -> Path:
    shutil.copytree(source, target, symlinks=True, ignore=_ignored_runtime_files)
    for path in target.rglob("*"):
        if path.is_symlink():
            try:
                if Path(os.readlink(path)).is_absolute():
                    raise ValueError("absolute link")
                path.resolve(strict=True).relative_to(target)
            except (ValueError, OSError, RuntimeError) as error:
                raise ValueError(f"Unsafe or dangling runtime symlink: {path.relative_to(target)}") from error
    # Scrub build-host user paths from bundled Python sysconfig metadata
    for sysconfig_file in target.rglob("_sysconfigdata*.py"):
        if sysconfig_file.is_symlink() or not sysconfig_file.is_file():
            continue
        original = sysconfig_file.read_text(encoding="utf-8", errors="ignore")
        cleaned = re.sub(r"/Users/[^/\s\"']+/[^\s\"']*/python-runtime/[^/\s\"']+", "/opt/pure-gemini/python-runtime", original)
        cleaned = re.sub(r"/Users/[^/\s\"']+", "/opt/pure-gemini", cleaned)
        if cleaned != original:
            sysconfig_file.write_text(cleaned, encoding="utf-8")
    python = target / "bin" / "python3"
    if not python.is_file() or not os.access(python, os.X_OK):
        raise ValueError("The Python runtime must include executable bin/python3")
    return python


def _copy_app_source(source: Path, target: Path) -> None:
    library = source / "ag_v4_lib"
    if library.is_symlink() or not (library / "__init__.py").is_file():
        raise ValueError("The app source must include ag_v4_lib/__init__.py")
    target.mkdir()
    entries = [source / name for name in CORE_ENTRYPOINTS]
    entries.extend(library.rglob("*.py"))
    for path in entries:
        relative = path.relative_to(source)
        if IGNORED_NAMES.intersection(relative.parts):
            continue
        if path.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular Python source file: {relative}")
        destination = target / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(path, destination)


def _dependency_version(executable: Path, name: str) -> str:
    result = subprocess.run(
        [str(executable), "--version"],
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        env={"PATH": "/usr/bin:/bin", "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C"},
        check=True,
        timeout=10,
    )
    output = result.stdout.decode("ascii", errors="replace").strip()
    version = re.fullmatch(rf"{re.escape(name)} (\d+\.\d+\.\d+[a-zA-Z0-9.+-]{{0,48}})", output)
    if not version:
        raise ValueError(f"Could not verify bundled {name} version")
    return version.group(1)


def _copy_agent_browser(executable: Path, license_file: Path | None, resources: Path) -> str:
    if not executable.is_file() or not os.access(executable, os.X_OK):
        raise ValueError("--agent-browser-bin must be an executable file")
    license_file = license_file or executable.resolve().parent.parent / "LICENSE"
    if not license_file.is_file():
        raise ValueError("Supply the agent-browser license with --agent-browser-license")
    binary = resources / "bin" / "agent-browser"
    binary.parent.mkdir()
    shutil.copy2(executable, binary)
    shutil.copyfile(license_file, resources / "licenses" / "agent-browser.txt")
    return _dependency_version(binary, "agent-browser")


def _bundle_default_skill_zip(source: Path, resources: Path) -> None:
    """Bundle `skills/pure-gemini-v4` into Resources/skills/pure-gemini-v4-skill.zip for 1-click Gemini onboarding."""
    skill_dir = source / "skills" / "pure-gemini-v4"
    if not (skill_dir / "SKILL.md").is_file():
        return
    out_zip = resources / "skills" / "pure-gemini-v4-skill.zip"
    out_zip.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(out_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(skill_dir.rglob("*")):
            if path.is_dir() or path.name in IGNORED_NAMES or "__pycache__" in path.parts:
                continue
            arcname = f"{skill_dir.name}/{path.relative_to(skill_dir).as_posix()}"
            zf.write(path, arcname=arcname)


def build_app(
    python_runtime: Path,
    output: Path,
    source_root: Path,
    agent_browser: Path | None,
    agent_browser_license: Path | None = None,
) -> None:
    if sys.platform != "darwin":
        raise ValueError("The AppKit compiler requires macOS")
    output = output.absolute()
    if output.suffix != ".app":
        raise ValueError("--output must end in .app")
    if output.exists() or output.is_symlink():
        raise ValueError(f"Output already exists: {output}")
    if agent_browser is None and agent_browser_license is not None:
        raise ValueError("--agent-browser-license requires --agent-browser-bin")
    python_runtime = python_runtime.resolve(strict=True)
    if output.parent.resolve().is_relative_to(python_runtime):
        raise ValueError("The output cannot be inside the supplied Python runtime")
    output.parent.mkdir(parents=True, exist_ok=True)
    with (NATIVE_SOURCE / "Info.plist").open("rb") as file:
        metadata = plistlib.load(file)
    architecture = platform.machine()

    with tempfile.TemporaryDirectory(prefix=".pure-gemini-build-", dir=output.parent) as temp:
        staged_app = Path(temp).resolve() / output.name
        contents = staged_app / "Contents"
        executable_dir = contents / "MacOS"
        resources = contents / "Resources"
        executable_dir.mkdir(parents=True)
        (resources / "runtime").mkdir(parents=True)
        (resources / "licenses").mkdir()
        shutil.copyfile(PROJECT_ROOT / "LICENSE", resources / "licenses" / "PureGemini.txt")
        python = _copy_python_runtime(python_runtime, resources / "runtime" / "python")
        resolved_source = source_root.resolve(strict=True)
        _copy_app_source(resolved_source, resources / "runtime" / "app")
        _bundle_default_skill_zip(resolved_source, resources)
        shutil.copyfile(NATIVE_SOURCE / "Info.plist", contents / "Info.plist")
        release = {
            "version": metadata["CFBundleShortVersionString"],
            "channel": "candidate",
            "platform": sys.platform,
            "arch": architecture,
            "python_version": _dependency_version(python, "Python"),
        }
        if agent_browser is not None:
            release["agent_browser_version"] = _copy_agent_browser(agent_browser, agent_browser_license, resources)
        (resources / "release.json").write_text(json.dumps(release, indent=2) + "\n", encoding="utf-8")
        subprocess.run(
            [
                "/usr/bin/xcrun", "swiftc", "-O", "-warnings-as-errors",
                "-target", f"{architecture}-apple-macos{metadata['LSMinimumSystemVersion']}",
                str(NATIVE_SOURCE / "PureGemini.swift"),
                "-o", str(executable_dir / metadata["CFBundleExecutable"]),
            ],
            check=True,
        )
        if output.exists() or output.is_symlink():
            raise ValueError(f"Output already exists: {output}")
        staged_app.rename(output)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--python-runtime", required=True, type=Path, help="Relocatable tree containing bin/python3")
    parser.add_argument("--output", required=True, type=Path, help="Path to a new .app bundle")
    parser.add_argument("--source-root", type=Path, default=PROJECT_ROOT, help="Root of the Python app source tree")
    parser.add_argument("--agent-browser-bin", type=Path, help="Optional standalone agent-browser executable")
    parser.add_argument("--agent-browser-license", type=Path, help="License file, defaults to LICENSE above the binary directory")
    parser.add_argument("--require-agent-browser", action="store_true", help="Fail closed if --agent-browser-bin is omitted")
    args = parser.parse_args()
    if args.require_agent_browser and args.agent_browser_bin is None:
        parser.exit(1, "Build failed: --require-agent-browser requires --agent-browser-bin\n")
    try:
        build_app(args.python_runtime, args.output, args.source_root, args.agent_browser_bin, args.agent_browser_license)
    except (ValueError, OSError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Build failed: {error}\n")
    print(args.output.absolute())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
