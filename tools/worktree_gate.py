#!/usr/bin/env python3
"""Parallel git worktree agent runner with SHA-256 locked pytest gate."""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import os
from pathlib import Path
import random
import shlex
import subprocess
import sys
import tempfile
import time


EXCLUDED_PARTS = {"__pycache__", ".pytest_cache", ".venv", "venv", ".opencode", ".git"}
EXCLUDED_SUFFIXES = (".pyc", ".pyo")


def log(msg: str) -> None:
    sys.stderr.write(f"[worktree_gate] {msg}\n")
    sys.stderr.flush()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def snapshot_targets(repo_root: Path, targets: list[str]) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for target in targets:
        target_path = (repo_root / target).resolve()
        if not target_path.exists():
            raise FileNotFoundError(f"Locked pytest target does not exist: {target}")
        if target_path.is_file():
            rel = target_path.relative_to(repo_root).as_posix()
            hashes[rel] = sha256_file(target_path)
        else:
            for root, _, files in os.walk(target_path):
                root_p = Path(root)
                if any(part in EXCLUDED_PARTS for part in root_p.parts):
                    continue
                for fname in sorted(files):
                    fpath = root_p / fname
                    if fpath.suffix in EXCLUDED_SUFFIXES:
                        continue
                    rel = fpath.relative_to(repo_root).as_posix()
                    hashes[rel] = sha256_file(fpath)
    if not hashes:
        raise ValueError("No files found in --pytest-target")
    return hashes


def verify_locked_targets(wt_root: Path, expected_hashes: dict[str, str]) -> tuple[bool, str]:
    for rel, expected in expected_hashes.items():
        fpath = wt_root / rel
        if not fpath.is_file():
            return False, f"locked target deleted or missing: {rel}"
        actual = sha256_file(fpath)
        if actual != expected:
            return False, f"locked target SHA-256 mismatch: {rel}"
    return True, "ok"


def build_agent_command(template: str, prompt: str) -> list[str]:
    tokens = shlex.split(template)
    if not tokens:
        raise ValueError("--agent-cmd must not be empty")
    replaced = False
    cmd: list[str] = []
    for tok in tokens:
        if tok == "{prompt}":
            cmd.append(prompt)
            replaced = True
        elif "{prompt}" in tok:
            cmd.append(tok.replace("{prompt}", prompt))
            replaced = True
        else:
            cmd.append(tok)
    if not replaced:
        cmd.append(prompt)
    return cmd


def stage_untracked_files(wt_root: Path) -> None:
    res = subprocess.run(
        ["git", "status", "--porcelain", "-uall"],
        cwd=wt_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    untracked: list[str] = []
    for line in res.stdout.splitlines():
        if not line.startswith("?? "):
            continue
        rel = line[3:].strip()
        if rel.startswith('"') and rel.endswith('"'):
            rel = rel[1:-1]
        parts = Path(rel).parts
        if any(part in EXCLUDED_PARTS for part in parts):
            continue
        if rel.endswith(EXCLUDED_SUFFIXES):
            continue
        untracked.append(rel)
    if untracked:
        subprocess.run(
            ["git", "add", "-N", "--", *untracked],
            cwd=wt_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        )


def run_worker(
    worker_id: int,
    wt_root: Path,
    agent_cmd_template: str,
    prompt: str,
    pytest_cmd: str,
    targets: list[str],
    expected_hashes: dict[str, str],
) -> tuple[int, bool, str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{wt_root}{os.pathsep}{env['PYTHONPATH']}" if env.get("PYTHONPATH") else str(wt_root)
    cmd = build_agent_command(agent_cmd_template, prompt)

    log(f"worker-{worker_id}: starting in {wt_root}")
    proc = None
    for attempt in range(3):
        proc = subprocess.run(
            cmd,
            cwd=wt_root,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
        )
        combined = f"{proc.stdout}\n{proc.stderr}".lower()
        if proc.returncode == 0:
            break
        if ("sqlite" in combined or "database is locked" in combined or "busy" in combined) and attempt < 2:
            backoff = 1.0 + random.uniform(0.3, 1.5) * (attempt + 1)
            log(f"worker-{worker_id}: transient SQLite busy error, retrying in {backoff:.2f}s")
            time.sleep(backoff)
            continue
        break

    assert proc is not None
    if proc.returncode != 0:
        err_tail = (proc.stderr or proc.stdout)[-800:].strip()
        return worker_id, False, f"agent exited {proc.returncode}: {err_tail}", ""

    ok_hash, hash_msg = verify_locked_targets(wt_root, expected_hashes)
    if not ok_hash:
        return worker_id, False, hash_msg, ""

    stage_untracked_files(wt_root)

    pytest_parts = shlex.split(pytest_cmd)
    for target in targets:
        if target not in pytest_parts:
            pytest_parts.append(target)

    test_proc = subprocess.run(
        pytest_parts,
        cwd=wt_root,
        env=env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
    )
    if test_proc.returncode != 0:
        tail = (test_proc.stdout + "\n" + test_proc.stderr)[-800:].strip()
        return worker_id, False, f"pytest failed ({test_proc.returncode}): {tail}", ""

    diff_proc = subprocess.run(
        ["git", "diff", "--no-color", "HEAD"],
        cwd=wt_root,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        check=True,
    )
    diff_text = diff_proc.stdout
    if not diff_text.strip():
        return worker_id, False, "empty diff", ""

    return worker_id, True, "passed", diff_text


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run parallel git worktree workers with locked pytest verification.")
    parser.add_argument("--pytest-target", nargs="+", required=True, help="Locked test file(s) or directory(ies).")
    prompt_group = parser.add_mutually_exclusive_group(required=True)
    prompt_group.add_argument("--prompt", help="Prompt text for worker agents.")
    prompt_group.add_argument("--prompt-file", help="Path to file containing worker prompt.")
    parser.add_argument("--workers", type=int, default=4, help="Number of parallel worktrees (default: 4).")
    parser.add_argument(
        "--agent-cmd",
        default="opencode run --auto --model opencode/deepseek-v4.1-flash-free {prompt}",
        help="Worker CLI template containing {prompt}.",
    )
    parser.add_argument("--pytest-cmd", default="pytest -q", help="Pytest command to run inside each worktree.")
    parser.add_argument("--best-only", action="store_true", help="Print only the smallest passing git diff.")
    args = parser.parse_args(argv)

    if args.workers < 1:
        parser.error("--workers must be >= 1")

    prompt = args.prompt if args.prompt is not None else Path(args.prompt_file).read_text(encoding="utf-8")

    repo_root = Path(
        subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=True,
        ).stdout.strip()
    ).resolve()

    expected_hashes = snapshot_targets(repo_root, args.pytest_target)
    log(f"Locked {len(expected_hashes)} test file(s): {', '.join(sorted(expected_hashes))}")

    base_tmp = Path("/tmp/opencode") if Path("/tmp/opencode").is_dir() else Path(tempfile.gettempdir())
    worktree_dirs: list[Path] = []
    passing_results: list[tuple[int, str]] = []

    with tempfile.TemporaryDirectory(prefix="wt_gate_", dir=base_tmp) as sandbox_root:
        sandbox_path = Path(sandbox_root)
        try:
            for idx in range(1, args.workers + 1):
                wt_dir = sandbox_path / f"worker_{idx}"
                subprocess.run(
                    ["git", "worktree", "add", "--detach", str(wt_dir), "HEAD"],
                    cwd=repo_root,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    check=True,
                )
                worktree_dirs.append(wt_dir)

            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                futures = [
                    pool.submit(
                        run_worker,
                        idx + 1,
                        wt_dir,
                        args.agent_cmd,
                        prompt,
                        args.pytest_cmd,
                        args.pytest_target,
                        expected_hashes,
                    )
                    for idx, wt_dir in enumerate(worktree_dirs)
                ]
                for fut in as_completed(futures):
                    worker_id, ok, msg, diff_text = fut.result()
                    if ok:
                        log(f"worker-{worker_id}: PASS (diff {len(diff_text)} bytes)")
                        passing_results.append((worker_id, diff_text))
                    else:
                        log(f"worker-{worker_id}: FAIL ({msg})")
        finally:
            for wt_dir in worktree_dirs:
                subprocess.run(
                    ["git", "worktree", "remove", "--force", str(wt_dir)],
                    cwd=repo_root,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                )
            subprocess.run(
                ["git", "worktree", "prune"],
                cwd=repo_root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
            )

    if not passing_results:
        log("No workers passed the locked pytest gate.")
        return 1

    passing_results.sort(key=lambda item: (len(item[1]), len(item[1].splitlines()), item[0]))
    if args.best_only:
        best_id, best_diff = passing_results[0]
        log(f"Emitting smallest passing diff from worker-{best_id}")
        sys.stdout.write(best_diff)
        if not best_diff.endswith("\n"):
            sys.stdout.write("\n")
    else:
        for worker_id, diff_text in passing_results:
            log(f"Emitting passing diff from worker-{worker_id}")
            sys.stdout.write(diff_text)
            if not diff_text.endswith("\n"):
                sys.stdout.write("\n")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
