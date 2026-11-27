"""
Local Secret Vault (`~/ag-runner-state/_secrets/`) with Dynamic Exact-Value Redaction Support.
Keeps project API keys strictly inside private `0o600` host storage (invisible to Connected Folders
and Gemini cloud chat), injects them into local subprocesses, and feeds exact values into redaction
so custom keys can never leak back into receipts or logs.
"""
from __future__ import annotations

import os
import pathlib
import re
import subprocess
import threading
import typing

from .git_ops import atomic_write_bytes, ensure_safe_ctl_path
from .platform_compat import hidden_subprocess_kwargs

SECRET_SCOPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")
SECRET_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,63}$")

FORBIDDEN_SECRET_KEYS = {
    "PATH", "HOME", "USER", "SHELL", "PWD", "TMPDIR", "TEMP", "TMP",
    "PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP", "PYTHONINSPECT", "PYTHONWARNINGS",
    "NODE_OPTIONS", "NODE_PATH", "RUBYOPT", "PERL5OPT", "JAVA_TOOL_OPTIONS",
    "LD_PRELOAD", "LD_LIBRARY_PATH", "DYLD_INSERT_LIBRARIES", "DYLD_LIBRARY_PATH",
    "DYLD_FRAMEWORK_PATH", "BASH_ENV", "ENV", "ZDOTDIR", "IFS",
    "GIT_SSH_COMMAND", "GIT_EXEC_PATH", "GIT_TEMPLATE_DIR", "GIT_CONFIG_GLOBAL",
    "GIT_CONFIG_SYSTEM", "GIT_CONFIG_PARAMETERS", "GIT_ASKPASS", "SSH_ASKPASS",
    "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
    "RIPGREP_CONFIG_PATH", "VIRTUAL_ENV",
}

_RUNTIME_SECRETS_LOCK = threading.RLock()
_RUNTIME_SECRET_VALUES: set[str] = set()


def register_runtime_secrets(values: typing.Iterable[str]) -> None:
    """Register exact secret values into the in-process redaction set."""
    with _RUNTIME_SECRETS_LOCK:
        for raw in values:
            val = str(raw or "").strip()
            if len(val) >= 6:
                _RUNTIME_SECRET_VALUES.add(val)


def snapshot_runtime_secrets() -> list[str]:
    """Return registered exact secrets sorted longest-first to avoid partial masking."""
    with _RUNTIME_SECRETS_LOCK:
        return sorted(_RUNTIME_SECRET_VALUES, key=len, reverse=True)


def clear_runtime_secrets() -> None:
    """Clear registered dynamic secrets (mainly for isolated unit tests)."""
    with _RUNTIME_SECRETS_LOCK:
        _RUNTIME_SECRET_VALUES.clear()


def scrub_exact_secrets(text: str, extra_values: typing.Iterable[str] | None = None) -> str:
    if not text:
        return text
    candidates = set(snapshot_runtime_secrets())
    if extra_values:
        for v in extra_values:
            sv = str(v or "").strip()
            if len(sv) >= 6:
                candidates.add(sv)
    if not candidates:
        return text
    out = text
    for secret in sorted(candidates, key=len, reverse=True):
        if secret in out:
            out = out.replace(secret, "[REDACTED_SECRET_VAULT]")
    return out


def _normalize_scope(scope: str) -> str:
    cleaned = (scope or "global").strip() or "global"
    if not SECRET_SCOPE_RE.match(cleaned) or cleaned in {".", ".."}:
        raise ValueError(f"INVALID_SECRET_SCOPE: `{scope}`")
    return cleaned


def _normalize_key(key: str) -> str:
    cleaned = (key or "").strip().upper()
    if not SECRET_KEY_RE.match(cleaned):
        raise ValueError(f"INVALID_SECRET_KEY: `{key}` (must match `^[A-Z][A-Z0-9_]{{1,63}}$`).")
    if cleaned in FORBIDDEN_SECRET_KEYS or cleaned.startswith(("DYLD_", "LD_", "GIT_")):
        raise ValueError(f"FORBIDDEN_SECRET_KEY: `{cleaned}` cannot be overridden via Local Secret Vault.")
    return cleaned


def _vault_file(state_root: pathlib.Path, scope: str) -> pathlib.Path:
    st_root = state_root.resolve()
    vault_dir = st_root / "_secrets"
    ensure_safe_ctl_path(st_root, vault_dir)
    existed = vault_dir.is_dir()
    vault_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "nt":
        if not existed:
            try:
                who = subprocess.run(["whoami"], capture_output=True, text=True, timeout=5, **hidden_subprocess_kwargs())
                user_id = (who.stdout or "").strip()
                if user_id:
                    subprocess.run(
                        [
                            "icacls",
                            str(vault_dir),
                            "/inheritance:r",
                            "/grant:r",
                            f"{user_id}:(OI)(CI)F",
                            "*S-1-5-18:(OI)(CI)F",
                            "*S-1-5-32-544:(OI)(CI)F",
                        ],
                        capture_output=True,
                        timeout=10,
                        **hidden_subprocess_kwargs(),
                    )
            except OSError:
                pass
    else:
        try:
            os.chmod(vault_dir, 0o700)
        except OSError:
            pass
    fpath = vault_dir / f"{_normalize_scope(scope)}.env"
    ensure_safe_ctl_path(vault_dir, fpath)
    return fpath


def _parse_env_lines(raw_text: str) -> dict[str, str]:
    items: dict[str, str] = {}
    for line in raw_text.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        k = k.strip()
        if not SECRET_KEY_RE.match(k) or k in FORBIDDEN_SECRET_KEYS or k.startswith(("DYLD_", "LD_", "GIT_")):
            continue
        v = v.strip()
        if len(v) >= 2 and v[0] == v[-1] and v[0] in {"'", '"'}:
            v = v[1:-1]
        items[k] = v
    return items


def _serialize_env_lines(items: dict[str, str]) -> bytes:
    lines = ["# Pure-Gemini Local Secret Vault (0o600; never sync to Connected Folders)"]
    for k in sorted(items):
        safe_v = str(items[k]).replace("\r", "").replace("\n", "")
        lines.append(f"{k}={safe_v}")
    return ("\n".join(lines) + "\n").encode("utf-8")


def _read_scope_dict(state_root: pathlib.Path, scope: str) -> dict[str, str]:
    fpath = _vault_file(state_root, scope)
    if not fpath.is_file():
        return {}
    return _parse_env_lines(fpath.read_text(encoding="utf-8", errors="replace"))


def set_secret(state_root: pathlib.Path, scope: str, key: str, value: str) -> dict:
    norm_scope = _normalize_scope(scope)
    norm_key = _normalize_key(key)
    clean_val = str(value or "").replace("\r", "").replace("\n", "")
    if not clean_val:
        raise ValueError("Secret value cannot be empty; use delete_secret to remove a key.")
    items = _read_scope_dict(state_root, norm_scope)
    items[norm_key] = clean_val
    fpath = _vault_file(state_root, norm_scope)
    atomic_write_bytes(fpath, _serialize_env_lines(items), mode=0o600)
    register_runtime_secrets([clean_val])
    return {"scope": norm_scope, "key": norm_key, "length": len(clean_val), "stored": True}


def set_secrets_from_dotenv(state_root: pathlib.Path, scope: str, dotenv_text: str) -> dict:
    norm_scope = _normalize_scope(scope)
    parsed = _parse_env_lines(dotenv_text)
    if not parsed:
        raise ValueError("No valid KEY=VALUE pairs found (forbidden system keys are ignored).")
    items = _read_scope_dict(state_root, norm_scope)
    for k, v in parsed.items():
        if v:
            items[_normalize_key(k)] = v
    fpath = _vault_file(state_root, norm_scope)
    atomic_write_bytes(fpath, _serialize_env_lines(items), mode=0o600)
    register_runtime_secrets(items.values())
    return {"scope": norm_scope, "keys_updated": sorted(parsed.keys()), "total_keys": len(items)}


def delete_secret(state_root: pathlib.Path, scope: str, key: str) -> dict:
    norm_scope = _normalize_scope(scope)
    norm_key = _normalize_key(key)
    items = _read_scope_dict(state_root, norm_scope)
    existed = norm_key in items
    items.pop(norm_key, None)
    fpath = _vault_file(state_root, norm_scope)
    if items:
        atomic_write_bytes(fpath, _serialize_env_lines(items), mode=0o600)
    elif fpath.exists():
        fpath.unlink(missing_ok=True)
    return {"scope": norm_scope, "key": norm_key, "deleted": existed}


def list_secret_keys(state_root: pathlib.Path, scope: str = "") -> dict:
    """List ONLY key names and value lengths (never returning plaintext secret values)."""
    st_root = state_root.resolve()
    vault_dir = st_root / "_secrets"
    if scope.strip():
        norm_scope = _normalize_scope(scope)
        items = _read_scope_dict(st_root, norm_scope)
        return {
            "scope": norm_scope,
            "keys": [{"key": k, "length": len(v)} for k, v in sorted(items.items())],
        }
    scopes: dict[str, list[dict]] = {}
    if vault_dir.is_dir() and not vault_dir.is_symlink():
        for f in sorted(vault_dir.glob("*.env")):
            if f.is_file() and not f.is_symlink():
                sc = f.stem
                items = _parse_env_lines(f.read_text(encoding="utf-8", errors="replace"))
                scopes[sc] = [{"key": k, "length": len(v)} for k, v in sorted(items.items())]
    return {"scopes": scopes}


def load_project_secret_env(state_root: pathlib.Path, project_name: str = "") -> dict[str, str]:
    """
    Load merged `global` + `<project_name>` secrets for host subprocess injection
    and register every loaded value into the active runtime redaction registry.
    """
    merged: dict[str, str] = {}
    try:
        merged.update(_read_scope_dict(state_root, "global"))
    except ValueError:
        pass
    if project_name.strip():
        try:
            merged.update(_read_scope_dict(state_root, project_name.strip()))
        except ValueError:
            pass
    if merged:
        register_runtime_secrets(merged.values())
    return merged
