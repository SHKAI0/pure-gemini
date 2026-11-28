"""Read the pinned public GitHub release feed on demand, without credentials."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path


_REPO = "SHKAI0/pure-gemini"
_API = f"https://api.github.com/repos/{_REPO}/releases?per_page=20"
_DOWNLOAD = f"https://github.com/{_REPO}/releases/download/"
_MANIFEST = "pure-gemini-desktop-manifest.json"
_COMPONENT = r"(?:0|[1-9][0-9]{0,8})"
_VERSION = re.compile(rf"{_COMPONENT}(?:\.{_COMPONENT}){{2}}")
_GEMINI_VERSION = re.compile(rf"{_COMPONENT}(?:\.{_COMPONENT}){{1,3}}")
_ASSET = re.compile(r"[a-zA-Z0-9_-][a-zA-Z0-9._-]{0,200}\.zip")
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")
_LIST_LIMIT = 2 << 20
_MANIFEST_LIMIT = 64 << 10
_ARTIFACT_LIMIT = 250 << 20
_MAX_MANIFEST_FETCHES = 5


class FeedUnavailable(RuntimeError):
    """An update source or download could not be safely verified."""


class _SizeLimit(FeedUnavailable):
    pass


def _allowed_redirect(url):
    if not isinstance(url, str) or len(url) > 16384 or "\\" in url or "#" in url or any(ord(c) <= 32 for c in url):
        return False
    try:
        parsed = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parsed.scheme != "https":
        return False
    host = parsed.netloc.lower()
    if host in ("release-assets.githubusercontent.com", "objects.githubusercontent.com"):
        return True
    # GitHub-hosted redirects must remain inside the pinned repository.
    if any(part in (".", "..") for part in parsed.path.split("/")) or "%" in parsed.path:
        return False
    if host == "api.github.com":
        return parsed.path.startswith(f"/repos/{_REPO}/")
    return host == "github.com" and parsed.path.startswith(f"/{_REPO}/")


class _Redirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if getattr(req, "_release_hops", 0) >= 4 or not _allowed_redirect(newurl):
            raise FeedUnavailable("The release source redirected outside the trusted download route.")
        forwarded = urllib.request.Request(newurl, headers={
            "Accept": req.get_header("Accept", "application/octet-stream"), "User-Agent": "PureGemini-Updater"
        })
        forwarded._release_hops = getattr(req, "_release_hops", 0) + 1
        forwarded._release_deadline = getattr(req, "_release_deadline", None)
        return forwarded

    def http_error_302(self, req, fp, code, msg, headers):
        # urllib's default redirect implementation drains the response body without a size bound.
        fp.close()
        location = headers.get("Location")
        if not location:
            raise FeedUnavailable("The release source returned an invalid redirect.")
        try:
            url = urllib.parse.urljoin(req.full_url, location)
        except ValueError:
            raise FeedUnavailable("The release source returned an invalid redirect.") from None
        forwarded = self.redirect_request(req, fp, code, msg, headers, url)
        return self.parent.open(forwarded, timeout=_timeout(forwarded._release_deadline))

    http_error_301 = http_error_303 = http_error_307 = http_error_308 = http_error_302


def _opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _Redirects())


def _timeout(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise FeedUnavailable("The release source timed out.")
    return min(15, remaining)


def _transfer(opener, url, accept, limit, deadline, output, digest=None):
    request = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "PureGemini-Updater"})
    request._release_deadline = deadline
    try:
        with opener.open(request, timeout=_timeout(deadline)) as response:
            if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                raise FeedUnavailable("The release source returned an unexpected response.")
            raw = response.headers.get("Content-Length")
            if raw is not None and not re.fullmatch(r"[0-9]{1,16}", raw):
                raise FeedUnavailable("The release source returned an invalid size.")
            expected = int(raw) if raw is not None else None
            if expected is not None and expected > limit:
                raise _SizeLimit("The release response exceeds its size limit.")
            size = 0
            while True:
                _timeout(deadline)
                # Use read(n) instead of read1(n): over TLS sockets, HTTPResponse.read1()
                # can return b"" early on TLS record boundaries while Content-Length remains.
                block = response.read(min((256 << 10), limit + 1 - size))
                if not block:
                    break
                size += len(block)
                if size > limit:
                    raise _SizeLimit("The release response exceeds its size limit.")
                output.write(block)
                if digest is not None:
                    digest.update(block)
            if expected is not None and size != expected:
                raise FeedUnavailable("The release download ended before its declared size.")
    except urllib.error.HTTPError as error:
        if error.fp is not None:
            error.close()
        if error.code in (401, 403, 404):
            raise FeedUnavailable(f"GitHub release source inaccessible (HTTP {error.code}). "
                                  "The repository or asset may be private or access-limited.") from None
        raise FeedUnavailable(f"GitHub release source returned HTTP {error.code}.") from None
    except (OSError, urllib.error.URLError, http.client.HTTPException):
        raise FeedUnavailable("Unable to transfer data from the GitHub release source.") from None


def _json_body(opener, url, limit, deadline):
    out = io.BytesIO()
    _transfer(opener, url, "application/json", limit, deadline, out)
    return json.loads(out.getvalue().decode("utf-8"))


def _valid_candidate(release):
    if not isinstance(release, dict) or release.get("channel") != "stable":
        return False
    for key, pattern in (("version", _VERSION), ("sha256", _DIGEST)):
        if not isinstance(release.get(key), str) or not pattern.fullmatch(release[key]):
            return False
    url = release.get("url")
    if not isinstance(url, str):
        return False
    version = release["version"]
    name = url.rsplit("/", 1)[-1]
    if not _ASSET.fullmatch(name) or url not in (_DOWNLOAD + version + "/" + name, _DOWNLOAD + "v" + version + "/" + name):
        return False
    for key in ("platform", "arch"):
        if not isinstance(release.get(key), str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", release[key]):
            return False
    for key in ("gemini_min", "gemini_max"):
        value = release.get(key)
        if value is not None and (not isinstance(value, str) or not _GEMINI_VERSION.fullmatch(value)):
            return False
    capabilities = release.get("required_capabilities")
    return isinstance(capabilities, list) and all(isinstance(cap, str) and 0 < len(cap) <= 128 for cap in capabilities)


def _release_candidates(opener, row, deadline):
    if (not isinstance(row, dict) or not isinstance(row.get("tag_name"), str)
            or not isinstance(row.get("draft"), bool) or not isinstance(row.get("prerelease"), bool)
            or not isinstance(row.get("assets"), list)):
        raise FeedUnavailable("GitHub returned an invalid release listing.")
    tag = row["tag_name"]
    if row["draft"] or row["prerelease"] or not _VERSION.fullmatch(tag.removeprefix("v")):
        return []
    assets = row["assets"]
    prefix = _DOWNLOAD + tag + "/"
    urls = set()
    for asset in assets:
        if not isinstance(asset, dict) or asset.get("state", "uploaded") != "uploaded":
            continue
        name = asset.get("name")
        if not isinstance(name, str) or (name != _MANIFEST and not _ASSET.fullmatch(name)):
            continue
        if asset.get("browser_download_url") == prefix + name:
            urls.add(prefix + name)
    if prefix + _MANIFEST not in urls:
        return []
    try:
        manifest = _json_body(opener, prefix + _MANIFEST, _MANIFEST_LIMIT, deadline)
    except (_SizeLimit, ValueError, RecursionError):
        return []
    if (not isinstance(manifest, dict) or type(manifest.get("schema")) is not int or manifest["schema"] != 1
            or not isinstance(manifest.get("releases"), list)):
        return []
    candidates = []
    fields = ("version", "channel", "platform", "arch", "required_capabilities", "url", "sha256",
              "gemini_min", "gemini_max")
    for candidate in manifest["releases"]:
        if _valid_candidate(candidate) and candidate["version"] == tag.removeprefix("v") and candidate["url"] in urls:
            candidates.append({key: candidate[key] for key in fields if key in candidate})
    return candidates


def fetch_releases() -> list[dict]:
    """Fetch the latest release records and up to _MAX_MANIFEST_FETCHES compatible desktop manifests."""
    opener = _opener()
    deadline = time.monotonic() + 30
    try:
        rows = _json_body(opener, _API, _LIST_LIMIT, deadline)
    except (ValueError, RecursionError):
        raise FeedUnavailable("GitHub returned an invalid release listing.") from None
    if not isinstance(rows, list) or len(rows) > 20:
        raise FeedUnavailable("GitHub returned an invalid release listing.")
    candidates = []
    manifests_fetched = 0
    for row in rows:
        has_manifest = (
            isinstance(row, dict)
            and not row.get("draft")
            and not row.get("prerelease")
            and isinstance(row.get("tag_name"), str)
            and bool(_VERSION.fullmatch(row["tag_name"].removeprefix("v")))
            and isinstance(row.get("assets"), list)
            and any(
                isinstance(a, dict)
                and a.get("name") == _MANIFEST
                and a.get("state", "uploaded") == "uploaded"
                for a in row["assets"]
            )
        )
        if has_manifest and manifests_fetched >= _MAX_MANIFEST_FETCHES:
            break
        try:
            found = _release_candidates(opener, row, deadline)
        except FeedUnavailable:
            if candidates:
                # Preserve already-verified newer release candidates if an older historical manifest times out.
                break
            raise
        if has_manifest:
            manifests_fetched += 1
        candidates.extend(found)
    return candidates


def download_release(release: dict, destination: Path) -> Path:
    """Publish a private ZIP inside destination after verification; clean partial data on failure."""
    if not _valid_candidate(release):
        raise FeedUnavailable("Invalid desktop release asset or SHA-256 metadata.")
    destination = Path(destination)
    destination.mkdir(mode=0o700, parents=True, exist_ok=True)
    digest = hashlib.sha256()
    final = destination / ("PureGemini-" + uuid.uuid4().hex + ".zip")
    with tempfile.TemporaryDirectory(dir=destination) as folder:
        with tempfile.NamedTemporaryFile(dir=folder, delete=False) as handle:
            _transfer(_opener(), release["url"], "application/octet-stream", _ARTIFACT_LIMIT,
                      time.monotonic() + 180, handle, digest)
        if digest.hexdigest() != release["sha256"].lower():
            raise FeedUnavailable("Release asset SHA-256 checksum mismatch.")
        os.replace(handle.name, final)
    return final
