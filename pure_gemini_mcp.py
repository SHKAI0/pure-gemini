#!/usr/bin/env python3
"""
Pure-Gemini V4.3 Zero-Dependency MCP Server Entrypoint (`~/pure_gemini_mcp.py` / `pure-gemini-mcp`).
Exposes deterministic Git worktree slots, clean-archive checkpoint gates, optional Docker `--network none` sandboxes,
SQLite FTS5/AST blast-radius search, headless UI probes, and line-level review gates over standard `stdio` JSON-RPC 2.0.
"""
from __future__ import annotations

import argparse
import sys

from ag_v4_lib.git_ops import expand_user_path, real_user_home
from ag_v4_lib.mcp_server import HarnessBridge, MCPStdioServer
from ag_v4_lib.platform_compat import configure_utf8_stdio


def main() -> None:
    # Keep raw binary stdout exclusively for MCP JSON-RPC frames; route any accidental prints to stderr.
    rpc_in = sys.stdin.buffer
    rpc_out = sys.stdout.buffer
    sys.stdout = sys.stderr
    configure_utf8_stdio()

    home = real_user_home()
    ap = argparse.ArgumentParser(description="Pure-Gemini V4.3 Native stdio MCP Server")
    ap.add_argument("--workspaces-root", default=str(home / "ag-workspaces"), help="Workspace slots root (default: ~/ag-workspaces)")
    ap.add_argument("--state-root", default=str(home / "ag-runner-state"), help="Private runner state root (default: ~/ag-runner-state)")
    ap.add_argument("--slot", default="", help="Optional default slot name when running per-project MCP")
    ap.add_argument("--policy", default=None, choices=["turbo", "standard"], help="Optional host policy mode override")
    args = ap.parse_args()

    ws_root = expand_user_path(args.workspaces_root)
    st_root = expand_user_path(args.state_root)
    bridge = HarnessBridge(ws_root, st_root, default_slot=args.slot, policy_mode=args.policy)
    server = MCPStdioServer(bridge)
    try:
        server.serve_stdio(in_stream=rpc_in, out_stream=rpc_out)
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
