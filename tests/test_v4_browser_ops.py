from __future__ import annotations

import json
import os
import stat
import sys
import tempfile
import textwrap
import time
import unittest
from pathlib import Path
from unittest.mock import patch


class BrowserPayloadTests(unittest.TestCase):
    def test_invalid_batches_are_rejected_before_starting_a_browser(self):
        from ag_v4_lib.browser_ops import execute_browser

        invalid = [
            {}, {"steps": []}, {"steps": [{"action": "stale"}]}, {"steps": [{}]},
            {"steps": [{"action": []}]}, {"steps": [47]},
            {"steps": [{"action": "snapshot"}] * 9},
            {"steps": [{"action": "back"}], "profile": "Default"},
            {"steps": [{"action": "launch"}], "visible": 1},
            {"steps": [{"action": "launch", "url": "about:blank"}]},
            *[{"steps": [{"action": "open", "url": url}]} for url in (
                "file:///tmp/test", "javascript:alert(1)", "data:text/html,x", "chrome://settings", "about:blank",
                "//example.com", "https://", "--auto-connect", "https://user:pass@example.com",
                "https://good.example\\@bad.example", "https://example.com\n",
                "http://localhost:abc", "https://example.com/" + ("a" * 3000),
            )],
            {"steps": [{"action": "click", "ref": "--all"}]},
            {"steps": [{"action": "click", "ref": "button"}]},
            {"steps": [{"action": "click", "ref": "@e0"}]},
            {"steps": [{"action": "fill", "ref": "@e1", "text": "--auto-connect"}]},
            {"steps": [{"action": "fill", "ref": "@e1", "text": "\0"}]},
            {"steps": [{"action": "fill", "ref": "@e1", "text": "\udcff"}]},
            {"steps": [{"action": "fill", "ref": "@e1", "text": "中" * 5000}]},
            {"steps": [{"action": "press", "key": "--headed"}]},
            {"steps": [{"action": "scroll", "direction": "down", "pixels": True}]},
            {"steps": [{"action": "scroll", "direction": "down", "pixels": 10001}]},
            {"steps": [{"action": "scroll", "direction": "--up"}]},
            {"steps": [{"action": "screenshot", "path": "../../outside.png"}]},
            {"steps": [{"action": "close", "all": True}]},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            for payload in invalid:
                with self.subTest(payload=str(payload)[:120]):
                    rc, message = execute_browser(payload, root)
                    self.assertNotEqual(rc, 0)
                    self.assertIn("Invalid browser request", message)
                    self.assertFalse(root.exists())

    def test_diagnostic_options_are_validated_before_the_first_step(self):
        from ag_v4_lib.browser_ops import execute_browser

        invalid_steps = [
            {"action": "console", "clear": True}, {"action": "errors", "args": ["--clear"]},
            {"action": "network", "route": "**"}, {"action": "network", "filter": "api"},
            {"action": "wait"}, {"action": "wait", "text": "Ready", "load": "load"},
            {"action": "wait", "selector": "@e1"}, {"action": "wait", "selector": "body > button"},
            {"action": "wait", "selector": "--auto-connect"}, {"action": "wait", "selector": "1000"},
            {"action": "wait", "text": "--headed"}, {"action": "wait", "text": " \t--cdp"},
            {"action": "wait", "text": ""}, {"action": "wait", "text": " "},
            {"action": "wait", "text": "a\0b"}, {"action": "wait", "text": "中" * 1366},
            {"action": "wait", "load": []}, {"action": "wait", "load": "complete"},
            {"action": "wait", "fn": "window.ready"}, {"action": "wait", "ms": 1000},
            {"action": "wait", "load": "load", "timeout": 30000},
            {"action": "viewport", "width": 800, "height": 600, "scale": 2},
            {"action": "viewport", "width": True, "height": 600},
            {"action": "viewport", "width": 800, "height": "600"},
            {"action": "viewport", "width": 800.0, "height": 600},
            {"action": "viewport", "width": 0, "height": 600},
            {"action": "viewport", "width": 800, "height": 4097},
        ]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "state"
            for step in invalid_steps:
                with self.subTest(step=str(step)[:100]):
                    rc, message = execute_browser({"steps": [{"action": "launch"}, step]}, root)
                    self.assertEqual(rc, 2, message)
                    self.assertIn("step 2", message)
                    self.assertFalse(root.exists())


@unittest.skipIf(os.name == "nt", "Fake CLI fixture is an executable POSIX Python script")
class BrowserProcessTests(unittest.TestCase):
    def setUp(self):
        from ag_v4_lib import browser_ops

        self.ops = browser_ops
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "state"
        self.driver = Path(temp.name) / "fake-agent-browser"
        self.driver.write_text("#!" + sys.executable + "\n" + textwrap.dedent(r'''
            import json, os, pathlib, sys, time

            args = sys.argv[1:]
            if args == ["--version"]:
                print("agent-browser 0.38.1")
                raise SystemExit(0)
            index = args.index("--idle-timeout") + 2
            command = args[index:]
            data = {}
            browser = pathlib.Path.cwd()
            launch = browser / "fake-launch"
            record = browser / "fake-calls.jsonl"
            closing = browser / "fake-closing"
            if command == ["session", "info"]:
                closing_active = closing.is_file()
                if closing_active:
                    remaining = int(closing.read_text())
                    if remaining == 1:
                        closing.unlink()
                    elif remaining > 1:
                        closing.write_text(str(remaining - 1))
                data = {"active": launch.is_file() or closing_active, "namespace": "pg", "session": "m",
                        "runtimeError": None, "runtime": {"browserLaunched": launch.is_file(),
                                                           "engine": "chrome", "pageCount": 1}}
            else:
                with record.open("a") as file:
                    file.write(json.dumps({"options": args[:index], "command": command,
                                           "cwd": str(browser), "env": dict(os.environ)}) + "\n")
                action = command[0]
                modefile = browser / "fake-mode"
                mode = modefile.read_text() if modefile.is_file() else ""
                if mode == "timeout" or (mode == "budget" and action == "get"):
                    time.sleep(10)
                if mode == "oversized":
                    os.write(1, b"x" * 2000000)
                if mode == "fail" and action == "click":
                    print(json.dumps({"success": False, "error": "Unknown ref: e1", "data": None}))
                    print("fixture-secret-stderr", file=sys.stderr)
                    raise SystemExit(7)
                if mode == "fail" and action in {"console", "errors", "network"}:
                    print(json.dumps({"success": False, "error": "Authorization: fixture-driver-secret"}))
                    raise SystemExit(7)
                if action == "open":
                    if closing.is_file():
                        print(json.dumps({"success": False, "error": "fixture daemon is still closing"}))
                        raise SystemExit(8)
                    launch.touch()
                    (browser / "fake-page").write_text(command[1])
                    data = {"url": command[1], "title": "Local Test"}
                if command == ["get", "url"]:
                    data = {"url": (browser / "fake-page").read_text()}
                if action == "snapshot":
                    snapshot = 'button "Save" [ref=e1]'
                    data = {"snapshot": "x" * 14000 if mode == "long" else snapshot}
                if action == "console":
                    data = {"messages": [] if mode == "empty" else [
                        {"type": "log", "text": "rendered fixture-raw-object", "args": [
                            {"type": "string", "value": "synthetic console log"},
                            {"type": "object", "preview": {"value": "fixture-object-preview"}},
                        ]},
                        {"type": "warning", "text": "Authorization: Bearer fixture-console-secret", "args": [
                            {"type": "string", "value": "Authorization: Bearer fixture-console-secret"},
                        ]},
                    ]}
                if action == "errors":
                    data = {"errors": [] if mode == "empty" else [{
                        "text": "Error: synthetic exception\n    at https://example.test/js?token=fixture-stack-token",
                        "line": 4, "column": 12,
                        "url": "https://user:fixture-error-userinfo@example.test/source.js#fixture-error-fragment",
                    }]}
                if action == "network":
                    sample = {
                        "url": "https://user:fixture-url-password@example.test:8443/api?token=fixture-url-token#fixture-fragment",
                        "method": "POST", "status": 404, "resourceType": "Fetch",
                        "headers": {"Authorization": "fixture-request-header"},
                        "responseHeaders": {"Set-Cookie": "fixture-response-cookie"},
                        "postData": "fixture-post-data", "body": "fixture-response-body",
                    }
                    data = {"requests": [] if mode == "empty" else [
                        sample, {"url": "data:text/plain,fixture-data-url", "method": "GET", "status": 200},
                    ]}
                    if mode == "diagnostic-window":
                        data = {"requests": [
                            dict(sample, url=f"https://example.test/fixture-request-{n:02d}")
                            for n in range(25)
                        ]}
                    if mode == "malformed":
                        data = {"requests": {"headers": {"Authorization": "fixture-malformed-secret"}}}
                if action == "screenshot":
                    path = pathlib.Path(command[1]); path.write_bytes(b"\x89PNG\r\n\x1a\nfixture")
                    data = {"path": str(path)}
                if action == "close":
                    launch.unlink(missing_ok=True)
                    if mode in {"closing", "closing-timeout"}:
                        closing.write_text("3" if mode == "closing" else "-1")
            if command == ["network", "requests"] and mode in {"diagnostic-at-limit", "diagnostic-over-limit"}:
                response = json.dumps({"success": True, "data": data, "error": None}).encode("utf-8")
                size = 64 * 1024 + (mode == "diagnostic-over-limit")
                sys.stdout.buffer.write(response.ljust(size))
                raise SystemExit(0)
            print(json.dumps({"success": True, "data": data, "error": None}))
        '''), encoding="utf-8")
        self.driver.chmod(0o700)
        self.chrome = self.driver.with_name("fake-chrome")
        self.chrome.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        self.chrome.chmod(0o700)
        driver = patch.object(self.ops, "_driver_candidates", return_value=(self.driver,))
        chrome = patch.object(self.ops, "_chrome_candidates", return_value=(self.chrome,))
        self.addCleanup(driver.stop)
        self.addCleanup(chrome.stop)
        driver.start()
        chrome.start()

    def calls(self):
        path = self.root / "_browser" / "fake-calls.jsonl"
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []

    def start_browser(self):
        rc, output = self.execute({"action": "open", "url": "https://example.test/current"})
        self.assertEqual(rc, 0, output)
        (self.root / "_browser" / "fake-calls.jsonl").unlink()

    def execute(self, *steps):
        return self.ops.execute_browser({"steps": list(steps)}, self.root)

    def mode(self, value):
        directory = self.root / "_browser"
        directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        (directory / "fake-mode").write_text(value, encoding="utf-8")

    def test_converts_typed_steps_to_argv_in_a_private_environment(self):
        with patch.dict(os.environ, {"AGENT_BROWSER_AUTO_CONNECT": "1", "AGENT_BROWSER_PROFILE": "Default",
                                     "AGENT_BROWSER_PROVIDER": "hostile", "AGENT_BROWSER_CONFIG": "hostile.json",
                                     "AGENT_BROWSER_SOCKET_DIR": "/tmp/foreign", "HTTPS_PROXY": "proxy.example",
                                     "USERPROFILE": "/tmp/foreign", "XDG_CONFIG_HOME": "/tmp/foreign"}):
            rc, output = self.execute({"action": "open", "url": "http://127.0.0.1:8481/?q=%3Ctest%3E"},
                                      {"action": "snapshot"}, {"action": "click", "ref": "e1"},
                                      {"action": "fill", "ref": "@e1", "text": "你好 ; $(literal)"},
                                      {"action": "press", "key": "Control+a"},
                                      {"action": "scroll", "direction": "down", "pixels": 120},
                                      {"action": "title"}, {"action": "close"})
        self.assertEqual(rc, 0, output)
        self.assertIn("[ref=e1]", output)
        calls = self.calls()
        self.assertEqual([c["command"] for c in calls], [
            ["open", "http://127.0.0.1:8481/?q=%3Ctest%3E"], ["snapshot", "--interactive"],
            ["click", "@e1"], ["fill", "@e1", "你好 ; $(literal)"], ["press", "Control+a"],
            ["scroll", "down", "120"], ["get", "title"], ["close"],
        ])
        for call in calls:
            self.assertEqual(Path(call["cwd"]), self.root.resolve() / "_browser")
            self.assertEqual(Path(call["env"]["HOME"]), self.root.resolve() / "_browser" / "home")
            self.assertEqual(call["env"]["AGENT_BROWSER_SOCKET_DIR"], "s")
            self.assertFalse(set(call["env"]) & {"AGENT_BROWSER_AUTO_CONNECT", "AGENT_BROWSER_PROFILE",
                                                 "AGENT_BROWSER_PROVIDER", "AGENT_BROWSER_CONFIG", "HTTPS_PROXY",
                                                 "USERPROFILE", "XDG_CONFIG_HOME"})
            options = call["options"]
            self.assertEqual(Path(options[options.index("--executable-path") + 1]), self.chrome.resolve())
            self.assertEqual(Path(options[options.index("--profile") + 1]), self.root.resolve() / "_browser" / "profile")
            self.assertEqual(Path(options[options.index("--config") + 1]).read_text(encoding="utf-8"), "{}\n")
            self.assertNotIn("--auto-connect", options)
            self.assertNotIn("--cdp", options)
            self.assertNotIn("--all", call["command"])

    def test_status_distinguishes_managed_session_states(self):
        self.assertEqual(self.ops.browser_status(self.root)["state"], "not-started")
        self.assertFalse(self.root.exists())
        rc, output = self.execute({"action": "open", "url": "http://127.0.0.1:8481"})
        self.assertEqual(rc, 0, output)
        status = self.ops.browser_status(self.root)
        self.assertEqual(status["state"], "ready")
        self.assertEqual(status["version"], "0.38.1")
        self.execute({"action": "close"})
        self.assertEqual(self.ops.browser_status(self.root)["state"], "not-started")

    def test_reports_missing_browser_dependencies(self):
        with patch.object(self.ops, "_chrome_candidates", return_value=()):
            status = self.ops.browser_status(self.root)
            self.assertEqual(status["state"], "unavailable")
            self.assertEqual(status["version"], "0.38.1")
            self.assertIn("Chrome", status["message"])
            rc, output = self.execute({"action": "snapshot"})
            self.assertEqual(rc, 69)
            self.assertIn("Chrome", output)
            self.assertFalse(self.root.exists())
        with patch.object(self.ops, "_driver_candidates", return_value=()):
            self.assertEqual(self.ops.browser_status(self.root)["state"], "unavailable")
            rc, output = self.execute({"action": "snapshot"})
            self.assertNotEqual(rc, 0)
            self.assertIn("agent-browser", output)

    def test_diagnostics_and_conditions_use_typed_steps_in_the_same_session(self):
        rc, output = self.execute({"action": "open", "url": "http://127.0.0.1:8481/"},
                                  {"action": "wait", "selector": "#ready"},
                                  {"action": "wait", "text": "你好 'ready'"},
                                  {"action": "wait", "load": "networkidle"},
                                  {"action": "viewport", "width": 640, "height": 480},
                                  {"action": "console"}, {"action": "errors"}, {"action": "network"})
        self.assertEqual(rc, 0, output)
        calls = self.calls()
        self.assertEqual([call["command"] for call in calls], [
            ["open", "http://127.0.0.1:8481/"], ["wait", "#ready"], ["wait", "--text", "你好 'ready'"],
            ["wait", "--load", "networkidle"], ["set", "viewport", "640", "480"],
            ["console"], ["errors"], ["network", "requests"],
        ])
        self.assertTrue(all(call["options"] == calls[0]["options"] for call in calls))
        self.assertTrue(all(call["cwd"] == calls[0]["cwd"] for call in calls))

    def test_diagnostic_output_uses_only_sanitized_fields(self):
        self.start_browser()
        rc, output = self.execute({"action": "console"}, {"action": "errors"}, {"action": "network"})
        self.assertEqual(rc, 0, output)
        for expected in ("synthetic console log", "synthetic exception", "https://example.test/js",
                         "https://example.test/source.js", "https://example.test:8443/api",
                         "404", "POST", "Fetch"):
            self.assertIn(expected, output)
        for secret in ("fixture-raw-object", "fixture-object-preview", "fixture-console-secret",
                       "fixture-stack-token", "fixture-error-userinfo", "fixture-error-fragment",
                       "fixture-url-password", "fixture-url-token", "fixture-fragment",
                       "fixture-request-header", "fixture-response-cookie", "fixture-post-data",
                       "fixture-response-body", "fixture-data-url"):
            self.assertNotIn(secret, output)

    def test_empty_diagnostics_are_reported(self):
        self.start_browser()
        self.mode("empty")
        rc, output = self.execute({"action": "console"}, {"action": "errors"}, {"action": "network"})
        self.assertEqual(rc, 0, output)
        for kind in ("console messages", "page errors", "network requests"):
            self.assertIn(f"No {kind}", output)

    def test_diagnostics_return_the_most_recent_twenty_entries(self):
        self.start_browser()
        self.mode("diagnostic-window")
        rc, output = self.execute({"action": "network"})
        self.assertEqual(rc, 0, output)
        self.assertNotIn("fixture-request-04", output)
        self.assertIn("fixture-request-05", output)
        self.assertIn("fixture-request-24", output)

    def test_unexpected_diagnostic_shapes_are_not_displayed(self):
        self.start_browser()
        self.mode("malformed")
        rc, output = self.execute({"action": "network"})
        self.assertEqual(rc, 1, output)
        self.assertIn("unreadable diagnostics", output)
        self.assertNotIn("fixture-malformed-secret", output)

    def test_diagnostic_driver_failure_does_not_echo_raw_error(self):
        self.start_browser()
        self.mode("fail")
        rc, output = self.execute({"action": "console"}, {"action": "snapshot"})
        self.assertEqual(rc, 7, output)
        self.assertIn("Browser operation failed", output)
        self.assertNotIn("fixture-driver-secret", output)
        self.assertEqual([call["command"] for call in self.calls()], [["console"]])

    def test_repeated_launch_keeps_the_current_page_and_session(self):
        rc, output = self.ops.execute_browser({"visible": True, "steps": [
            {"action": "open", "url": "https://example.test/current"},
        ]}, self.root)
        self.assertEqual(rc, 0, output)
        for _ in range(2):
            rc, output = self.ops.execute_browser({"visible": True, "steps": [{"action": "launch"}]}, self.root)
            self.assertEqual(rc, 0, output)
            self.assertIn("reus", output.lower())
        rc, output = self.execute({"action": "url"})
        self.assertEqual(rc, 0, output)
        self.assertIn("https://example.test/current", output)
        self.assertEqual([call["command"] for call in self.calls()], [
            ["open", "https://example.test/current"], ["get", "url"],
        ])

    def test_closed_session_page_actions_do_not_launch_a_blank_browser(self):
        steps = [
            {"action": "snapshot"}, {"action": "click", "ref": "e1"},
            {"action": "fill", "ref": "e1", "text": "text"}, {"action": "press", "key": "Tab"},
            {"action": "scroll", "direction": "down"}, {"action": "back"}, {"action": "forward"},
            {"action": "reload"}, {"action": "title"}, {"action": "url"}, {"action": "console"},
            {"action": "errors"}, {"action": "network"}, {"action": "wait", "selector": "body"},
            {"action": "viewport", "width": 640, "height": 480}, {"action": "screenshot"},
        ]
        for step in steps:
            with self.subTest(action=step["action"]):
                rc, output = self.execute(step)
                self.assertNotEqual(rc, 0, output)
                self.assertIn("closed", output.lower())
                self.assertFalse((self.root / "_browser" / "fake-launch").exists())
                self.assertEqual(self.calls(), [])
        self.assertEqual(list((self.root / "_browser" / "artifacts").iterdir()), [])

    def test_close_in_batch_requires_explicit_open_before_page_actions(self):
        self.start_browser()
        rc, output = self.execute({"action": "close"}, {"action": "snapshot"},
                                  {"action": "open", "url": "https://example.test/unreachable"})
        self.assertNotEqual(rc, 0, output)
        self.assertIn("closed", output.lower())
        self.assertEqual([call["command"] for call in self.calls()], [["close"]])
        rc, output = self.execute({"action": "open", "url": "https://example.test/restored"},
                                  {"action": "snapshot"})
        self.assertEqual(rc, 0, output)
        self.assertEqual([call["command"] for call in self.calls()][-2:], [
            ["open", "https://example.test/restored"], ["snapshot", "--interactive"],
        ])

    def test_close_waits_for_driver_exit_before_reopening_same_batch(self):
        self.start_browser()
        self.mode("closing")
        rc, output = self.execute({"action": "close"},
                                  {"action": "open", "url": "https://example.test/restored"},
                                  {"action": "snapshot"})
        self.assertEqual(rc, 0, output)
        self.assertFalse((self.root / "_browser" / "fake-closing").exists())
        self.assertEqual([call["command"] for call in self.calls()], [
            ["close"], ["open", "https://example.test/restored"], ["snapshot", "--interactive"],
        ])

    def test_close_wait_timeout_stops_batch_without_reopening(self):
        self.start_browser()
        self.mode("closing-timeout")
        with patch.object(self.ops, "_TOTAL_TIMEOUT", 0.4):
            start = time.monotonic()
            rc, output = self.execute({"action": "close"},
                                      {"action": "open", "url": "https://example.test/unreachable"})
            self.assertLess(time.monotonic() - start, 1.5)
        self.assertEqual(rc, 124, output)
        self.assertIn("closing", output.lower())
        self.assertTrue((self.root / "_browser" / "fake-closing").exists())
        self.assertEqual([call["command"] for call in self.calls()], [["close"]])

    def test_external_browser_exit_does_not_silently_recreate_it(self):
        self.start_browser()
        (self.root / "_browser" / "fake-launch").unlink()
        rc, output = self.execute({"action": "snapshot"})
        self.assertNotEqual(rc, 0, output)
        self.assertIn("closed", output.lower())
        self.assertEqual(self.calls(), [])
        self.assertFalse((self.root / "_browser" / "fake-launch").exists())

    def test_visible_mode_is_explicit_and_cannot_replace_a_running_browser(self):
        rc, output = self.ops.execute_browser({"visible": True, "steps": [{"action": "launch"}]}, self.root)
        self.assertEqual(rc, 0, output)
        self.assertEqual(self.calls()[0]["command"], ["open", "about:blank"])
        self.assertIn("--headed", self.calls()[0]["options"])
        rc, output = self.execute({"action": "snapshot"})
        self.assertEqual(rc, 0, output)
        self.assertIn("--headed", self.calls()[1]["options"])
        rc, output = self.ops.execute_browser({"visible": False, "steps": [{"action": "launch"}]}, self.root)
        self.assertNotEqual(rc, 0)
        self.assertIn("close", output.lower())
        self.assertEqual(len(self.calls()), 2)
        rc, output = self.execute({"action": "close"})
        self.assertEqual(rc, 0, output)
        rc, output = self.execute({"action": "launch"})
        self.assertEqual(rc, 0, output)
        self.assertIn("--headed", self.calls()[-1]["options"])

    def test_visible_mode_is_retained_when_the_browser_ended_externally(self):
        rc, output = self.ops.execute_browser({"visible": True, "steps": [{"action": "launch"}]}, self.root)
        self.assertEqual(rc, 0, output)
        (self.root / "_browser" / "fake-launch").unlink()
        rc, output = self.execute({"action": "launch"})
        self.assertEqual(rc, 0, output)
        self.assertIn("--headed", self.calls()[-1]["options"])

    def test_failure_stops_the_batch_and_excludes_raw_stderr(self):
        self.start_browser()
        self.mode("fail")
        rc, output = self.execute({"action": "click", "ref": "e1"}, {"action": "snapshot"})
        self.assertEqual(rc, 7)
        self.assertIn("Unknown ref: e1", output)
        self.assertNotIn("fixture-secret-stderr", output)
        self.assertEqual([item["command"] for item in self.calls()], [["click", "@e1"]])

    def test_timeout_stops_the_batch(self):
        self.start_browser()
        self.mode("timeout")
        with patch.object(self.ops, "_STEP_TIMEOUT", 0.4):
            start = time.monotonic()
            rc, output = self.execute({"action": "snapshot"}, {"action": "title"})
            self.assertLess(time.monotonic() - start, 2.5)
        self.assertNotEqual(rc, 0)
        self.assertIn("timed out", output.lower())
        self.assertEqual(len(self.calls()), 1)

    def test_entire_request_has_one_time_budget(self):
        self.start_browser()
        self.mode("budget")
        with patch.object(self.ops, "_TOTAL_TIMEOUT", 0.5):
            started = time.monotonic()
            rc, output = self.execute({"action": "snapshot"}, {"action": "title"})
            self.assertLess(time.monotonic() - started, 2.5)
        self.assertNotEqual(rc, 0)
        self.assertIn("timed out", output.lower())

    def test_oversized_driver_output_stops_before_next_action(self):
        self.start_browser()
        self.mode("oversized")
        rc, output = self.execute({"action": "snapshot"}, {"action": "url"})
        self.assertNotEqual(rc, 0)
        self.assertIn("output limit", output.lower())
        self.assertLess(len(output), 1000)
        self.assertEqual(len(self.calls()), 1)

    def test_diagnostic_output_limit_explains_how_to_capture_again(self):
        self.start_browser()
        self.mode("diagnostic-at-limit")
        rc, output = self.execute({"action": "network"})
        self.assertEqual(rc, 0, output)
        self.assertIn("POST 404 Fetch", output)
        self.mode("diagnostic-over-limit")
        rc, output = self.execute({"action": "network"}, {"action": "title"})
        self.assertNotEqual(rc, 0)
        self.assertIn("64 KiB driver output limit", output)
        self.assertIn("Close the managed browser", output)
        self.assertIn("discards buffered diagnostics", output)
        self.assertEqual([call["command"] for call in self.calls()], [["network", "requests"]] * 2)

    def test_total_returned_content_is_bounded(self):
        self.start_browser()
        self.mode("long")
        rc, output = self.execute(*([{"action": "snapshot"}] * 8))
        self.assertEqual(rc, 0, output[:200])
        self.assertLessEqual(len(output.encode("utf-8")), 16 * 1024)
        self.assertIn("truncated", output.lower())
        self.assertIn("8.", output)

    def test_screenshot_is_a_generated_private_artifact(self):
        self.start_browser()
        rc, output = self.execute({"action": "screenshot"})
        self.assertEqual(rc, 0, output)
        path = Path(output.split("Screenshot: ", 1)[1].strip())
        self.assertEqual(path.parent, self.root.resolve() / "_browser" / "artifacts")
        self.assertTrue(path.read_bytes().startswith(b"\x89PNG\r\n\x1a\n"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)

    def test_symlinked_private_profile_is_rejected_before_any_action(self):
        self.mode("")
        (self.root / "_browser" / "profile").symlink_to(self.driver.parent, target_is_directory=True)
        rc, output = self.execute({"action": "open", "url": "http://127.0.0.1:8481"})
        self.assertNotEqual(rc, 0)
        self.assertIn("browser state", output.lower())
        self.assertFalse((self.root / "_browser" / "fake-calls.jsonl").exists())

    def test_user_chrome_target_rejects_close_launch_and_visible(self):
        for bad in (
            {"target": "beta", "steps": [{"action": "url"}]},
            {"target": "user_chrome", "visible": True, "steps": [{"action": "url"}]},
            {"target": "chrome", "visible": False, "steps": [{"action": "url"}]},
            {"target": "user_chrome", "steps": [{"action": "close"}]},
            {"target": "chrome", "steps": [{"action": "close"}]},
            {"target": "chrome_beta", "steps": [{"action": "launch"}]},
            {"target": "managed", "session": "flow", "steps": [{"action": "url"}]},
            {"target": "chrome", "session": "../bad", "steps": [{"action": "url"}]},
            {"steps": [{"action": "tab_select"}]},
            {"steps": [{"action": "tab_select", "tab": "--bad"}]},
        ):
            rc, msg = self.ops.execute_browser(bad, self.root)
            self.assertEqual(rc, 2, msg)

    def test_user_chrome_pins_tab_and_supports_named_sessions_and_strict_channels(self):
        fake_home = self.driver.parent / "uhome"
        chrome_port_file = self.ops._devtools_active_port_candidates(fake_home, "chrome")[0]
        beta_port_file = self.ops._devtools_active_port_candidates(fake_home, "chrome_beta")[0]
        chrome_port_file.parent.mkdir(parents=True, exist_ok=True)
        beta_port_file.parent.mkdir(parents=True, exist_ok=True)
        chrome_port_file.write_text("54321\n/devtools/browser/chrome-111\n", encoding="utf-8")
        beta_port_file.write_text("54322\n/devtools/browser/beta-222\n", encoding="utf-8")
        recorded = []

        def fake_cap(argv, cwd, env, timeout):
            if argv[1:] == ["--version"]:
                return 0, b"agent-browser 0.38.1\n"
            recorded.append((list(argv), cwd, dict(env)))
            cmd = argv[argv.index("--idle-timeout") + 2:]
            data = {}
            if cmd == ["tab", "list"]:
                data = {"tabs": [{"tabId": "t1", "targetId": "TID1", "title": "Main", "url": "https://example.test/p?q=1", "active": True}]}
            elif cmd[:2] == ["tab", "new"]:
                data = {"tabId": "t2", "title": "New", "url": cmd[2] if len(cmd) > 2 else "about:blank"}
            elif cmd[:2] == ["tab", "close"]:
                data = {"tabId": cmd[2] if len(cmd) > 2 else "t2"}
            elif cmd[0] == "tab":
                data = {"tabId": cmd[1], "title": "Sel", "url": "https://example.test/p"}
            return 0, json.dumps({"success": True, "data": data, "error": None}).encode("utf-8")

        with patch.object(self.ops, "real_user_home", return_value=fake_home), patch.object(
            self.ops, "_tcp_reachable", side_effect=lambda p, timeout=0.25: p in (54321, 54322)
        ), patch.object(self.ops, "_capture", side_effect=fake_cap):
            rc, out = self.ops.execute_browser(
                {
                    "target": "chrome",
                    "session": "flow",
                    "steps": [
                        {"action": "tabs"},
                        {"action": "tab_new", "url": "https://example.test/new"},
                        {"action": "tab_select", "tab": "t2"},
                        {"action": "tab_close", "tab": "t2"},
                    ],
                },
                self.root,
            )
            rc_b, out_b = self.ops.execute_browser(
                {"target": "chrome_beta", "steps": [{"action": "tabs"}]},
                self.root,
            )
        self.assertEqual(rc, 0, out)
        self.assertEqual(rc_b, 0, out_b)
        self.assertIn("https://example.test/p", out)
        self.assertNotIn("q=1", out)
        self.assertEqual(len(recorded), 5)
        for argv, cwd, env in recorded[:4]:
            opts = argv[: argv.index("--idle-timeout") + 2]
            self.assertEqual(opts[opts.index("--session") + 1], "u_flow")
            self.assertEqual(opts[opts.index("--cdp") + 1], "ws://127.0.0.1:54321/devtools/browser/chrome-111")
            self.assertIn("--pin-tab", opts)
            self.assertNotIn("--profile", opts)
            self.assertNotIn("--executable-path", opts)
            self.assertNotIn("--headed", opts)
            self.assertEqual(Path(env["HOME"]), self.root.resolve() / "_browser/home")
        beta_opts = recorded[4][0][: recorded[4][0].index("--idle-timeout") + 2]
        self.assertEqual(beta_opts[beta_opts.index("--session") + 1], "ub")
        self.assertEqual(beta_opts[beta_opts.index("--cdp") + 1], "ws://127.0.0.1:54322/devtools/browser/beta-222")
        self.assertTrue((self.root / "_browser/lock-chrome-u_flow").exists())
        self.assertTrue((self.root / "_browser/lock-chrome_beta-ub").exists())

    def test_chrome_target_never_falls_back_to_chrome_beta_port(self):
        fake_home = self.driver.parent / "beta_only_home"
        beta_port_file = self.ops._devtools_active_port_candidates(fake_home, "chrome_beta")[0]
        beta_port_file.parent.mkdir(parents=True, exist_ok=True)
        beta_port_file.write_text("9222\n/devtools/browser/beta-9222\n", encoding="utf-8")
        with patch.object(self.ops, "real_user_home", return_value=fake_home), patch.object(
            self.ops, "_tcp_reachable", side_effect=lambda p, timeout=0.25: p == 9222
        ):
            rc, out = self.ops.execute_browser({"target": "chrome", "steps": [{"action": "tabs"}]}, self.root)
        self.assertEqual(rc, 69, out)
        self.assertIn("Daily Google Chrome", out)
        self.assertIn("Do NOT switch to Computer Use", out)

    def test_user_chrome_unavailable_returns_69(self):
        fake_home = self.driver.parent / "empty_uhome"
        fake_home.mkdir(parents=True, exist_ok=True)
        with patch.object(self.ops, "real_user_home", return_value=fake_home), patch.object(
            self.ops, "_tcp_reachable", return_value=False
        ):
            rc, out = self.ops.execute_browser({"target": "user_chrome", "steps": [{"action": "tabs"}]}, self.root)
        self.assertEqual(rc, 69, out)


