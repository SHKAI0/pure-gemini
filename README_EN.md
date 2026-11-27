# Pure-Gemini (V4.7.1)

[![CI](https://github.com/SHKAI0/pure-gemini/actions/workflows/ci.yml/badge.svg)](https://github.com/SHKAI0/pure-gemini/actions/workflows/ci.yml)
[![Release](https://img.shields.io/github/v/release/SHKAI0/pure-gemini)](https://github.com/SHKAI0/pure-gemini/releases/latest)
[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

**Deterministic Local Engineering Harness + Built-In Core Workflow Skill Pack for Gemini Desktop, Claude Code, Antigravity, Cursor & Codex**

[中文文档 (README.md)](./README.md) | [Latest Release](https://github.com/SHKAI0/pure-gemini/releases/latest) | [Architecture](./ARCHITECTURE.md) | [Security Model](./SECURITY.md) | [Changelog](./CHANGELOG.md) | [Core Workflow Skill](./skills/pure-gemini-v4/SKILL.md)

---

## Why Pure-Gemini?

Prompt rules alone cannot stop the 5 most common failure modes of autonomous AI coding agents:

1. **Jumping straight into edits** when you only asked a question or wanted to brainstorm;
2. **Hard-to-undo regressions** or mutating your main working tree directly;
3. **Cloud DLP blocks or secret leaks** when scripts need local API keys;
4. **Cross-window amnesia & browser tab collisions** when running multiple chats concurrently;
5. **Unverified completion claims** where agents skip tests, self-approve diffs, or commit dirty state.

**Pure-Gemini V4.7** pairs a **zero-dependency Python stdlib execution engine** + **native macOS menu-bar companion** + **built-in Superpowers-grade engineering workflow playbooks**, upgrading soft prompt discipline into **kernel- and Git-enforced hard gates**:

| Workflow Stage | Prompt-Only Limitations | Pure-Gemini V4.7 Hard Enforcement |
|---|---|---|
| **Brainstorm / Q&A** | Agent ignores "don't edit yet" and writes files or clicks browser UI | **Kernel Read-Only Lock (`Plan Mode`)**: macOS `chflags uchg` blocks writes/renames/new files + **Browser Write Gate** (allows `snapshot`/`screenshot`, blocks `click`/`fill`/`open`) + per-project **Timed Unlock (auto-relock)** |
| **Planning & Rollback** | Scope creep in long chats; painful rollback after bad edits | **`SESSION_LEDGER.md` Contract** (`approved_goal` / `approved_files` / `non_goals`) with automatic **`SCOPE DRIFT`** alerts + automatic **Git / APFS `cp -cR` CoW snapshots** & 0.1s one-click undo |
| **Systematic Debugging** | Noisy logs blow context; missed cross-file callers | SQLite WAL incremental AST + FTS5/Trigram search + **PageRank dirty-boosted `CODE_MAP_COMPACT.md`** + **Error Dehydration** (`file:line -> error`) |
| **Signed-In Browser Reuse** | Repeated `Allow` popups, tab collisions, or Computer Use hijacking | Zero-dependency local **CDP single-WebSocket multiplexer** supporting dual isolated channels (`chrome` + `chrome_beta`) with per-session `--pin-tab` isolation |
| **Local Secret Management** | Pasting API keys triggers cloud DLP or leaks into receipts | **Local Secret Vault (`0o600`)**: stdin-only ingestion, automatic host subprocess injection, and dynamic exact-value scrubbing (`[REDACTED_SECRET_VAULT]`) |
| **Verify, Review & Ship** | Self-review bias, skipped tests, dirty commits | Auto recipe sniffing (`verify="auto"`) → `test_impact` → full `verify` → **zero-disconnect local `blind_review`** (`BLIND_REVIEW.md` + `REVIEW_FEEDBACK.json`) → **hermetic clean-archive `checkpoint`** |

> Note: Pure-Gemini is an independent open-source project under the MIT License. It is not affiliated with Google and never modifies Gemini Desktop's private configuration or bypasses host authorization prompts.

---

## Key Capabilities (V4.7.1)

- **Isolated Git Worktrees & Non-Git Folder Management**: Automatically provisions isolated Git worktree slots and supports adopting or APFS-cloning arbitrary non-Git folders into `~/ag-workspaces` with safe sync-back and automatic pre-sync backups.
- **Per-Project Plan Mode & Daemon Exemption**: Lock individual projects, grant timed execution windows (e.g. 30 minutes with automatic re-lock), and automatically exempt live background daemon directories (marked with `.pure-gemini-daemon`, `*.pid`, or `daemon_exempt: true`) plus `.pure-gemini-lockignore`.
- **Built-In Default Core Workflow Skill Pack** ([`skills/pure-gemini-v4/`](./skills/pure-gemini-v4/)):
  - `SKILL.md`: L0/L1/L2 Engagement Gate + harness protocol;
  - `references/brainstorm-and-contract.md`: 1-round lightweight Grill-Me with `(Recommended)` defaults + `SESSION_LEDGER` contract;
  - `references/systematic-debugging.md`: Root-cause debugging using dehydrated errors, `CODE_MAP_COMPACT.md`, and instant `undo_turn` safety nets;
  - `references/verify-review-ship.md`: Verification-before-completion, local independent blind review, and clean-archive checkpointing.
  - Fully compatible alongside external workflow libraries such as `obra/superpowers`.
- **Tri-Modal Interface (macOS / Linux / Windows)**:
  - **Native `stdio` MCP Server** (`pure_gemini_mcp.py`, 28 `pg_*` tools) + `.claude-plugin/plugin.json` manifest;
  - **Synchronous CLI** (`pure_gemini_supervisor.py call` / `pure_gemini_v4.py call`);
  - **Zero-Terminal File Mailbox + Native Folder Client** (macOS `kqueue` 0.0% idle CPU, automatic 15-minute idle sleep for slot daemons).

---

## Platform Support

| Platform | Capabilities | Installation |
|---|---|---|
| **macOS (Apple Silicon arm64)** | Full core engine + Native Swift Menu-Bar App + Seatbelt + `kqueue` + Chrome CDP reuse | [Download `.app` ZIP from Releases](https://github.com/SHKAI0/pure-gemini/releases/latest) or `scripts/install_local.sh` |
| **macOS (Intel x86_64)** | Full core engine + CLI + Web Dashboard + MCP (or build `.app` locally via `build_macos_app.py`) | `scripts/install_local.sh` |
| **Windows 10 / 11** | Full core engine + NTFS Junction workspaces + Chrome/Edge reuse + Web Dashboard + MCP (no native `.exe` tray shell) | `powershell -ExecutionPolicy Bypass -File scripts/install_windows.ps1` |
| **Linux** | Full core engine + Docker isolation + Web Dashboard + MCP + CLI | `scripts/install_local.sh` |

---

## Quick Start

### Option A: Gemini Desktop + macOS Menu-Bar Companion (Apple Silicon)

1. Download `PureGemini-4.7.1-macos-arm64.zip` from [GitHub Releases](https://github.com/SHKAI0/pure-gemini/releases/latest). Because this open-source build is ad-hoc signed (not notarized), run `xattr -dr com.apple.quarantine PureGemini.app` once before opening, then click **Install** → **Doctor**.
2. Upload **`pure-gemini-v4-skill-v4.7.1.zip`** from Releases in Gemini Desktop's **Skills Manager** (bundles both the harness protocol and all built-in engineering workflow playbooks in one ZIP), and connect `~/ag-workspaces` in **Connected Folders**.
3. Open a project from the menu bar, copy its per-project resume prompt, and toggle per-project Plan Mode / 30-minute timed unlocks as needed.

### Option B: Windows (PowerShell + Web Dashboard + MCP)

```powershell
git clone https://github.com/SHKAI0/pure-gemini.git
cd pure-gemini
powershell -ExecutionPolicy Bypass -File scripts/install_windows.ps1
```

For Gemini Desktop on Windows, upload **`pure-gemini-v4-skill-v4.7.1.zip`** and connect `~/ag-workspaces` in **Connected Folders**.

### Option C: Claude Code / Antigravity / Cursor / Codex (MCP + Plugin)

```bash
git clone https://github.com/SHKAI0/pure-gemini.git
cd pure-gemini
python3 pure_gemini_mcp.py --workspaces-root ~/ag-workspaces --state-root ~/ag-runner-state
```

Add to your MCP client config:

```json
{
  "mcpServers": {
    "pure-gemini": {
      "command": "python3",
      "args": ["-B", "/path/to/pure-gemini/pure_gemini_mcp.py"]
    }
  }
}
```

### Option D: Test & Package Locally (Python >= 3.9, Zero External Dependencies)

```bash
# Run the full regression suite
PYTHONWARNINGS=error python3 -m unittest discover -s tests -q

# Build release Skill ZIP (+ optional macOS App ZIP, desktop manifest, and SHA256SUMS)
python3 scripts/package_release.py
```

See [scripts/install_local.sh](./scripts/install_local.sh) for Linux/macOS CLI setup.

## License

MIT License — see [LICENSE](./LICENSE).
