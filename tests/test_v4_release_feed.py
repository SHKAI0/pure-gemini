from __future__ import annotations

import hashlib
import io
import json
import os
import stat
import tempfile
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import patch

from ag_v4_lib import release_feed as feed


REPO = "https://github.com/SHKAI0/pure-gemini"
PREFIX = REPO + "/releases/download/v4.4.0/"
MANIFEST = "pure-gemini-desktop-manifest.json"
ASSET = "PureGemini-macos-arm64.zip"
API = "https://api.github.com/repos/SHKAI0/pure-gemini/releases?per_page=20"
DATA = b"test release bytes"
BASE = dict(version="4.4.0", channel="stable", platform="darwin", arch="arm64", required_capabilities=[],
            url=PREFIX + ASSET, sha256=hashlib.sha256(DATA).hexdigest())


def assets(*names):
    return [dict(name=name, browser_download_url=PREFIX + name) for name in names]


def listing(**overrides):
    return [dict(dict(tag_name="v4.4.0", draft=False, prerelease=False, assets=assets(MANIFEST, ASSET)), **overrides)]


class Response(io.BytesIO):
    status = 200

    def __init__(self, body, headers=None):
        super().__init__(body if isinstance(body, bytes) else json.dumps(body).encode())
        self.headers = headers or {}


class FeedTests(unittest.TestCase):
    def serve(self, responses):
        opener = self.enter_patch(patch.object(feed, "_opener"))
        def respond(req, timeout):
            self.assertLessEqual(timeout, 15)
            self.assertNotIn("Authorization", req.headers)
            value = responses[req.full_url]
            if isinstance(value, Exception):
                raise value
            return value
        opener.return_value.open.side_effect = respond
        return opener.return_value.open

    def enter_patch(self, patcher):
        value = patcher.start()
        self.addCleanup(patcher.stop)
        return value

    def test_stable_candidate_must_match_tag_and_an_asset_of_same_release(self):
        candidates = [BASE, dict(BASE, version="4.5.0"), dict(BASE, channel="beta"),
                      dict(BASE, url=PREFIX + "absent.zip"),
                      dict(BASE, url=PREFIX.replace("pure-gemini/", "other/") + ASSET)]
        self.serve({API: Response(listing()), PREFIX + MANIFEST: Response(dict(schema=1, releases=candidates))})
        self.assertEqual(feed.fetch_releases(), [BASE])

    def test_private_feed_unavailable_with_safe_message(self):
        error = urllib.error.HTTPError(API, 404, "not found", {}, None)
        self.serve({API: error})
        with self.assertRaisesRegex(feed.FeedUnavailable, "private|inaccessible"):
            feed.fetch_releases()

    def test_valid_empty_and_invalid_manifest(self):
        opened = self.serve({API: Response(listing(assets=[]) + listing(draft=True) + listing(prerelease=True))})
        self.assertEqual(feed.fetch_releases(), [])
        self.assertEqual(opened.call_count, 1)

    def test_wrong_manifest_schema_is_skipped(self):
        self.serve({API: Response(listing()), PREFIX + MANIFEST: Response(dict(schema=True, releases=[BASE]))})
        self.assertEqual(feed.fetch_releases(), [])

    def test_manifest_asset_cannot_point_at_another_repository(self):
        wrong = dict(name=MANIFEST, browser_download_url="https://github.com/other/repo/releases/download/v4.4.0/" + MANIFEST)
        opened = self.serve({API: Response(listing(assets=[wrong]))})
        self.assertEqual(feed.fetch_releases(), [])
        self.assertEqual(opened.call_count, 1)

    def test_metadata_response_is_bounded_even_without_length(self):
        self.serve({API: Response(b"X" * (2 * 1024 * 1024 + 1))})
        with self.assertRaises(feed.FeedUnavailable):
            feed.fetch_releases()

    def test_redirect_allowlist_and_private_header_stripping(self):
        redirect = feed._Redirects()
        req = urllib.request.Request(PREFIX + ASSET, headers={"Authorization": "private", "Cookie": "secret"})
        cdn = "https://release-assets.githubusercontent.com/example?q=private"
        allowed = redirect.redirect_request(req, None, 302, "found", {}, cdn)
        self.assertEqual(allowed.full_url, cdn)
        self.assertNotIn("Authorization", allowed.headers)
        self.assertNotIn("Cookie", allowed.headers)
        for url in ("http://github.com/path", "https://example.org/file", "https://github.com.evil.example/path",
                    "https://evil@github.com/path", "https://github.com:8443/path", REPO.replace("pure-gemini", "other")):
            with self.subTest(url=url), self.assertRaises(feed.FeedUnavailable):
                redirect.redirect_request(req, None, 302, "found", {}, url)

    def test_download_verified_atomic_private(self):
        self.serve({BASE["url"]: Response(DATA)})
        with tempfile.TemporaryDirectory() as temp:
            path = feed.download_release(BASE, Path(temp))
            self.assertEqual(path.read_bytes(), DATA)
            self.assertEqual(path.suffix, ".zip")
            self.assertEqual(list(Path(temp).iterdir()), [path])
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_checksum_failure_leaves_no_partial(self):
        self.serve({BASE["url"]: Response(b"changed")})
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(feed.FeedUnavailable, "checksum|SHA-256"):
                feed.download_release(BASE, Path(temp))
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_oversized_artifact_rejected_without_reading_body(self):
        response = Response(b"", {"Content-Length": str(250 * 1024 * 1024 + 1)})
        self.serve({BASE["url"]: response})
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaises(feed.FeedUnavailable):
                feed.download_release(BASE, Path(temp))
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_direct_download_revalidates_pinned_origin_and_version(self):
        opened = self.serve({})
        with tempfile.TemporaryDirectory() as temp:
            for change in (dict(url="https://example.org/x.zip"), dict(version="4.5.0"),
                           dict(url=BASE["url"] + "?token=secret"), dict(sha256="x")):
                with self.assertRaises(feed.FeedUnavailable):
                    feed.download_release(dict(BASE, **change), Path(temp))
        self.assertFalse(opened.called)

    def test_urllib_opener_follows_only_approved_redirect_and_closes_early(self):
        from email.message import Message
        from urllib.response import addinfourl

        cdn = "https://objects.githubusercontent.com/github-production-release-asset/123?sig=temporary"
        seen = []
        class Transport(urllib.request.HTTPSHandler):
            def https_open(self, request):
                seen.append(request)
                headers = Message()
                if len(seen) == 1:
                    headers["Location"] = cdn
                    status, body = 302, b""
                else:
                    headers["Content-Length"] = str(len(DATA))
                    status, body = 200, DATA
                response = addinfourl(io.BytesIO(body), headers, request.full_url, status)
                response.msg = "test"
                return response
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), feed._Redirects(), Transport())
        self.enter_patch(patch.object(feed, "_opener", return_value=opener))
        with tempfile.TemporaryDirectory() as temp:
            self.assertEqual(feed.download_release(BASE, Path(temp)).read_bytes(), DATA)
        self.assertEqual([req.full_url for req in seen], [BASE["url"], cdn])

    def test_invalid_listing_not_reported_as_no_updates(self):
        self.serve({API: Response([{"malformed": True}])})
        with self.assertRaises(feed.FeedUnavailable):
            feed.fetch_releases()

    def test_interrupted_download_leaves_no_partial(self):
        self.serve({BASE["url"]: Response(DATA, {"Content-Length": str(len(DATA) + 1)})})
        with tempfile.TemporaryDirectory() as temp:
            with self.assertRaisesRegex(feed.FeedUnavailable, "ended"):
                feed.download_release(BASE, Path(temp))
            self.assertEqual(list(Path(temp).iterdir()), [])

    def test_oversized_manifest_skipped(self):
        self.serve({API: Response(listing()), PREFIX + MANIFEST: Response(b" " * 65537)})
        self.assertEqual(feed.fetch_releases(), [])

    def test_download_uses_read_so_tls_read1_short_eof_does_not_truncate(self):
        payload = b"ABCD" * 4096
        rel = dict(BASE, sha256=hashlib.sha256(payload).hexdigest())

        class _TlsShortRead1Response(io.BytesIO):
            status = 200

            def __init__(self, body):
                super().__init__(body)
                self.headers = {"Content-Length": str(len(body))}

            def read1(self, size=-1):
                # Simulate SSLSocket/HTTPResponse.read1() returning empty prematurely
                return b""

        self.serve({rel["url"]: _TlsShortRead1Response(payload)})
        with tempfile.TemporaryDirectory() as temp:
            path = feed.download_release(rel, Path(temp))
            self.assertEqual(path.read_bytes(), payload)

    def test_fetch_releases_caps_manifest_fetches_and_keeps_newer_candidates_on_older_timeout(self):
        rows = []
        responses = {}
        for idx in range(1, 9):
            ver = f"4.{10 - idx}.0"
            tag = f"v{ver}"
            pref = f"{REPO}/releases/download/{tag}/"
            rows.append(dict(tag_name=tag, draft=False, prerelease=False,
                             assets=[dict(name=MANIFEST, browser_download_url=pref + MANIFEST),
                                     dict(name=ASSET, browser_download_url=pref + ASSET)]))
            cand = dict(BASE, version=ver, url=pref + ASSET)
            responses[pref + MANIFEST] = Response(dict(schema=1, releases=[cand]))

        # 1. With 8 healthy releases, only the newest _MAX_MANIFEST_FETCHES (5) manifests are fetched
        opened = self.serve({API: Response(rows), **responses})
        got = feed.fetch_releases()
        self.assertEqual(len(got), feed._MAX_MANIFEST_FETCHES)
        self.assertEqual(opened.call_count, 1 + feed._MAX_MANIFEST_FETCHES)
        self.assertEqual(got[0]["version"], "4.9.0")

        # 2. If release #3 times out, newer verified candidates (#1 and #2) are preserved instead of discarded
        broken_pref = f"{REPO}/releases/download/v4.7.0/"
        fresh = {}
        for idx in range(1, 9):
            ver = f"4.{10 - idx}.0"
            pref = f"{REPO}/releases/download/v{ver}/"
            cand = dict(BASE, version=ver, url=pref + ASSET)
            fresh[pref + MANIFEST] = Response(dict(schema=1, releases=[cand]))
        fresh[broken_pref + MANIFEST] = feed.FeedUnavailable("The release source timed out.")
        self.serve({API: Response(rows), **fresh})
        got2 = feed.fetch_releases()
        self.assertEqual([c["version"] for c in got2], ["4.9.0", "4.8.0"])
