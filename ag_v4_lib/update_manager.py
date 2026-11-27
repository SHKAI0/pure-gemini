"""Compatible release selection, verified staging and guarded local activation."""
from __future__ import annotations

import hashlib
import json
import os
import plistlib
import re
import shutil
import stat
import tempfile
import unicodedata
import uuid
import zipfile
from collections import deque
from pathlib import Path, PureWindowsPath

from .activity import activation_journal, maintenance_guard
from .platform_compat import is_symlink_or_junction


APP = "PureGemini.app"
_ARCHIVE_LIMIT = 512 << 20
_TOTAL_LIMIT = 1536 << 20
_FILE_LIMIT = 256 << 20
_ENTRY_LIMIT = 32768
_COMPONENT = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"{_COMPONENT}(?:\.{_COMPONENT}){{2}}")
_HOST = re.compile(rf"{_COMPONENT}(?:\.{_COMPONENT}){{1,3}}")
_SHA = re.compile(r"[0-9a-fA-F]{64}")
_URL = re.compile(r"https://github\.com/SHKAI0/pure-gemini/releases/download/"
                  r"[a-zA-Z0-9_-][a-zA-Z0-9._-]*/[a-zA-Z0-9_-][a-zA-Z0-9._-]*\.zip")
_ALIASES = {"macos": "darwin", "aarch64": "arm64", "amd64": "x86_64", "x64": "x86_64",
            "windows": "win32"}


def _version_key(value, pattern=_VERSION):
    if not isinstance(value, str) or not pattern.fullmatch(value):
        return None
    numbers = tuple(int(n) for n in value.split("."))
    return numbers + (0,) * (4 - len(numbers))


def _normalized(value):
    if not isinstance(value, str) or not value:
        return None
    return _ALIASES.get(value.lower(), value.lower())


def _capabilities(value):
    if isinstance(value, list) and all(isinstance(item, str) and item for item in value):
        return set(value)
    return None


def select_release(releases: list[dict], current_version: str, environment: dict) -> dict:
    """Select the newest stable compatible update. Gemini min is inclusive, max exclusive."""
    current = _version_key(current_version)
    platform = _normalized(environment.get("platform"))
    arch = _normalized(environment.get("arch"))
    if not current or not platform or not arch:
        return dict(state="unknown", release=None, message="Current version or host platform is unknown.")
    host = _version_key(environment.get("gemini_version"), _HOST)
    caps = _capabilities(environment.get("capabilities"))
    best, best_version = None, None
    unknown = False
    for release in releases:
        if not isinstance(release, dict) or release.get("channel") != "stable":
            continue
        version = _version_key(release.get("version"))
        if not version or platform != _normalized(release.get("platform")) or arch != _normalized(release.get("arch")):
            continue
        if not isinstance(release.get("sha256"), str) or not _SHA.fullmatch(release["sha256"]):
            continue
        if not isinstance(release.get("url"), str) or not _URL.fullmatch(release["url"]):
            continue
        minimum = _version_key(release.get("gemini_min"), _HOST)
        maximum = _version_key(release.get("gemini_max"), _HOST)
        if (release.get("gemini_min") is not None and not minimum or
                release.get("gemini_max") is not None and not maximum):
            continue
        required = _capabilities(release.get("required_capabilities"))
        if required is None:
            continue
        if (minimum or maximum) and not host or required and caps is None:
            unknown = unknown or version > current
            continue
        if minimum and host < minimum or maximum and host >= maximum or required - (caps or set()):
            continue
        if best_version is None or version > best_version:
            best, best_version = release, version
    if best_version and best_version > current:
        return dict(state="available", release=best, message="Compatible stable update available.")
    if unknown:
        return dict(state="unknown", release=None, message="Required host compatibility evidence is unavailable.")
    if best is not None:
        return dict(state="up_to_date", release=None, message="Already at the newest compatible version.")
    return dict(state="no_compatible_release", release=None, message="No compatible stable release was found.")


def app_version(app: Path) -> str:
    """Read and validate the version from a regular, bounded bundle Info.plist."""
    app = Path(app)
    info = app / "Contents/Info.plist"
    if app.name != APP or any(is_symlink_or_junction(item) for item in (app, info.parent, info)):
        raise ValueError("Invalid application bundle")
    if not info.is_file() or info.stat().st_size > 1 << 20:
        raise ValueError("Missing or oversized application Info.plist")
    try:
        with info.open("rb") as file:
            version = plistlib.load(file).get("CFBundleShortVersionString")
    except Exception as exc:
        raise ValueError("Invalid application Info.plist") from exc
    if not _version_key(version):
        raise ValueError("Invalid application version")
    return version


def _component(name):
    if (not name or name in (".", "..") or name.endswith((".", " ")) or len(name) > 255
            or any(ord(char) < 32 or char in '\\:<>"|?*' for char in name)
            or re.fullmatch(r"(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])(?:\..*)?", name, re.I)):
        raise ValueError("Unsafe archive path component")


def _manifest(archive):
    entries = archive.infolist()
    if len(entries) > _ENTRY_LIMIT or sum(info.file_size for info in entries) > _TOTAL_LIMIT:
        raise ValueError("Archive exceeds extraction limits")
    nodes, explicit, plan = {}, set(), []
    for info in entries:
        name = info.orig_filename
        if (len(name) > 1024 or info.file_size > _FILE_LIMIT or info.flag_bits & 1
                or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)):
            raise ValueError("Unsupported archive member")
        parts = name.removesuffix("/").split("/")
        if parts[0] != APP or len(parts) > 64:
            raise ValueError("Archive member outside application")
        kind = stat.S_IFMT(info.external_attr >> 16)
        if kind not in (0, stat.S_IFREG, stat.S_IFDIR, stat.S_IFLNK):
            raise ValueError("Unsupported archive member type")
        is_dir = info.is_dir()
        if (is_dir and (kind not in (0, stat.S_IFDIR) or info.file_size)
                or not is_dir and kind == stat.S_IFDIR or kind == stat.S_IFLNK and info.file_size > 4096):
            raise ValueError("Invalid archive member type")
        if name.rstrip("/") in explicit:
            raise ValueError("Duplicate archive member")
        explicit.add(name.rstrip("/"))
        for index, part in enumerate(parts):
            _component(part)
            prefix = "/".join(parts[:index + 1])
            key = unicodedata.normalize("NFD", prefix).casefold()
            directory = index < len(parts) - 1 or is_dir
            descriptor = (prefix, directory)
            if nodes.setdefault(key, descriptor) != descriptor:
                raise ValueError("Conflicting archive path")
        plan.append((info, "/".join(parts), kind))
    return plan


def _target_parts(target):
    if (not target or len(target) > 4096 or target.startswith("/") or "\\" in target
            or PureWindowsPath(target).drive or any(ord(c) < 32 for c in target)):
        raise ValueError("Unsafe application link")
    parts = target.split("/")
    for part in parts:
        if part not in ("", ".", ".."):
            _component(part)
    return parts


def _resolve_link(link, links, app):
    # Resolve each hop inside the bundle, including intermediate '..' after
    # another link. A final realpath containment test alone misses exit/re-entry.
    cursor = link.parent
    pending = deque(_target_parts(links[link]))
    hops = 0
    while pending:
        if not cursor.is_dir():
            raise ValueError("Non-directory component in application link")
        part = pending.popleft()
        if part == "..":
            if cursor == app:
                raise ValueError("Application link escapes bundle")
            cursor = cursor.parent
        elif part not in ("", "."):
            candidate = cursor / part
            if candidate in links:
                hops += 1
                if hops > 40:
                    raise ValueError("Cyclic or excessive application link chain")
                pending.extendleft(reversed(_target_parts(links[candidate])))
            else:
                if is_symlink_or_junction(candidate) or not candidate.exists():
                    raise ValueError("Unresolved application link")
                cursor = candidate
    return cursor


def _verify_links(app):
    links = {}
    for base, directories, files in os.walk(app, followlinks=False, onerror=_raise_walk_error):
        for name in directories + files:
            item = Path(base) / name
            if item.is_symlink():
                links[item] = os.readlink(item)
            elif is_symlink_or_junction(item) or not (item.is_dir() or item.is_file()):
                raise ValueError("Unsupported application file type")
    for link in links:
        _resolve_link(link, links, app)

def _raise_walk_error(exc):
    raise exc


def _extract(source, temp):
    # Check the ZIP/ZIP64 directory size before ZipFile builds objects for every entry.
    end = zipfile._EndRecData(source)
    if not end or end[zipfile._ECD_SIZE] > 16 << 20 or end[zipfile._ECD_ENTRIES_TOTAL] > _ENTRY_LIMIT:
        raise ValueError("Invalid or oversized ZIP directory")
    app = temp / APP
    with zipfile.ZipFile(source) as archive:
        links = {}
        for info, name, kind in _manifest(archive):
            path = temp / name
            if info.is_dir():
                path.mkdir(parents=True, exist_ok=True)
                continue
            path.parent.mkdir(parents=True, exist_ok=True)
            if kind == stat.S_IFLNK:
                target = archive.read(info).decode("utf-8")
                links[path] = target
            else:
                with archive.open(info) as src, path.open("xb") as dst:
                    shutil.copyfileobj(src, dst, 1 << 20)
                mode = (info.external_attr >> 16) & 0o755
                path.chmod((mode | 0o400) if mode else 0o644)
        for path, target in links.items():
            endpoint = _resolve_link(path, links, app)
            try:
                path.symlink_to(target, target_is_directory=endpoint.is_dir())
            except (OSError, NotImplementedError) as exc:
                raise ValueError("Bundle staging requires permission to create its internal symlinks") from exc
    app_version(app)
    return app


def stage_release(archive_path: Path, expected_sha256: str, destination: Path) -> Path:
    """Check and extract one bundle, publishing it only after validation succeeds."""
    if not isinstance(expected_sha256, str) or not _SHA.fullmatch(expected_sha256):
        raise ValueError("Invalid release SHA-256")
    destination = Path(destination)
    final = destination / APP
    if os.path.lexists(final):
        raise ValueError("Staged application already exists")
    with Path(archive_path).open("rb") as source:
        if not stat.S_ISREG(os.fstat(source.fileno()).st_mode) or os.fstat(source.fileno()).st_size > _ARCHIVE_LIMIT:
            raise ValueError("Unsupported archive size or type")
        destination.mkdir(mode=0o700, parents=True, exist_ok=True)
        with tempfile.TemporaryFile(dir=destination) as snapshot:
            digest = hashlib.sha256()
            for block in iter(lambda: source.read(1 << 20), b""):
                snapshot.write(block)
                if snapshot.tell() > _ARCHIVE_LIMIT:
                    raise ValueError("Archive exceeds download limit")
                digest.update(block)
            if digest.hexdigest() != expected_sha256.lower():
                raise ValueError("Release checksum mismatch")
            with tempfile.TemporaryDirectory(dir=destination) as work:
                try:
                    app = _extract(snapshot, Path(work))
                except (zipfile.BadZipFile, UnicodeError, NotImplementedError) as exc:
                    raise ValueError("Invalid release archive") from exc
                app.rename(final)
    return final


def _inventory(app):
    entries = {}
    for base, directories, files in os.walk(app, followlinks=False, onerror=_raise_walk_error):
        for name in directories + files:
            item = Path(base) / name
            if item.is_symlink():
                value = ("link", os.readlink(item))
            elif item.is_file():
                digest = hashlib.sha256()
                with item.open("rb") as source:
                    for block in iter(lambda: source.read(1 << 20), b""):
                        digest.update(block)
                value = ("file", item.stat().st_mode & 0o111, digest.digest())
            else:
                value = ("directory",)
            entries[item.relative_to(app)] = value
    return entries


def _installed(root, version):
    if not _version_key(version):
        raise ValueError("Invalid installed release version")
    app = root / "releases" / version / APP
    if is_symlink_or_junction(app.parent) or app_version(app) != version:
        raise ValueError("Installed release metadata does not match directory")
    return app


def _prepare(staged, root, version):
    releases = root / "releases"
    folder = releases / version
    if is_symlink_or_junction(folder):
        raise ValueError("Invalid release directory")
    if folder.exists():
        installed = _installed(root, version)
        if staged.resolve() != installed.resolve():
            _verify_links(staged)
            if _inventory(staged) != _inventory(installed):
                raise ValueError("A different application already exists for this version")
        return
    if staged.resolve() in root.parents or staged.resolve() == root:
        raise ValueError("Install root overlaps the staged bundle")
    _verify_links(staged)
    with tempfile.TemporaryDirectory(dir=releases) as work:
        bundle_dir = Path(work) / version
        copied = bundle_dir / APP
        shutil.copytree(staged, copied, symlinks=True)
        _verify_links(copied)
        if app_version(copied) != version:
            raise ValueError("Staged version changed during installation")
        bundle_dir.rename(folder)


def _read_pointer(root, name):
    path = root / name
    if not os.path.lexists(path):
        return None
    if not path.is_symlink():
        raise ValueError("Expected an installed application link")
    try:
        app = path.resolve(strict=True)
        version = app.parent.name
        if app != _installed(root, version):
            raise ValueError("Installed application link escapes releases")
        return version
    except (RuntimeError, OSError) as exc:
        raise ValueError("Invalid installed application link") from exc


def _set_pointer(root, name, version):
    path = root / name
    if version is None:
        path.unlink(missing_ok=True)
        return
    relative = _installed(root, version).relative_to(root)
    pending = root / (".link-" + uuid.uuid4().hex)
    try:
        try:
            pending.symlink_to(relative, target_is_directory=True)
        except (OSError, NotImplementedError) as exc:
            raise RuntimeError("Activation requires permission to create application directory symlinks") from exc
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _write_intent(path, intent):
    with tempfile.NamedTemporaryFile(dir=path.parent, mode="w", delete=False) as handle:
        pending = Path(handle.name)
        try:
            json.dump(intent, handle)
            handle.flush()
            os.fsync(handle.fileno())
        except BaseException:
            handle.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        os.replace(pending, path)
    finally:
        pending.unlink(missing_ok=True)


def _read_intent(path, root_id):
    if is_symlink_or_junction(path) or not path.is_file() or path.stat().st_size > 1024:
        raise ValueError("Unrecognized activation recovery record")
    intent = json.loads(path.read_text(encoding="utf-8"))
    if (not isinstance(intent, dict) or set(intent) != {"target", "original", "previous", "root"}
            or intent["root"] != root_id
            or not _version_key(intent["target"]) or any(
                intent[k] is not None and not _version_key(intent[k]) for k in ("original", "previous"))):
        raise ValueError("Invalid activation recovery record")
    return intent


def _invoke(callback):
    if callback() is False:
        raise RuntimeError("Service lifecycle operation failed")


def _healthy(callback):
    if callback() is not True:
        raise RuntimeError("Service health check failed")


def _restore(root, intent, journal, stop, start, healthcheck):
    original = intent["original"]
    if _read_pointer(root, "current") not in (original, intent["target"]):
        raise ValueError("Current release conflicts with activation recovery record")
    if _read_pointer(root, "previous") not in (original, intent["previous"]):
        raise ValueError("Previous release conflicts with activation recovery record")
    _invoke(stop)
    _set_pointer(root, "current", original)
    _set_pointer(root, "previous", intent["previous"])
    if original is not None:
        _invoke(start)
        _healthy(healthcheck)
    journal.unlink()


def recover_release(install_root: Path, state_root: Path, stop, start, healthcheck) -> bool:
    """Restore an interrupted activation without installing or retrying any candidate.

    Return False for an empty journal and True after successful recovery.
    An error preserves the journal and blocks further ordinary work.
    """
    with maintenance_guard(state_root):
        journal = activation_journal(state_root)
        if not os.path.lexists(journal):
            return False
        root = Path(install_root).resolve()
        if is_symlink_or_junction(root / "releases"):
            raise ValueError("Invalid release directory")
        root_id = hashlib.sha256(os.fsencode(root)).hexdigest()
        _restore(root, _read_intent(journal, root_id), journal, stop, start, healthcheck)
        return True


def prune_old_releases(install_root: Path, *, keep: int = 3) -> list[str]:
    """Best-effort prune obsolete version directories under install_root/releases.

    Always preserves ``current`` and ``previous`` pointer targets plus the newest
    ``keep`` valid semver directories. Never follows symlinks or touches
    non-version directories.
    """
    root = Path(install_root).resolve()
    releases = root / "releases"
    if not releases.is_dir() or is_symlink_or_junction(releases):
        return []
    protected: set[str] = set()
    for pointer in ("current", "previous"):
        try:
            ver = _read_pointer(root, pointer)
        except ValueError:
            ver = None
        if ver:
            protected.add(ver)
    entries: list[tuple[tuple[int, ...], str, Path]] = []
    try:
        children = list(releases.iterdir())
    except OSError:
        return []
    for entry in children:
        if is_symlink_or_junction(entry) or not entry.is_dir():
            continue
        key = _version_key(entry.name)
        if key is None:
            continue
        entries.append((key, entry.name, entry))
    entries.sort(key=lambda item: item[0], reverse=True)
    retain = max(2, int(keep))
    keep_names = protected | {name for _, name, _ in entries[:retain]}
    pruned: list[str] = []
    for _, name, entry in entries:
        if name in keep_names:
            continue
        try:
            shutil.rmtree(entry)
            pruned.append(name)
        except OSError:
            continue
    return sorted(pruned)


def activate_release(staged: Path, install_root: Path, state_root: Path, stop, start, healthcheck) -> dict:
    """Install or restore a bundle under exclusive admission.

    stop/start must raise or return False on failure. healthcheck must return
    True on success. If interrupted before commit, the next activation restores
    the previous healthy selection first. Service callbacks must be idempotent.
    """
    staged = Path(staged)
    with maintenance_guard(state_root):
        root = Path(install_root).resolve()
        releases = root / "releases"
        if is_symlink_or_junction(releases):
            raise ValueError("Invalid release directory")
        releases.mkdir(mode=0o700, parents=True, exist_ok=True)
        journal = activation_journal(state_root)
        root_id = hashlib.sha256(os.fsencode(root)).hexdigest()
        recover_release(root, state_root, stop, start, healthcheck)
        original = _read_pointer(root, "current")
        previous = _read_pointer(root, "previous")
        version = app_version(staged)
        _prepare(staged, root, version)
        result = dict(ok=False, version=version, previous_version=original, rolled_back=False, message="")
        intent = dict(target=version, original=original, previous=previous, root=root_id)
        # Probe directory-symlink privileges before any running service is stopped.
        with tempfile.TemporaryDirectory(dir=root) as probe:
            try:
                (Path(probe) / "link").symlink_to(_installed(root, version), target_is_directory=True)
            except (OSError, NotImplementedError) as exc:
                raise RuntimeError("Activation requires permission to create application directory symlinks") from exc
        _write_intent(journal, intent)
        try:
            _invoke(stop)
        except Exception:
            result["message"] = "Could not confirm the service stopped. The current selection is preserved."
            return result
        try:
            _set_pointer(root, "current", version)
            _invoke(start)
            _healthy(healthcheck)
            if original != version:
                _set_pointer(root, "previous", original)
            journal.unlink()
        except Exception:
            try:
                _restore(root, intent, journal, stop, start, healthcheck)
                result.update(rolled_back=True, message="Activation failed. The previous state was restored.")
            except Exception:
                result["message"] = "Activation failed and recovery is incomplete. Retry recovery before further changes."
            return result
        try:
            pruned = prune_old_releases(root, keep=3)
        except Exception:
            pruned = []
        result.update(ok=True, pruned_versions=pruned, message="The installed release passed its health check.")
        return result
