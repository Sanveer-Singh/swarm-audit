#!/usr/bin/env python3
"""Worktree lifecycle: create (with env/port/db seeding), merge, remove, quarantine.

All operations are journaled by the caller. Quarantine (F09) renames a corrupt
worktree aside and frees its port/db instead of deleting evidence.
"""
from __future__ import annotations

import argparse
import json
import shutil
import socket
import subprocess
from pathlib import Path

from admission import file_lock
from swarm_lib import cfg, current_run_dir, dump_json, load_config, load_json, now_iso, repo_root


def git(args: list[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=False)


def worktrees_dir(config: dict) -> Path:
    return Path.home() / ".swarm-audit" / "worktrees" / cfg(config, "project.name", "project")


def allocations_path(run_dir: Path) -> Path:
    return run_dir / "worktree-allocations.json"


def _port_free(port: int) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        try:
            sock.bind(("127.0.0.1", port))
            return True
        except OSError:
            return False


def global_ports_path() -> Path:
    return Path.home() / ".swarm-audit" / "ports.json"


def allocate_port(config: dict, run_dir: Path, task_id: str) -> int:
    """Bind-probed, cross-run allocation under a file lock (F07)."""
    low, high = cfg(config, "worktree.port_range", [5600, 5999])
    gpath = global_ports_path()
    with file_lock(gpath.with_suffix(".lock")):
        registry = load_json(gpath) if gpath.exists() else {}
        used = {int(p) for p in registry}
        chosen = None
        for port in range(low, high + 1):
            if port in used:
                continue
            if _port_free(port):
                chosen = port
                break
        if chosen is None:
            raise RuntimeError(f"port_exhausted:{low}-{high}")
        registry[str(chosen)] = {"run": run_dir.name, "task": task_id, "at": now_iso()}
        dump_json(gpath, registry)
    allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
    allocs[task_id] = {**allocs.get(task_id, {}), "port": chosen}
    dump_json(allocations_path(run_dir), allocs)
    return chosen


def release_port(run_dir: Path, task_id: str) -> None:
    gpath = global_ports_path()
    if not gpath.exists():
        return
    with file_lock(gpath.with_suffix(".lock")):
        registry = load_json(gpath)
        registry = {
            p: meta for p, meta in registry.items()
            if not (meta.get("run") == run_dir.name and meta.get("task") == task_id)
        }
        dump_json(gpath, registry)


def is_registered_worktree(root: Path, wt_path: Path) -> bool:
    """True iff wt_path is currently registered in `git worktree list --porcelain`."""
    proc = git(["worktree", "list", "--porcelain"], root)
    if proc.returncode != 0:
        return False
    target = str(wt_path.resolve())
    if Path("a").resolve() == Path("A").resolve():
        target = target.casefold()
    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            listed = str(Path(line[len("worktree "):].strip()).resolve())
            if Path("a").resolve() == Path("A").resolve():
                listed = listed.casefold()
            if listed == target:
                return True
    return False


def verify_ready(config: dict, run_dir: Path, task_id: str, expected_path: str | None = None) -> dict:
    """Verify a worktree setup completed: git worktree + allocation/port + setup_ok."""
    allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
    alloc = allocs.get(task_id)
    has_alloc = bool(
        isinstance(alloc, dict)
        and not alloc.get("quarantined")
        and alloc.get("path")
        and alloc.get("branch")
        and isinstance(alloc.get("port"), int)
    )
    setup_ok = bool(has_alloc and alloc.get("status") == "ready" and alloc.get("setup_ok") is True)
    wt_path = Path(alloc["path"]) if has_alloc else (Path(expected_path) if expected_path else None)
    path_matches = True
    if has_alloc and expected_path:
        p1, p2 = str(Path(alloc["path"]).resolve()), str(Path(expected_path).resolve())
        path_matches = (p1.casefold() == p2.casefold()) if Path("a").resolve() == Path("A").resolve() else (p1 == p2)
    git_wt = bool(wt_path and wt_path.exists() and is_registered_worktree(repo_root(config), wt_path))
    ready = bool(has_alloc and path_matches and setup_ok and git_wt)
    return {
        "ready": ready,
        "checks": {
            "git_worktree": git_wt,
            "allocation": has_alloc and path_matches,
            "setup_ok": setup_ok,
        },
    }


def _cleanup_failed_create(root: Path, run_dir: Path, task_id: str, path: Path, branch: str) -> None:
    release_port(run_dir, task_id)
    git(["worktree", "remove", "--force", str(path)], root)
    shutil.rmtree(path, ignore_errors=True)
    git(["branch", "-D", branch], root)
    git(["worktree", "prune"], root)
    try:
        apath = allocations_path(run_dir)
        if apath.exists():
            allocs = load_json(apath)
            if task_id in allocs and allocs[task_id].get("status") != "ready":
                allocs.pop(task_id, None)
                dump_json(apath, allocs)
    except Exception:  # noqa: BLE001 - best-effort cleanup on rollback
        pass


def create(config: dict, run_dir: Path, task_id: str, base_commit: str) -> dict:
    root = repo_root(config)
    allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
    active = [a for a in allocs.values() if a.get("path") and not a.get("quarantined")]
    max_wt = cfg(config, "caps.max_worktrees", 10)
    if len(active) >= max_wt:
        return {"ok": False, "reason": f"max_worktrees:{max_wt}"}
    branch = f"swarm/{run_dir.name}/{task_id}"
    path = worktrees_dir(config) / f"{run_dir.name}-{task_id}"
    existing = allocs.get(task_id)
    if path.exists():
        if existing and verify_ready(config, run_dir, task_id, expected_path=str(path))["ready"]:
            # crash-safe idempotent create (F06): return the existing verified allocation
            return {"ok": True, "path": str(path), "branch": existing.get("branch", branch),
                    "port": existing.get("port"), "existing": True}
        return {"ok": False, "reason": "worktree_exists_unallocated", "path": str(path)}
    result = git(["worktree", "add", "-b", branch, str(path), base_commit], root)
    if result.returncode != 0:
        return {"ok": False, "reason": result.stderr[-500:], "path": str(path)}
    steps = {"worktree": True, "port": False, "env": False, "setup": False}
    try:
        port = allocate_port(config, run_dir, task_id)
        steps["port"] = True
        env_lines = [f"SWARM_TASK={task_id}", f"SWARM_PORT={port}"]
        db_template = cfg(config, "worktree.db_template")
        if db_template and (root / db_template).exists():
            db_dest = path / Path(db_template).name
            shutil.copy2(root / db_template, db_dest)
            env_lines.append(f"SWARM_DB={db_dest.name}")
        env_file = cfg(config, "worktree.env_file", ".worktree-env")
        (path / env_file).write_text("\n".join(env_lines) + "\n", encoding="utf-8")
        steps["env"] = True
        setup = cfg(config, "worktree.setup_script")
        setup_result = None
        if setup:
            proc = subprocess.run(setup, shell=True, cwd=path, text=True, capture_output=True, check=False, timeout=600)
            setup_result = {"exit_code": proc.returncode, "tail": (proc.stdout + proc.stderr)[-800:]}
            if proc.returncode != 0:
                _cleanup_failed_create(root, run_dir, task_id, path, branch)
                return {
                    "ok": False,
                    "reason": f"setup_script_failed:exit_{proc.returncode}",
                    "path": str(path),
                    "setup": setup_result,
                }
        steps["setup"] = True
        allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
        allocs[task_id] = {
            **allocs.get(task_id, {}),
            "path": str(path),
            "branch": branch,
            "port": port,
            "created": now_iso(),
            "steps": steps,
            "setup_ok": True,
            "status": "ready",
        }
        dump_json(allocations_path(run_dir), allocs)
    except Exception:
        # Roll back port, git worktree, branch, and partial allocation so recovery
        # never mistakes an incomplete directory for a usable worktree.
        _cleanup_failed_create(root, run_dir, task_id, path, branch)
        raise
    return {"ok": True, "path": str(path), "branch": branch, "port": port, "setup": setup_result}


def merge(config: dict, run_dir: Path, task_id: str, *, mode: str | None = None, dry_run: bool = False) -> dict:
    """Build a candidate merge on an isolated worktree, run integration gates
    against that exact commit, and advance the target branch only on PASS."""
    import gates

    root = repo_root(config)
    allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
    alloc = allocs.get(task_id)
    if not alloc:
        return {"ok": False, "reason": "no_allocation"}
    wt = Path(alloc["path"])
    # New files (tests-first!) must be staged too — `commit -am` misses untracked (F05).
    # Swarm-seeded runtime files (env file, db copy) must never reach the merge.
    env_file = cfg(config, "worktree.env_file", ".worktree-env")
    seeded = {env_file}
    db_template = cfg(config, "worktree.db_template")
    if db_template:
        seeded.add(Path(db_template).name)
    excludes = [f":!{name}" for name in seeded]
    # Build artifacts are never legitimate course output (mirrors course_verify).
    excludes += [":!*.pyc", ":!*.pyo", ":(exclude,glob)**/__pycache__/**", ":(exclude,glob)__pycache__/**"]
    git(["add", "-A", "--", ".", *excludes], wt)
    commit = git(["commit", "-m", f"swarm-audit {run_dir.name} {task_id}"], wt)

    def _benign(rel: str) -> bool:
        parts = rel.replace("\\", "/").split("/")
        return Path(rel).name in seeded or "__pycache__" in parts or rel.endswith((".pyc", ".pyo"))

    status = git(["status", "--porcelain"], wt)
    leftover = [
        line for line in status.stdout.splitlines()
        if line.strip() and not _benign(line[3:].strip().strip('"').rstrip("/"))
    ]
    if leftover:
        return {"ok": False, "reason": f"uncommitted_after_commit:{leftover[:5]}"}

    base_head = git(["rev-parse", "--verify", "HEAD^{commit}"], root).stdout.strip()
    candidate_wt = worktrees_dir(config) / f"{run_dir.name}-{task_id}.integrate"
    if candidate_wt.exists():
        git(["worktree", "remove", "--force", str(candidate_wt)], root)
        shutil.rmtree(candidate_wt, ignore_errors=True)
    add_res = git(["worktree", "add", "--detach", str(candidate_wt), base_head], root)
    if add_res.returncode != 0:
        return {"ok": False, "reason": f"candidate_worktree_failed:{add_res.stderr[-400:]}"}

    try:
        merge_res = git(
            ["merge", "--no-ff", alloc["branch"], "-m", f"integrate {task_id} ({run_dir.name})"],
            candidate_wt,
        )
        if merge_res.returncode != 0:
            git(["merge", "--abort"], candidate_wt)
            return {
                "ok": False,
                "reason": "merge_conflict",
                "detail": merge_res.stdout[-500:] + merge_res.stderr[-500:],
            }
        candidate_commit = git(["rev-parse", "HEAD"], candidate_wt).stdout.strip()
        gate_result = gates.execute(
            config,
            candidate_wt,
            candidate_commit,
            mode=mode,
            only=None,
            dry_run=dry_run,
            integrate=True,
        )
        receipt_path = run_dir / "gate-receipts" / f"integrate-{candidate_commit[:12]}.json"
        dump_json(receipt_path, gate_result)
        if not gate_result.get("passed") or gate_result.get("commit") != candidate_commit:
            return {
                "ok": False,
                "reason": "integration_gates_failed",
                "candidate_commit": candidate_commit,
                "gate_receipt": str(receipt_path),
            }
        # Verify target branch did not move while gating the candidate commit.
        current_head = git(["rev-parse", "--verify", "HEAD^{commit}"], root).stdout.strip()
        if current_head != base_head:
            return {
                "ok": False,
                "reason": "target_head_moved",
                "expected_base": base_head,
                "actual_head": current_head,
                "candidate_commit": candidate_commit,
            }
        ff_res = git(["merge", "--ff-only", candidate_commit], root)
        if ff_res.returncode != 0:
            return {
                "ok": False,
                "reason": f"ff_advance_failed:{ff_res.stderr[-400:]}",
                "candidate_commit": candidate_commit,
            }
        final_head = git(["rev-parse", "HEAD"], root).stdout.strip()
        return {
            "ok": True,
            "merge_commit": final_head,
            "gate_receipt": str(receipt_path),
            "commit_output": commit.stdout[-300:],
        }
    finally:
        git(["worktree", "remove", "--force", str(candidate_wt)], root)
        shutil.rmtree(candidate_wt, ignore_errors=True)
        git(["worktree", "prune"], root)


def remove(config: dict, run_dir: Path, task_id: str) -> dict:
    root = repo_root(config)
    allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
    alloc = allocs.get(task_id)
    if not alloc:
        return {"ok": False, "reason": "no_allocation"}
    result = git(["worktree", "remove", "--force", alloc["path"]], root)
    git(["branch", "-D", alloc["branch"]], root)
    release_port(run_dir, task_id)
    allocs.pop(task_id, None)
    dump_json(allocations_path(run_dir), allocs)
    return {"ok": result.returncode == 0, "reason": result.stderr[-300:] if result.returncode else None}


def quarantine(config: dict, run_dir: Path, task_id: str) -> dict:
    """Rename a corrupt/suspect worktree aside; free port and allocation; keep evidence."""
    allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
    alloc = allocs.get(task_id)
    if not alloc:
        return {"ok": False, "reason": "no_allocation"}
    src = Path(alloc["path"])
    dest = src.with_name(src.name + ".quarantine")
    try:
        src.rename(dest)
    except OSError as exc:
        return {"ok": False, "reason": f"rename_failed:{exc}"}
    git(["worktree", "prune"], repo_root(config))
    release_port(run_dir, task_id)
    allocs[task_id] = {"quarantined": str(dest), "at": now_iso()}
    dump_json(allocations_path(run_dir), allocs)
    return {"ok": True, "quarantined": str(dest)}


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("cmd", choices=["create", "merge", "remove", "quarantine", "list"])
    parser.add_argument("--task-id", default=None)
    parser.add_argument("--base-commit", default="HEAD")
    parser.add_argument("--mode", default=None)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    config = load_config()
    run_dir = current_run_dir(config)
    if run_dir is None:
        print("FAIL worktree: CURRENT missing")
        return 1
    if args.cmd == "list":
        allocs = load_json(allocations_path(run_dir)) if allocations_path(run_dir).exists() else {}
        print(json.dumps(allocs, indent=2))
        return 0
    if not args.task_id:
        print("FAIL worktree: --task-id required")
        return 1
    fn = {"create": create, "merge": merge, "remove": remove, "quarantine": quarantine}[args.cmd]
    if args.cmd == "create":
        result = create(config, run_dir, args.task_id, args.base_commit)
    elif args.cmd == "merge":
        result = merge(config, run_dir, args.task_id, mode=args.mode, dry_run=args.dry_run)
    else:
        result = fn(config, run_dir, args.task_id)
    print(json.dumps(result, indent=2))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
