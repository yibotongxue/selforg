"""Reconstruct Commit0 workspaces at time checkpoints from tool trajectories.

Pure-stdlib driver: pairs outer ``sub_tool_call`` timestamps with sub-harness
tool calls, maps wall-clock timestamps to active execution time (compressing
host-sleep gaps), and replays bash/write/edit calls inside an offline Docker
container (network tools and pytest/pip stubbed out, preserving real shell cwd
and /tmp state across calls). It snapshots at 5..30 minute active-time marks,
grades snapshots with the pristine Commit0 grader in separate offline
containers, and checks final source equality against Harbor's live export.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime as dt
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time

REPO_ROOT = Path(__file__).resolve().parents[2]
IMAGE = "selforg-c0-base:latest"
CHECKPOINTS_SEC = [300, 600, 900, 1200, 1500, 1800]

TASKS = ["flask", "sqlparse", "duo", "trio"]
JOBS = [
    {"key": "pi-single", "label": "Pi single", "subharness": "pi",
     "dir": "runs/harbor-ds/ds3-single-thinking-max"},
    {"key": "claude-single", "label": "Claude single", "subharness": "claude",
     "dir": "runs/harbor-cc/cc-single-max"},
    {"key": "pi-hybrid", "label": "Pi hybrid", "subharness": "pi",
     "dir": "runs/harbor-ds/ds3-hybrid-thinking-max"},
    {"key": "claude-hybrid", "label": "Claude hybrid", "subharness": "claude",
     "dir": "runs/harbor-cc/cc-hybrid-max"},
]

REPLAY_ENV_PATH = "/opt/replay-bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"

PY_WRAPPER = r'''#!/usr/local/bin/python3
import ast, os, sys

REAL = "/usr/local/bin/python3"
DROP_DOTTED = {"os.system", "os.popen", "pytest.main", "system", "popen"}

def clean(src):
    try:
        tree = ast.parse(src)
    except Exception:
        return src
    keep = []
    for node in tree.body:
        val = None
        if isinstance(node, ast.Expr):
            val = node.value
        elif isinstance(node, ast.Assign):
            val = node.value
        if isinstance(val, ast.Call):
            f = val.func
            dotted = ""
            if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name):
                dotted = f.value.id + "." + f.attr
            elif isinstance(f, ast.Name):
                dotted = f.id
            if dotted.startswith("subprocess.") or dotted in DROP_DOTTED or dotted.endswith(".popen"):
                continue
        keep.append(node)
    tree.body = keep
    try:
        return ast.unparse(tree)
    except Exception:
        return src

args = sys.argv[1:]
if args and args[0] == "-m" and len(args) > 1 and args[1] == "pytest":
    sys.exit(0)
if args and args[0] == "-m" and len(args) > 1 and args[1] in ("pip", "build"):
    sys.exit(1)
if args and args[0] == "-":
    src = clean(sys.stdin.read())
    os.execv(REAL, [REAL, "-c", src] + args[1:])
elif args and args[0] == "-c" and len(args) >= 2:
    src = clean(args[1])
    os.execv(REAL, [REAL, "-c", src] + args[2:])
else:
    os.execv(REAL, [REAL] + args)
'''

ENTRY_PY = '''import json, sys
from pathlib import Path
from commit0_grader import evaluate_tree
cfg = json.loads(Path("/tests/config.json").read_text())
out = evaluate_tree(Path("/work"), Path("/tests/pristine"), cfg, Path("/tmp/vlogs"))
print("RESULT_JSON:" + json.dumps(out))
'''

IGNORE_PATTERNS = shutil.ignore_patterns(".git", "__pycache__", ".pytest_cache", "*.pyc")


def parse_iso_epoch(text: str) -> float:
    return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()


def extract_traj_calls(jsonl_path: Path, subharness: str) -> tuple[list[tuple[str, dict]], float | None]:
    calls: list[tuple[str, dict]] = []
    first_ts: float | None = None
    for line in jsonl_path.read_text(encoding="utf-8", errors="replace").splitlines():
        if not line.startswith("{"):
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if first_ts is None and ev.get("timestamp"):
            try:
                first_ts = parse_iso_epoch(ev["timestamp"])
            except ValueError:
                pass
        if subharness == "pi":
            if ev.get("type") == "tool_execution_start":
                calls.append((ev.get("toolName") or "", ev.get("args") or {}))
        else:
            if ev.get("type") == "assistant":
                for block in (ev.get("message", {}).get("content") or []):
                    if isinstance(block, dict) and block.get("type") == "tool_use":
                        calls.append((block.get("name") or "", block.get("input") or {}))
    return calls, first_ts


def align_calls_to_timestamps(
    calls: list[tuple[str, dict]], sub_events: list[tuple[float, str]]
) -> list[tuple[float, str, dict]]:
    """Pair trajectory calls with outer event timestamps (same clock)."""
    out: list[tuple[float, str, dict]] = []
    if len(calls) == len(sub_events):
        out = [(ts, name, args) for (name, args), (ts, _ev_name) in zip(calls, sub_events)]
        return out
    i = j = 0
    while i < len(calls) and j < len(sub_events):
        cname = calls[i][0].lower()
        ename = sub_events[j][1].lower()
        if cname == ename:
            out.append((sub_events[j][0], calls[i][0], calls[i][1]))
            i += 1
            j += 1
            continue
        lookahead_j = next((k for k in range(j + 1, min(j + 8, len(sub_events))) if sub_events[k][1].lower() == cname), None)
        lookahead_i = next((k for k in range(i + 1, min(i + 8, len(calls))) if calls[k][0].lower() == ename), None)
        if lookahead_j is not None and (lookahead_i is None or (lookahead_j - j) <= (lookahead_i - i)):
            j = lookahead_j
        elif lookahead_i is not None:
            i = lookahead_i
        else:
            i += 1
            j += 1
    return out


def build_suspend_mapper(rel_points: list[float], min_gap_sec: float = 600.0, compressed_to: float = 2.0):
    """Return monotone mapper removing host-sleep wall-clock jumps from active time."""
    pts = sorted(set([0.0] + [float(p) for p in rel_points if p >= 0]))
    jumps: list[tuple[float, float]] = []
    prev = 0.0
    for p in pts:
        if p - prev > min_gap_sec:
            jumps.append((prev, p))
        prev = p

    def map_sec(r: float) -> float:
        mapped = float(r)
        for a, b in jumps:
            span = b - a
            if r >= b:
                mapped -= (span - compressed_to)
            elif r > a:
                mapped -= (span - compressed_to) * ((r - a) / span)
        return mapped

    return map_sec, jumps


def load_trial_timeline(trial_dir: Path, subharness: str) -> dict:
    evs = []
    with (trial_dir / "agent/selforg/events.jsonl").open(encoding="utf-8") as fh:
        for line in fh:
            if line.strip():
                evs.append(json.loads(line))
    t0 = min(e["created_at"] for e in evs if e["kind"] == "goal_created")
    stop_evs = [e["created_at"] for e in evs if e["kind"] == "runner_stopped"]
    t_end = (max(stop_evs) if stop_evs else max(e["created_at"] for e in evs)) - t0

    sub_by_actor: dict[str, list[tuple[float, str]]] = defaultdict(list)
    all_sub_rel: list[float] = []
    for e in evs:
        if e["kind"] == "sub_tool_call":
            sub_by_actor[e["actor"]].append((float(e["created_at"]), str(e.get("data", {}).get("tool", ""))))
            all_sub_rel.append(float(e["created_at"]) - t0)

    map_sec, jumps = build_suspend_mapper(all_sub_rel + [t_end])
    t_end_mapped = map_sec(t_end)

    actors = sorted({p.name[len("subharness-"):-len(".jsonl")] for p in (trial_dir / "agent/selforg").glob("subharness-*.jsonl")} | set(sub_by_actor))
    all_calls: list[tuple[float, str, str, dict]] = []
    actor_stats = {}
    for actor in actors:
        sf = trial_dir / f"agent/selforg/subharness-{actor}.jsonl"
        if not sf.is_file():
            continue
        calls, first_ts = extract_traj_calls(sf, subharness)
        ev_list = sorted(sub_by_actor.get(actor, []))
        filtered = ev_list
        if first_ts is not None:
            filtered = [(ts, n) for ts, n in ev_list if ts >= first_ts - 2.0]
        paired = align_calls_to_timestamps(calls, filtered)
        exact = len(paired) == len(calls)
        for ts, name, args in paired:
            all_calls.append((round(map_sec(ts - t0), 3), actor, name, args))
        actor_stats[actor] = {
            "traj_calls": len(calls), "sub_events": len(ev_list),
            "used_sub_events": len(filtered), "paired": len(paired), "exact": exact,
        }
    all_calls.sort(key=lambda x: (x[0], x[1]))
    return {
        "t0": t0,
        "t_end_rel": round(t_end_mapped, 3),
        "suspend_jumps_removed": len(jumps),
        "suspend_seconds_removed": round(sum((b - a) - 2.0 for a, b in jumps), 1),
        "calls": all_calls,
        "actor_stats": actor_stats,
    }


MUTATING_RE = re.compile(
    r"(?<![0-9>])>>?(?![>&|])(?!\s*/dev/null)"
    r"|write_text|write_bytes|\.write\(|open\(|apply_patch|Begin Patch|sed\s+-i|\btee\s+"
    r"|\bcp\s+|\bmv\s+|\brm\s+|\bmkdir\s+|\binstall\s+",
)


def is_mutating_bash(cmd: str) -> bool:
    return bool(MUTATING_RE.search(cmd or ""))


CD_RE = re.compile(r"(?:^|&&|\|\||;|\n)\s*cd(?:\s+([^;&|\n]+?))?(?=\s*(?:&&|\|\||;|$|\n))")


def update_cwd_from_bash(cwd: str, cmd: str) -> str:
    import posixpath
    cur = cwd or "/app"
    for m in CD_RE.finditer(cmd or ""):
        raw = (m.group(1) or "").strip()
        if raw.startswith(("'", '"')) and raw.endswith(raw[0]) and len(raw) >= 2:
            raw = raw[1:-1]
        if not raw or raw == "~":
            cur = "/root"
        elif raw == "-":
            continue
        else:
            cur = posixpath.normpath(posixpath.join(cur, raw))
    return cur


def map_target_path(root_app: Path, root_tmp: Path, raw: str) -> Path:
    if raw.startswith("/app/"):
        return root_app / raw[len("/app/"):]
    if raw == "/app":
        return root_app
    if raw.startswith("/tmp/"):
        return root_tmp / raw[len("/tmp/"):]
    if raw.startswith("/"):
        return root_app / raw.lstrip("/")
    return root_app / raw


def apply_write_or_edit(root_app: Path, root_tmp: Path, name: str, args: dict, cwd: str = "/app") -> str | None:
    low = name.lower()
    raw_path = args.get("file_path") or args.get("path") or ""
    if raw_path and not raw_path.startswith("/"):
        raw_path = str(Path(cwd) / raw_path)
    if low == "write":
        p = map_target_path(root_app, root_tmp, raw_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(args.get("content", ""), encoding="utf-8")
        return None
    if low in ("edit", "multiedit"):
        p = map_target_path(root_app, root_tmp, raw_path)
        if not p.is_file():
            return f"missing file {p}"
        text = p.read_text(encoding="utf-8", errors="replace")
        edits = args.get("edits")
        if not edits:
            edits = [{"oldText": args.get("old_string", ""), "newText": args.get("new_string", ""),
                      "replaceAll": bool(args.get("replace_all"))}]
        for ed in edits:
            old = ed.get("oldText", ed.get("old_string", ""))
            new = ed.get("newText", ed.get("new_string", ""))
            if not old or old not in text:
                return f"old_string not found in {p.name}"
            if ed.get("replaceAll") or ed.get("replace_all"):
                text = text.replace(old, new)
            else:
                text = text.replace(old, new, 1)
        p.write_text(text, encoding="utf-8")
        return None
    return None


def is_source_file(rel: Path) -> bool:
    parts = rel.parts
    if "tests" in parts or any(part.startswith(".") for part in parts[:-1]):
        return False
    return rel.suffix == ".py"


def py_tree_map(root: Path) -> dict[str, str]:
    out = {}
    for p in root.rglob("*.py"):
        rel = p.relative_to(root)
        if not is_source_file(rel):
            continue
        try:
            out[str(rel)] = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            pass
    return out


def compare_py_trees(replay_root: Path, truth_root: Path) -> dict:
    a, b = py_tree_map(replay_root), py_tree_map(truth_root)
    keys = set(a) | set(b)
    equal = [k for k in keys if k in a and k in b and a[k] == b[k]]
    diff = sorted(k for k in keys if k in a and k in b and a[k] != b[k])
    only_a = sorted(k for k in keys if k in a and k not in b)
    only_b = sorted(k for k in keys if k in b and k not in a)
    return {
        "union_files": len(keys),
        "equal_files": len(equal),
        "equal_ratio": round(len(equal) / len(keys), 4) if keys else 1.0,
        "diff_count": len(diff),
        "only_replay": len(only_a),
        "only_truth": len(only_b),
        "diff_sample": diff[:8],
    }


def run_cmd(cmd: list[str], timeout: int = 60) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)


def setup_replay_container(app_dir: Path, tmp_dir: Path) -> str:
    proc = run_cmd([
        "docker", "run", "-d", "--network", "none", "--label", "selforg-replay=1",
        "-v", f"{app_dir}:/app", "-v", f"{tmp_dir}:/tmp", "-w", "/app",
        IMAGE, "sleep", "7200",
    ], timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"docker run failed: {proc.stderr[-400:]}")
    cid = proc.stdout.strip()
    setup_py = (
        "import os, pathlib\n"
        "b = pathlib.Path('/opt/replay-bin'); b.mkdir(parents=True, exist_ok=True)\n"
        f"(b/'python3').write_text({PY_WRAPPER!r})\n"
        f"(b/'python').write_text({PY_WRAPPER!r})\n"
        "for n in ('python3','python'):\n"
        "    os.chmod(b/n, 0o755)\n"
        "(b/'pytest').write_text('#!/bin/sh\\nexit 0\\n')\n"
        "os.chmod(b/'pytest', 0o755)\n"
        "for n in ('pip','pip3','curl','wget'):\n"
        "    (b/n).write_text('#!/bin/sh\\nexit 1\\n')\n"
        "    os.chmod(b/n, 0o755)\n"
    )
    p2 = run_cmd(["docker", "exec", cid, "python3", "-c", setup_py], timeout=30)
    if p2.returncode != 0:
        run_cmd(["docker", "rm", "-f", cid])
        raise RuntimeError(f"container setup failed: {p2.stderr[-400:]}")
    return cid


def copy_snapshot(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=IGNORE_PATTERNS)


def grade_snapshot(snapshot_dir: Path, tests_dir: Path, grader_dir: Path) -> dict:
    cmd = [
        "docker", "run", "--rm", "--network", "none", "--label", "selforg-replay=1",
        "-v", f"{snapshot_dir}:/work:ro",
        "-v", f"{tests_dir}:/tests:ro",
        "-v", f"{grader_dir}:/grader:ro",
        "-w", "/grader",
        IMAGE, "python3", "/grader/entry.py",
    ]
    for attempt in (1, 2):
        try:
            proc = run_cmd(cmd, timeout=600)
            for line in proc.stdout.splitlines():
                if line.startswith("RESULT_JSON:"):
                    data = json.loads(line[len("RESULT_JSON:"):])
                    return {k: data.get(k) for k in ("reward", "passed", "denominator", "failed", "timed_out", "per_pkg")}
            err = f"rc={proc.returncode} stderr={proc.stderr[-200:]}"
        except subprocess.TimeoutExpired:
            err = "grader container timeout 600s"
    return {"reward": None, "error": err}


def replay_and_grade_one(job: dict, task: str, work_root: Path, keep_snapshots: bool = False) -> dict:
    base = REPO_ROOT / job["dir"]
    trial_dirs = sorted(base.glob(f"commit0-{task}__*"))
    if len(trial_dirs) != 1:
        raise RuntimeError(f"expected 1 trial dir for {job['key']}/{task}, got {trial_dirs}")
    trial_dir = trial_dirs[0]
    timeline = load_trial_timeline(trial_dir, job["subharness"])
    official_reward = json.loads((trial_dir / "verifier/reward.json").read_text()).get("reward")

    tdir = work_root / f"{job['key']}-{task}"
    app_dir = tdir / "app"
    tmp_dir = tdir / "tmp"
    snaps_root = tdir / "snaps"
    for d in (app_dir, tmp_dir, snaps_root):
        d.mkdir(parents=True, exist_ok=True)

    skeleton_repo = REPO_ROOT / f"runs/commit0-tasks/commit0-{task}/environment/repo"
    pkgs = ["flask"] if task == "flask" else ["sqlparse"] if task == "sqlparse" else ["sqlparse", "cachetools"] if task == "duo" else ["sqlparse", "cachetools", "flask"]
    for pkg in pkgs:
        dest = app_dir / pkg if len(pkgs) > 1 else app_dir
        shutil.copytree(skeleton_repo / pkg, dest, dirs_exist_ok=True, ignore=IGNORE_PATTERNS)

    cid = setup_replay_container(app_dir, tmp_dir)
    calls = [c for c in timeline["calls"] if c[0] <= timeline["t_end_rel"]]
    cp_iter = iter(CHECKPOINTS_SEC)
    next_cp = next(cp_iter, None)
    saved_snaps: dict[int, Path] = {}

    def snap_at(minutes_mark: int) -> Path:
        dst = snaps_root / f"{minutes_mark // 60}m"
        copy_snapshot(app_dir, dst)
        saved_snaps[minutes_mark] = dst
        return dst

    bash_total = 0
    bash_executed = 0
    bash_nonzero = 0
    bash_timeouts = 0
    write_edit_applied = 0
    edit_misses = 0
    env_path_arg = f"PATH={REPLAY_ENV_PATH}"
    cwd_by_actor: dict[str, str] = defaultdict(lambda: "/app")

    try:
        for rel_sec, actor, name, args in calls:
            while next_cp is not None and rel_sec > next_cp:
                snap_at(next_cp)
                next_cp = next(cp_iter, None)
            if rel_sec > CHECKPOINTS_SEC[-1]:
                break
            low = name.lower()
            cwd = cwd_by_actor[actor]
            if low in ("write", "edit", "multiedit"):
                err = apply_write_or_edit(app_dir, tmp_dir, name, args, cwd=cwd)
                if err:
                    edit_misses += 1
                else:
                    write_edit_applied += 1
            elif low == "bash":
                cmd = str(args.get("command") or "")
                bash_total += 1
                wrapped = "trap 'printf \"\\n__SELFORG_CWD__%s\\n\" \"$PWD\"' EXIT\n" + cmd
                try:
                    p = run_cmd([
                        "docker", "exec", "-w", cwd, "-e", env_path_arg, "-e", "PYTHONDONTWRITEBYTECODE=1",
                        cid, "timeout", "-k", "1", "5", "bash", "-c", wrapped,
                    ], timeout=12)
                    marker_cwd = None
                    for line in (p.stdout or "").splitlines():
                        if line.startswith("__SELFORG_CWD__"):
                            marker_cwd = line[len("__SELFORG_CWD__"):].strip()
                    if marker_cwd is None and ("chdir" in (p.stderr or "").lower() or p.returncode == 127):
                        cwd = "/app"
                        p = run_cmd([
                            "docker", "exec", "-w", cwd, "-e", env_path_arg, "-e", "PYTHONDONTWRITEBYTECODE=1",
                            cid, "timeout", "-k", "1", "5", "bash", "-c", wrapped,
                        ], timeout=12)
                        for line in (p.stdout or "").splitlines():
                            if line.startswith("__SELFORG_CWD__"):
                                marker_cwd = line[len("__SELFORG_CWD__"):].strip()
                    if marker_cwd and marker_cwd.startswith(("/app", "/tmp", "/root")):
                        cwd_by_actor[actor] = marker_cwd
                    elif is_mutating_bash(cmd):
                        cwd_by_actor[actor] = update_cwd_from_bash(cwd, cmd)
                    if is_mutating_bash(cmd):
                        bash_executed += 1
                        if p.returncode != 0:
                            bash_nonzero += 1
                            if p.returncode in (124, 137):
                                bash_timeouts += 1
                except subprocess.TimeoutExpired:
                    bash_timeouts += 1
        while next_cp is not None:
            snap_at(next_cp)
            next_cp = next(cp_iter, None)
        final_snap = snaps_root / "final_replay"
        copy_snapshot(app_dir, final_snap)
    finally:
        run_cmd(["docker", "rm", "-f", cid], timeout=30)

    truth_workspace = trial_dir / "artifacts/logs/artifacts/workspace"
    fidelity = compare_py_trees(final_snap, truth_workspace) if truth_workspace.is_dir() else None

    tests_dir = REPO_ROOT / f"runs/commit0-tasks/commit0-{task}/tests"
    checkpoints_result = []
    # Parallelize package grading across checkpoints inside this trial via a pool
    grader_dir = work_root / "_grader"
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = {pool.submit(grade_snapshot, sp, tests_dir, grader_dir): cp
                for cp, sp in sorted(saved_snaps.items())}
        by_cp = {}
        for fut in as_completed(futs):
            cp = futs[fut]
            by_cp[cp] = fut.result()
    for cp in CHECKPOINTS_SEC:
        r = by_cp[cp]
        checkpoints_result.append({
            "minute": cp // 60,
            "sec": cp,
            "reward": r.get("reward"),
            "passed": r.get("passed"),
            "denominator": r.get("denominator"),
            "failed": r.get("failed"),
        })
    final_reward_info = grade_snapshot(final_snap, tests_dir, grader_dir)

    result = {
        "job": job["key"],
        "job_label": job["label"],
        "subharness": job["subharness"],
        "task": task,
        "trial_dir": str(trial_dir.relative_to(REPO_ROOT)),
        "t_end_rel": timeline["t_end_rel"],
        "suspend_jumps_removed": timeline["suspend_jumps_removed"],
        "suspend_seconds_removed": timeline["suspend_seconds_removed"],
        "actor_stats": timeline["actor_stats"],
        "bash_total": bash_total,
        "bash_executed": bash_executed,
        "bash_nonzero": bash_nonzero,
        "bash_timeouts": bash_timeouts,
        "write_edit_applied": write_edit_applied,
        "edit_misses": edit_misses,
        "checkpoints": checkpoints_result,
        "replay_final": final_reward_info,
        "official_reward": official_reward,
        "fidelity_vs_final_workspace": fidelity,
    }
    if not keep_snapshots:
        shutil.rmtree(tdir, ignore_errors=True)
    return result


def prepare_grader_dir(target: Path) -> None:
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO_ROOT / "evals/harbor/commit0_grader.py", target / "commit0_grader.py")
    (target / "entry.py").write_text(ENTRY_PY, encoding="utf-8")


def main(argv=None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--jobs", default=",".join(j["key"] for j in JOBS))
    parser.add_argument("--tasks", default=",".join(TASKS))
    parser.add_argument("--workers", type=int, default=4, help="concurrent trials (each runs 6 parallel graders)")
    parser.add_argument("--output", default="runs/score-time/results.json")
    parser.add_argument("--keep-snapshots", action="store_true")
    args = parser.parse_args(argv)

    jobs_sel = [j for j in JOBS if j["key"] in args.jobs.split(",")]
    tasks_sel = [t for t in TASKS if t in args.tasks.split(",")]
    work_root = REPO_ROOT / "runs/score-time/_work"
    work_root.mkdir(parents=True, exist_ok=True)
    prepare_grader_dir(work_root / "_grader")

    pairs = [(job, task) for job in jobs_sel for task in tasks_sel]
    results: list[dict] = []
    t_start = time.time()
    outer_workers = min(args.workers, 3)
    with ThreadPoolExecutor(max_workers=outer_workers) as pool:
        futs = {pool.submit(replay_and_grade_one, job, task, work_root, args.keep_snapshots): (job, task)
                for job, task in pairs}
        for fut in as_completed(futs):
            job, task = futs[fut]
            try:
                r = fut.result()
                results.append(r)
                cps = " ".join(f"{c['minute']}m:{c['reward']:.3f}" if c["reward"] is not None else f"{c['minute']}m:ERR" for c in r["checkpoints"])
                fid = r["fidelity_vs_final_workspace"] or {}
                print(f"[{time.time()-t_start:6.1f}s] DONE {job['key']}/{task} | {cps} | final_replay={r['replay_final'].get('reward')} official={r['official_reward']} eq_files={fid.get('equal_ratio')} diff={fid.get('diff_count')}", flush=True)
            except Exception as exc:
                print(f"FAILED {job['key']}/{task}: {exc}", flush=True)
                results.append({"job": job["key"], "task": task, "error": str(exc)})

    results.sort(key=lambda r: (r.get("job", ""), r.get("task", "")))
    out_path = Path(args.output)
    if not out_path.is_absolute():
        out_path = REPO_ROOT / out_path
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")
    print(f"Wrote {out_path} ({len(results)} results)", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
