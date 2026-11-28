"""
Rollout runner: calls the review agent on a batch of tasks and scores results.

Usage:
  python -m src.runner --split train --limit 10
  python -m src.runner --split selection
  python -m src.runner --split train --model claude-haiku-4-5-20251001 --output data/run_001.jsonl
  python -m src.runner --split test --tasks data/tasks.json      # original v1 dataset

Uses the `claude` CLI via the OAuth session — no ANTHROPIC_API_KEY needed.
The CLI reuses its own prompt cache across calls in the same process run.

Output is JSONL — one record per line. Every task produces a record, including
tasks that failed or timed out (``status`` = "error" / "timeout", score 0.0),
so means are never silently computed over successes only.

Resume: pass --output to an existing file. A record is reused only if it
succeeded *and* was produced with the same skill text (sha256) and model.
Failed, timed-out and stale records are re-run; if any are dropped, the old
file is kept next to it as ``<name>.stale-<timestamp>.jsonl``.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import threading
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path

from src.backend import complete
from src.paths import DATA_DIR, SKILL_PATH, TASKS_V2_PATH  # anchored at the repo root
from src.scorer import score_review

# ─── constants ────────────────────────────────────────────────────────────────

DEFAULT_MODEL   = "claude-haiku-4-5-20251001"
DEFAULT_TASKS   = TASKS_V2_PATH
DEFAULT_TIMEOUT = 300      # seconds per claude call
DEFAULT_WORKERS = 8

STATUS_OK      = "ok"
STATUS_ERROR   = "error"
STATUS_TIMEOUT = "timeout"
STATUS_MISSING = "missing"   # expected task with no record at all (summaries only)


# ─── prompt helpers ───────────────────────────────────────────────────────────

def _build_user_message(task: dict) -> str:
    return (
        f"PR Title: {task['pr_title']}\n"
        "\n"
        f"PR Description:\n{task['pr_description']}\n"
        "\n"
        "Diff:\n"
        "```diff\n"
        f"{task['diff']}\n"
        "```"
    )


def _load_skill(path: Path) -> str:
    return path.read_text()


def skill_hash(skill_text: str) -> str:
    """Short, stable fingerprint of a skill text (used to detect stale results)."""
    return hashlib.sha256(skill_text.encode("utf-8")).hexdigest()[:16]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


# ─── single-task rollout ──────────────────────────────────────────────────────

def run_task(task: dict, skill_text: str, model: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Call the claude CLI for one task and return a scored result dict."""
    start = time.monotonic()

    call = complete(
        system=skill_text,
        user=_build_user_message(task),
        model=model,
        timeout=timeout,
    )

    elapsed = time.monotonic() - start
    review  = call.text
    result  = score_review(review, task)

    return {
        "task_id":   task["id"],
        "scenario":  task["scenario"],
        "split":     task["split"],
        "status":    STATUS_OK,
        "is_clean":  result.is_clean,
        "n_bugs":    result.n_bugs,
        "score":     round(result.score, 4),
        "caught":    [r.bug_key for r in result.caught],
        "missed":    [r.bug_key for r in result.missed],
        "by_category": {
            cat: {"caught": v["caught"], "total": v["total"]}
            for cat, v in result.by_category().items()
        },
        "n_findings":         result.n_findings,
        "n_matched_findings": result.n_matched_findings,
        "format_ok":          result.format_ok,
        "review":    review,
        "model":     model,
        "skill_sha256": skill_hash(skill_text),
        "elapsed_s": round(elapsed, 2),
        "usage":     call.usage,
        "cost_usd":  round(call.cost_usd, 6),
        "timestamp": _now(),
    }


def failure_record(
    task: dict,
    status: str,
    error: str,
    model: str,
    skill_text: str,
    elapsed_s: float = 0.0,
) -> dict:
    """A scored-as-zero record for a task that errored or timed out."""
    cats: dict[str, dict[str, int]] = {}
    for b in task["bugs"]:
        c = cats.setdefault(b["category"], {"caught": 0, "total": 0})
        c["total"] += 1
    return {
        "task_id":   task["id"],
        "scenario":  task["scenario"],
        "split":     task["split"],
        "status":    status,
        "error":     error[:300],
        "is_clean":  not task["bugs"],
        "n_bugs":    len(task["bugs"]),
        "score":     0.0,
        "caught":    [],
        "missed":    [b["bug_key"] for b in task["bugs"]],
        "by_category": cats,
        "n_findings": 0,
        "n_matched_findings": 0,
        "format_ok": False,
        "review":    "",
        "model":     model,
        "skill_sha256": skill_hash(skill_text),
        "elapsed_s": round(elapsed_s, 2),
        "usage":     {"input_tokens": 0, "output_tokens": 0,
                      "cache_creation_input_tokens": 0, "cache_read_input_tokens": 0},
        "cost_usd":  0.0,
        "timestamp": _now(),
    }


def run_task_safe(task: dict, skill_text: str, model: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """run_task, but timeouts and errors become failure records instead of raising."""
    start = time.monotonic()
    try:
        return run_task(task, skill_text, model, timeout=timeout)
    except subprocess.TimeoutExpired as exc:
        return failure_record(task, STATUS_TIMEOUT, f"timed out after {exc.timeout}s",
                              model, skill_text, time.monotonic() - start)
    except Exception as exc:  # noqa: BLE001 — every failure must be recorded
        return failure_record(task, STATUS_ERROR, f"{type(exc).__name__}: {exc}",
                              model, skill_text, time.monotonic() - start)


# ─── results files ────────────────────────────────────────────────────────────

def _read_records(path: Path) -> list[dict]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


def load_results(path: Path) -> list[dict]:
    """Load a JSONL results file; if a task appears more than once, the last record wins."""
    by_id: dict[str, dict] = {}
    for r in _read_records(path):
        by_id[r["task_id"]] = r
    return list(by_id.values())


def is_reusable(record: dict, skill_sha: str, model: str) -> bool:
    """A previous record may be reused on resume only if it is a success that
    was produced by exactly this skill text and model."""
    return (
        record.get("status", STATUS_OK) == STATUS_OK
        and record.get("skill_sha256") == skill_sha
        and record.get("model") == model
    )


def _prepare_resume(output_path: Path, skill_sha: str, model: str, verbose: bool) -> set[str]:
    """Keep only reusable records in `output_path`; return their task ids."""
    records = _read_records(output_path)
    if not records:
        return set()
    latest = {r["task_id"]: r for r in records}
    keep = [r for r in latest.values() if is_reusable(r, skill_sha, model)]
    if len(keep) != len(records):
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        backup = output_path.with_name(f"{output_path.stem}.stale-{stamp}{output_path.suffix}")
        output_path.rename(backup)
        with output_path.open("w") as f:
            for r in keep:
                f.write(json.dumps(r) + "\n")
        if verbose:
            dropped = len(latest) - len(keep)
            print(f"Resume: re-running {dropped} failed/stale task(s); "
                  f"previous file kept at {backup.name}")
    if keep and verbose:
        print(f"Resuming — {len(keep)} tasks already done with this skill/model, skipping.")
    return {r["task_id"] for r in keep}


# ─── batch rollout ────────────────────────────────────────────────────────────

def select_tasks(tasks_path: Path, split: str, limit: int | None = None) -> list[dict]:
    tasks = [t for t in json.loads(Path(tasks_path).read_text()) if t["split"] == split]
    return tasks[:limit] if limit else tasks


def run_rollout(
    split: str,
    limit: int | None = None,
    output_path: Path | None = None,
    model: str = DEFAULT_MODEL,
    tasks_path: Path = DEFAULT_TASKS,
    skill_path: Path = SKILL_PATH,
    verbose: bool = True,
    workers: int = DEFAULT_WORKERS,
    timeout: int = DEFAULT_TIMEOUT,
) -> list[dict]:
    """
    Run the agent on every task in `split` (optionally capped at `limit`).

    Uses a thread pool so multiple claude CLI subprocesses run in parallel.

    Returns the records produced by this call — one per pending task,
    including failure records for tasks that errored or timed out. Also
    appends them to `output_path` as JSONL if provided (see module docstring
    for resume semantics).
    """
    skill_text = _load_skill(skill_path)
    sha = skill_hash(skill_text)
    tasks = select_tasks(tasks_path, split, limit)

    done_ids: set[str] = set()
    if output_path:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        done_ids = _prepare_resume(output_path, sha, model, verbose)

    pending = [t for t in tasks if t["id"] not in done_ids]
    if not pending:
        return []

    if verbose:
        print(f"Running {len(pending)} tasks ({workers} workers)…")

    results: list[dict] = []
    completed = 0
    write_lock = threading.Lock()   # parallel threads must not interleave JSONL lines

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(run_task_safe, task, skill_text, model, timeout): task
                   for task in pending}
        for future in as_completed(futures):
            result = future.result()
            with write_lock:
                completed += 1
                results.append(result)

                if output_path:
                    with output_path.open("a") as f:
                        f.write(json.dumps(result) + "\n")

                if result["status"] != STATUS_OK:
                    print(f"  {result['status'].upper()} on {result['task_id']}: "
                          f"{result.get('error', '')}", file=sys.stderr)
                elif verbose:
                    ok_scores = [r["score"] for r in results if r["status"] == STATUS_OK]
                    mean = sum(ok_scores) / len(ok_scores)
                    cache_read = result["usage"]["cache_read_input_tokens"]
                    print(
                        f"[{completed:>3}/{len(pending)}] {result['task_id']} "
                        f"| {result['scenario']:<18} "
                        f"score={result['score']:.2f}  mean(ok)={mean:.2f}  "
                        f"cache_read={cache_read:>5}  {result['elapsed_s']:.1f}s"
                    )

    return results


# ─── summary helpers (used by optimizer) ─────────────────────────────────────

def _is_clean(r: dict) -> bool:
    return r.get("is_clean", r.get("n_bugs", 1) == 0)


def summarise(results: list[dict], expected_tasks: list[dict] | None = None) -> dict:
    """Aggregate stats over a rollout.

    Failed and timed-out tasks count as 0. If `expected_tasks` is given, tasks
    with no record at all are counted as ``missing`` (also 0), so the mean is
    always over the full split, never over successes only.

    ``mean_score`` is recall over tasks with planted bugs; bug-free control
    tasks are reported as ``clean_pass_rate``. ``mean_score_ok_only`` is the
    old (optimistic) mean over successful tasks, kept for comparison with
    results produced before this change.
    """
    records = list({r["task_id"]: r for r in results}.values())
    if expected_tasks is not None:
        expected_ids = {t["id"] for t in expected_tasks}
        records = [r for r in records if r["task_id"] in expected_ids]
        present = {r["task_id"] for r in records}
        missing_tasks = [t for t in expected_tasks if t["id"] not in present]
    else:
        missing_tasks = []

    if not records and not missing_tasks:
        return {}

    def status(r: dict) -> str:
        return r.get("status", STATUS_OK)

    ok = [r for r in records if status(r) == STATUS_OK]
    failed = [r for r in records if status(r) != STATUS_OK]

    buggy = [r for r in records if not _is_clean(r)]
    buggy_missing = [t for t in missing_tasks if t["bugs"]]
    clean = [r for r in records if _is_clean(r)]
    clean_missing = [t for t in missing_tasks if not t["bugs"]]

    buggy_scores = [r["score"] for r in buggy] + [0.0] * len(buggy_missing)
    ok_buggy_scores = [r["score"] for r in buggy if status(r) == STATUS_OK]
    clean_scores = [r["score"] for r in clean] + [0.0] * len(clean_missing)

    total_bugs = sum(r["n_bugs"] for r in buggy) + sum(len(t["bugs"]) for t in buggy_missing)
    total_caught = sum(len(r["caught"]) for r in buggy)

    # per-category catch rate (failed / missing tasks count as all-missed)
    cat: dict[str, dict[str, int]] = {}
    for r in buggy:
        for c, v in r["by_category"].items():
            acc = cat.setdefault(c, {"caught": 0, "total": 0})
            acc["caught"] += v["caught"]
            acc["total"]  += v["total"]
    for t in buggy_missing:
        for b in t["bugs"]:
            cat.setdefault(b["category"], {"caught": 0, "total": 0})["total"] += 1

    # which bug_keys the *skill* missed — only successful reviews count here,
    # an infrastructure failure is not evidence about the skill
    missed_counts = Counter(key for r in ok for key in r["missed"])

    with_findings = [r for r in ok if "n_findings" in r]
    n_findings = sum(r["n_findings"] for r in with_findings)
    n_matched = sum(r["n_matched_findings"] for r in with_findings)

    def mean(xs: list[float]) -> float:
        return round(sum(xs) / len(xs), 4) if xs else 0.0

    def usage(key: str) -> int:
        return sum(r.get("usage", {}).get(key, 0) for r in records)

    return {
        "n_tasks":    len(records) + len(missing_tasks),
        "n_ok":       len(ok),
        "n_failed":   len(failed) + len(missing_tasks),
        "n_timeout":  sum(1 for r in failed if status(r) == STATUS_TIMEOUT),
        "n_error":    sum(1 for r in failed if status(r) == STATUS_ERROR),
        "n_missing":  len(missing_tasks),
        "failed_task_ids": sorted([r["task_id"] for r in failed] + [t["id"] for t in missing_tasks]),
        "mean_score": mean(buggy_scores),
        "mean_score_ok_only": mean(ok_buggy_scores),
        "min_score":  round(min(buggy_scores), 4) if buggy_scores else 0.0,
        "max_score":  round(max(buggy_scores), 4) if buggy_scores else 0.0,
        "overall_catch_rate": round(total_caught / total_bugs, 4) if total_bugs else 0.0,
        "n_clean_tasks": len(clean_scores),
        "clean_pass_rate": mean(clean_scores) if clean_scores else None,
        "n_findings": n_findings,
        "n_spurious_findings": n_findings - n_matched,
        "finding_precision": round(n_matched / n_findings, 4) if n_findings else None,
        "by_category": {
            c: {
                "caught": v["caught"],
                "total":  v["total"],
                "rate":   round(v["caught"] / v["total"], 4),
            }
            for c, v in cat.items()
        },
        "top_missed_bugs": missed_counts.most_common(10),
        "total_input_tokens":  usage("input_tokens"),
        "total_output_tokens": usage("output_tokens"),
        "total_cache_reads":   usage("cache_read_input_tokens"),
        "total_cost_usd":      round(sum(r.get("cost_usd", 0.0) for r in records), 4),
    }


def print_summary(s: dict) -> None:
    print("── Summary ─────────────────────────────────")
    print(f"  tasks:          {s['n_tasks']}  (ok {s['n_ok']}, failed {s['n_failed']}: "
          f"{s['n_timeout']} timeout, {s['n_error']} error, {s['n_missing']} missing)")
    if s["failed_task_ids"]:
        print(f"  failed ids:     {', '.join(s['failed_task_ids'])}")
    print(f"  mean score:     {s['mean_score']:.3f}  (failures count as 0; "
          f"ok-only {s['mean_score_ok_only']:.3f})")
    print(f"  catch rate:     {s['overall_catch_rate']:.3f}")
    if s["finding_precision"] is not None:
        print(f"  finding prec.:  {s['finding_precision']:.3f}  "
              f"({s['n_spurious_findings']}/{s['n_findings']} findings match no planted bug)")
    if s["clean_pass_rate"] is not None:
        print(f"  clean pass:     {s['clean_pass_rate']:.3f}  over {s['n_clean_tasks']} bug-free PRs")
    print("  by category:")
    for cat, v in s["by_category"].items():
        bar = "█" * int(v["rate"] * 20)
        print(f"    {cat:<20} {v['caught']:>3}/{v['total']:<3}  {bar}")
    print("  top missed:")
    for bug_key, count in s["top_missed_bugs"][:5]:
        print(f"    {bug_key:<30}  {count}x")
    print(f"  cache reads:    {s['total_cache_reads']:,} tokens saved")


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Run the code-review agent on a task split.")
    p.add_argument("--split",  default="train",
                   choices=["train", "selection", "test"],
                   help="Which split to evaluate (default: train)")
    p.add_argument("--limit",  type=int, default=None,
                   help="Max tasks to process (default: all)")
    p.add_argument("--output", type=Path, default=None,
                   help="JSONL output path (default: data/<split>_results.jsonl)")
    p.add_argument("--model",  default=DEFAULT_MODEL,
                   help=f"Model to use (default: {DEFAULT_MODEL})")
    p.add_argument("--tasks",  type=Path, default=DEFAULT_TASKS,
                   help="Path to the tasks file (default: data/tasks_v2.json; "
                        "data/tasks.json is the original v1 dataset)")
    p.add_argument("--skill",  type=Path, default=SKILL_PATH,
                   help="Path to skill.md")
    p.add_argument("--workers", type=int, default=DEFAULT_WORKERS,
                   help=f"Parallel claude processes (default: {DEFAULT_WORKERS})")
    p.add_argument("--timeout", type=int, default=DEFAULT_TIMEOUT,
                   help=f"Per-task timeout in seconds (default: {DEFAULT_TIMEOUT})")
    p.add_argument("--quiet",  action="store_true",
                   help="Suppress per-task output")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)

    output = args.output or DATA_DIR / f"{args.split}_results.jsonl"
    print(f"Split: {args.split}  |  Model: {args.model}  |  Tasks: {args.tasks}  |  Output: {output}")
    print()

    run_rollout(
        split=args.split,
        limit=args.limit,
        output_path=output,
        model=args.model,
        tasks_path=args.tasks,
        skill_path=args.skill,
        verbose=not args.quiet,
        workers=args.workers,
        timeout=args.timeout,
    )

    expected = select_tasks(args.tasks, args.split, args.limit)
    s = summarise(load_results(output), expected_tasks=expected)
    if s:
        print()
        print_summary(s)


if __name__ == "__main__":
    main()
