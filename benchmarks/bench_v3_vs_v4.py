#!/usr/bin/env python3
"""
Portable V3.0 vs V4.1 Scale & Idle-CPU Benchmark Harness.
Measures empirical `resource.getrusage` CPU time (parent + child processes) across identical
wall-clock windows (`idle_window_s`) for paced `0.2s` V3 polling vs V4 `KqueueWorkspaceWatcher`.
Usage: python3 benchmarks/bench_v3_vs_v4.py --files 5000
"""
from __future__ import annotations

import argparse
import json
import pathlib
import resource
import sys
import tempfile
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from ag_v3_lib.ast_graph import build_bidirectional_graph as v3_build_graph
from ag_v3_lib.hermetic_git import (
    compute_metadata_fingerprint as v3_meta_fp,
    compute_verify_tree_hash as v3_tree_hash,
)
from ag_v4_lib.git_ops import FastTreeHasher, list_all_verify_inputs, sh_git
from ag_v4_lib.kqueue_watcher import KqueueWorkspaceWatcher
from ag_v4_lib.sqlite_index import IncrementalCodeIndex


def _total_process_cpu_seconds() -> float:
    self_ru = resource.getrusage(resource.RUSAGE_SELF)
    child_ru = resource.getrusage(resource.RUSAGE_CHILDREN)
    return (
        self_ru.ru_utime
        + self_ru.ru_stime
        + child_ru.ru_utime
        + child_ru.ru_stime
    )


def run_benchmark(n_files: int, idle_window_s: float = 0.6) -> dict:
    with tempfile.TemporaryDirectory(prefix=f"pg_bench_{n_files}_") as tmp:
        root = pathlib.Path(tmp).resolve()
        repo = root / "repo"
        ctl_dir = root / "ctl"
        req_dir = ctl_dir / "requests"
        repo.mkdir()
        req_dir.mkdir(parents=True)

        sh_git(["init", "-q"], cwd=repo)
        sh_git(["config", "user.email", "bench@users.noreply.github.com"], cwd=repo)
        sh_git(["config", "user.name", "BenchRunner"], cwd=repo)
        sh_git(["config", "core.untrackedCache", "true"], cwd=repo)

        n_code = max(100, n_files // 5)
        for i in range(n_files):
            pkg_dir = repo / f"pkg_{i % 50:02d}"
            pkg_dir.mkdir(parents=True, exist_ok=True)
            if i < n_code:
                (pkg_dir / f"mod_{i:05d}.py").write_text(
                    f"class Service_{i}:\n"
                    f"    def compute_metric_{i}(self, x: int) -> int:\n"
                    f"        return x * {i + 1}\n",
                    encoding="utf-8",
                )
            else:
                (pkg_dir / f"asset_{i:05d}.json").write_text(f'{{"id": {i}}}\n', encoding="utf-8")

        sh_git(["add", "-A"], cwd=repo)
        sh_git(["commit", "-q", "-m", "initial"], cwd=repo)
        sh_git(["status", "--porcelain=v1", "-z", "-uall"], cwd=repo)

        dirty_target = repo / "pkg_00" / "mod_00000.py"
        dirty_target.write_text(
            "class Service_0:\n"
            "    def compute_metric_0(self, x: int) -> int:\n"
            "        return x * 999\n"
            "    def specialCamelCaseHook(self) -> str:\n"
            "        return 'ok'\n",
            encoding="utf-8",
        )

        t0 = time.perf_counter()
        _ = v3_tree_hash(repo)
        v3_hash_ms = round((time.perf_counter() - t0) * 1000, 2)

        hasher = FastTreeHasher()
        t0 = time.perf_counter()
        _ = hasher.compute(repo, repo / ".git")
        v4_hash_cold_ms = round((time.perf_counter() - t0) * 1000, 2)

        t0 = time.perf_counter()
        _ = hasher.compute(repo, repo / ".git")
        v4_hash_warm_ms = round((time.perf_counter() - t0) * 1000, 2)

        # Single V3 poll latency
        t0 = time.perf_counter()
        _ = v3_meta_fp(repo)
        v3_idle_poll_ms = round((time.perf_counter() - t0) * 1000, 2)

        # Paced V3 0.2s-cadence idle loop bounded strictly to `idle_window_s` wall-clock window
        v3_polls_completed = 0
        wall_v3_start = time.perf_counter()
        deadline_v3 = wall_v3_start + idle_window_s
        cpu_v3_start = _total_process_cpu_seconds()
        while True:
            tick_start = time.perf_counter()
            if tick_start >= deadline_v3 and v3_polls_completed > 0:
                break
            _ = v3_meta_fp(repo)
            v3_polls_completed += 1
            now = time.perf_counter()
            if now >= deadline_v3:
                break
            next_tick = min(tick_start + 0.2, deadline_v3)
            if next_tick > now:
                time.sleep(next_tick - now)
        v3_idle_window_cpu_ms = round(max(0.0, (_total_process_cpu_seconds() - cpu_v3_start) * 1000), 3)
        v3_idle_window_wall_ms = round((time.perf_counter() - wall_v3_start) * 1000, 2)

        # Empirical V4 KqueueWorkspaceWatcher idle block over the same `idle_window_s` window
        watcher = KqueueWorkspaceWatcher(req_dir, ctl_dir, repo / ".git", repo)
        try:
            watch_backend = "kqueue" if getattr(watcher, "_kq", None) is not None else "poll_fallback"
            wall_v4_start = time.perf_counter()
            cpu_v4_start = _total_process_cpu_seconds()
            events = watcher.wait_events(timeout=idle_window_s)
            v4_idle_window_cpu_ms = round(max(0.0, (_total_process_cpu_seconds() - cpu_v4_start) * 1000), 3)
            v4_idle_window_wall_ms = round((time.perf_counter() - wall_v4_start) * 1000, 2)
            spurious_events = len(events)
        finally:
            watcher.close()

        rel_files = list_all_verify_inputs(repo)
        t0 = time.perf_counter()
        _ = v3_build_graph(repo, rel_files)
        v3_ast_ms = round((time.perf_counter() - t0) * 1000, 2)

        with tempfile.TemporaryDirectory(prefix="pg_idx_") as idx_tmp:
            idx = IncrementalCodeIndex(pathlib.Path(idx_tmp) / "code_index.db")
            try:
                _, _, cold_stats = idx.sync_worktree(repo, rel_files)
                if cold_stats["reparsed"] != n_code:
                    raise RuntimeError(f"Benchmark cold AST sync mismatch: expected {n_code}, got {cold_stats}")
                time.sleep(0.005)
                dirty_target.write_text(dirty_target.read_text(encoding="utf-8") + "# touch\n", encoding="utf-8")
                t0 = time.perf_counter()
                _, _, inc_stats = idx.sync_worktree(repo, rel_files)
                v4_ast_inc_ms = round((time.perf_counter() - t0) * 1000, 2)
                if inc_stats["reparsed"] != 1:
                    raise RuntimeError(f"Benchmark incremental AST cache regression: expected reparsed=1, got {inc_stats}")

                t0 = time.perf_counter()
                _ = idx.search_code("compute_metric_0", limit=8)
                bm25_ms = round((time.perf_counter() - t0) * 1000, 3)

                t0 = time.perf_counter()
                _ = idx.search_code("CamelCaseHook", limit=8)
                trigram_ms = round((time.perf_counter() - t0) * 1000, 3)
            finally:
                idx.close()

        return {
            "files": n_files,
            "code_files": n_code,
            "idle_measurement_window_s": idle_window_s,
            "watch_backend": watch_backend,
            "v3_tree_hash_ms": v3_hash_ms,
            "v4_tree_hash_cold_ms": v4_hash_cold_ms,
            "v4_tree_hash_warm_ms": v4_hash_warm_ms,
            "v3_idle_single_poll_ms": v3_idle_poll_ms,
            "v3_idle_polls_in_window": v3_polls_completed,
            "v3_idle_window_wall_ms": v3_idle_window_wall_ms,
            "v3_idle_window_cpu_ms": v3_idle_window_cpu_ms,
            "v4_idle_window_wall_ms": v4_idle_window_wall_ms,
            "v4_idle_window_cpu_ms": v4_idle_window_cpu_ms,
            "v4_idle_spurious_wakeups": spurious_events,
            "v3_ast_full_ms": v3_ast_ms,
            "v4_ast_cold_ms": cold_stats["elapsed_ms"],
            "v4_ast_incremental_1file_ms": v4_ast_inc_ms,
            "v4_ast_reparsed": inc_stats["reparsed"],
            "v4_search_bm25_ms": bm25_ms,
            "v4_search_trigram_ms": trigram_ms,
        }


def main() -> None:
    ap = argparse.ArgumentParser(description="Benchmark Pure-Gemini V3.0 vs V4.1")
    ap.add_argument("--files", type=int, default=5000, help="Total synthetic files in temp Git repo")
    ap.add_argument("--idle-window", type=float, default=0.6, help="Idle watcher measurement window in seconds")
    args = ap.parse_args()
    res = run_benchmark(max(100, args.files), idle_window_s=max(0.1, args.idle_window))
    print(json.dumps(res, indent=2))


if __name__ == "__main__":
    main()
