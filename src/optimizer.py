"""
Optimizer: iterates epochs of (train rollout → propose edit → selection gate → slow update).

Each epoch:
  1. Train rollout  — Haiku reviews 80 train tasks with current skill
  2. Propose edit   — Sonnet analyzes failures, proposes ONE targeted skill patch
  3. Apply & gate   — Haiku reviews the selection tasks; keep the edit only if
                      every selection run beats the current score by at least
                      --min-delta (failed / timed-out tasks count as 0)
  4. Slow update    — Sonnet writes cross-epoch strategy into the SLOW_UPDATE block

The optimizer only ever sees *train* results. Test-split data and the
scorer's keyword lists are never put into an optimizer prompt.

Usage:
  python -m src.optimizer --epochs 5
  python -m src.optimizer --epochs 1 --dry-run        # propose but don't commit
  python -m src.optimizer --epochs 3 --start-epoch 4  # resume from epoch 4
  python -m src.optimizer --epochs 5 --min-delta 0.03 --confirm-runs 1
  python -m src.optimizer --epochs 5 --epochs-dir data/runs/v2/epochs
"""

from __future__ import annotations

import argparse
import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

from src import paths as _paths
from src.backend import complete
from src.runner import load_results, run_rollout, select_tasks, summarise

# ─── config ───────────────────────────────────────────────────────────────────

OPTIMIZER_MODEL = "claude-sonnet-4-6"
ROLLOUT_MODEL   = "claude-haiku-4-5-20251001"
EPOCHS_DIR      = _paths.EPOCHS_DIR   # anchored at the repo root, not the cwd
SKILL_PATH      = _paths.SKILL_PATH
TASKS_PATH      = _paths.TASKS_V2_PATH

# Keep/revert gate. On a 20-task selection split one task flipping by one bug
# moves the mean by ~0.017–0.05, so "delta > 0" mostly measures noise.
DEFAULT_MIN_DELTA    = 0.02
DEFAULT_CONFIRM_RUNS = 0     # extra selection re-runs required to accept
DEFAULT_MAX_FAILURES = 0     # failed/timed-out selection tasks tolerated

SLOW_UPDATE_RE  = re.compile(
    r"(<!-- SLOW_UPDATE_START -->)(.*?)(<!-- SLOW_UPDATE_END -->)",
    re.DOTALL,
)

# ─── data types ───────────────────────────────────────────────────────────────

@dataclass
class EditProposal:
    epoch: int
    target_step: str
    rationale: str
    old_text: str
    new_text: str


@dataclass
class EpochResult:
    epoch: int
    train_mean: float
    selection_before: float
    selection_after: float
    delta: float
    accepted: bool
    proposal: dict | None   # EditProposal serialised as dict; None if none proposed
    # added with the honest-eval changes (absent from results committed before)
    min_delta: float = 0.0
    selection_scores: list[float] = field(default_factory=list)  # one per selection run
    selection_failures: list[int] = field(default_factory=list)  # failed tasks per run
    train_failures: int = 0
    reason: str = ""


# ─── task cache (for example lookup) ─────────────────────────────────────────

_TASK_MAPS: dict[Path, dict[str, dict]] = {}

def _train_task_map(tasks_path: Path | None = None) -> dict[str, dict]:
    """Train-split tasks only — the optimizer must never see selection/test tasks."""
    path = Path(tasks_path or TASKS_PATH)
    if path not in _TASK_MAPS:
        tasks = json.loads(path.read_text())
        _TASK_MAPS[path] = {t["id"]: t for t in tasks if t["split"] == "train"}
    return _TASK_MAPS[path]


# ─── failure analysis ─────────────────────────────────────────────────────────

def _bar(rate: float, width: int = 20) -> str:
    filled = int(rate * width)
    return "█" * filled + "░" * (width - filled)


class LeakageError(ValueError):
    """Raised when non-train data would reach an optimizer prompt."""


def _assert_train_only(results: list[dict]) -> None:
    bad = sorted({r.get("split", "?") for r in results} - {"train"})
    if bad:
        raise LeakageError(f"optimizer may only see train results, got splits {bad}")


def build_failure_analysis(
    summary: dict,
    results: list[dict],
    n_examples: int = 3,
    tasks_path: Path | None = None,
) -> str:
    """
    Build a structured text block for the optimizer model to read.
    Includes: category catch rates, top missed bugs, and verbatim review
    excerpts where the agent failed — so the model sees what went wrong.

    Only train-split results are accepted, and the scorer's keyword lists are
    deliberately left out: showing them would teach the skill to emit the
    scorer's trigger words rather than to find bugs.
    """
    _assert_train_only(results)
    lines = [
        "Failure analysis",
        "─" * 52,
        (
            f"Mean score: {summary['mean_score']:.2f}  |  "
            f"Catch rate: {summary['overall_catch_rate']:.0%}  |  "
            f"Tasks: {summary['n_tasks']}"
            + (f"  (failed: {summary['n_failed']})" if summary.get("n_failed") else "")
        ),
        "",
        "By category (catch rate, ascending):",
    ]

    for cat, v in sorted(summary["by_category"].items(), key=lambda kv: kv[1]["rate"]):
        lines.append(
            f"  {cat:<20} {_bar(v['rate'])}  "
            f"{v['rate']:.0%}  ({v['caught']}/{v['total']})"
        )

    lines += ["", "Top missed bugs:"]
    for bug_key, count in summary["top_missed_bugs"][:8]:
        lines.append(f"  {bug_key:<32}  missed {count}×")

    # 2-3 examples for the most-missed bug_key
    if summary["top_missed_bugs"] and results:
        top_key = summary["top_missed_bugs"][0][0]
        examples = [r for r in results
                    if top_key in r["missed"] and r.get("status", "ok") == "ok"][:n_examples]

        if examples:
            lines += ["", f"Example reviews that missed '{top_key}':"]
            tasks = _train_task_map(tasks_path)
            for r in examples:
                task = tasks.get(r["task_id"])
                if not task:
                    continue
                bug = next((b for b in task["bugs"] if b["bug_key"] == top_key), None)
                if not bug:
                    continue

                review_excerpt = r["review"][:500].strip()
                lines += [
                    "",
                    f"  [Task {r['task_id']}, scenario: {r['scenario']}]",
                    f"  Bug: {bug['description']}",
                    f"  Agent's review (truncated to 500 chars):",
                    *[f"    {line}" for line in review_excerpt.splitlines()],
                ]

    return "\n".join(lines)


# ─── propose edit ─────────────────────────────────────────────────────────────

_PROPOSE_SYSTEM = """\
You are optimizing a code review skill used by an AI agent to detect bugs in pull requests.
You will receive the current skill text and a failure analysis showing which bugs the agent \
consistently misses.

Your task: propose ONE targeted edit to the skill that closes the most common failure mode.

Rules:
- Edit Step 3 ("Inspect Each Changed Section") unless there is a compelling reason to edit elsewhere
- old_text must appear VERBATIM in the skill (copy it character-for-character)
- new_text should add specific, actionable guidance — concrete patterns, not vague advice
- Prefer inserting 2-4 precise bullet examples over rewriting entire sections
- Do NOT modify the <!-- SLOW_UPDATE_START --> ... <!-- SLOW_UPDATE_END --> block
- Make exactly ONE focused change — no rewrites, no multi-section edits
- Teach general review patterns; do not copy identifiers, literal values or code
  verbatim from the example reviews or bug descriptions

Think step by step:
1. Which category has the lowest catch rate?
2. What specific pattern is the agent missing in reviews for that category?
3. What one concrete addition to Step 3 would teach it to check for that pattern?

Return a JSON object with these exact fields:
  target_step  — which step you are editing (e.g. "Step 3")
  rationale    — one sentence: why this edit improves the top failure mode
  old_text     — the exact text to replace (verbatim from the skill)
  new_text     — the replacement text
"""

_PROPOSE_SCHEMA = {
    "type": "object",
    "properties": {
        "target_step": {"type": "string"},
        "rationale":   {"type": "string"},
        "old_text":    {"type": "string"},
        "new_text":    {"type": "string"},
    },
    "required": ["target_step", "rationale", "old_text", "new_text"],
}


def propose_edit(
    skill_text: str,
    summary: dict,
    results: list[dict],
    epoch: int,
    tasks_path: Path | None = None,
) -> EditProposal | None:
    """Ask Sonnet to propose a targeted patch. Returns None on parse failure."""
    analysis = build_failure_analysis(summary, results, tasks_path=tasks_path)
    user_msg = (
        f"Current skill:\n\n<skill>\n{skill_text}\n</skill>\n\n"
        f"{analysis}"
    )

    call = complete(
        system=_PROPOSE_SYSTEM,
        user=user_msg,
        model=OPTIMIZER_MODEL,
        json_schema=_PROPOSE_SCHEMA,
        timeout=180,
    )

    if not call.structured:
        print(f"   propose_edit: no structured output — raw: {call.text[:200]!r}")
        return None

    d = call.structured
    return EditProposal(
        epoch=epoch,
        target_step=d.get("target_step", ""),
        rationale=d.get("rationale", ""),
        old_text=d.get("old_text", ""),
        new_text=d.get("new_text", ""),
    )


# ─── apply edit ───────────────────────────────────────────────────────────────

def apply_edit(skill_text: str, proposal: EditProposal) -> str | None:
    """Return updated skill text, or None if old_text not found verbatim."""
    if proposal.old_text not in skill_text:
        return None
    return skill_text.replace(proposal.old_text, proposal.new_text, 1)


# ─── slow update ──────────────────────────────────────────────────────────────

_SLOW_UPDATE_SYSTEM = """\
You maintain the strategic guidance block of a code review skill.
This block accumulates cross-epoch lessons that persist across all future epochs.

Task: given summaries from all epochs so far, write 3–6 bullet points of strategic
insight that the agent should keep in mind during every review.

Rules:
- Each bullet must be specific and actionable, not generic
  BAD:  "Check for null values"
  GOOD: "After any db call that can return null (findById, findOne, get), verify the
         result before accessing any property — missing this is the #1 null_safety miss"
- Focus on patterns the agent TENDS TO MISS, not what it already catches well
- Build on the existing content rather than replacing it wholesale
- Return ONLY the bullet point lines — no headers, no block markers
"""


def slow_update(
    skill_path: Path,
    epoch_summaries: list[dict],
) -> None:
    """Rewrite the SLOW_UPDATE block with cross-epoch strategic guidance."""
    skill_text = skill_path.read_text()
    match = SLOW_UPDATE_RE.search(skill_text)
    if not match:
        return

    current_content = match.group(2).strip()

    epoch_lines = []
    for i, s in enumerate(epoch_summaries, 1):
        top = [k for k, _ in s.get("top_missed_bugs", [])[:4]]
        cats = {
            c: f"{v['rate']:.0%}"
            for c, v in sorted(s.get("by_category", {}).items(), key=lambda kv: kv[1]["rate"])
        }
        epoch_lines.append(
            f"Epoch {i}: mean={s.get('mean_score', 0):.2f}  "
            f"catch={s.get('overall_catch_rate', 0):.0%}  "
            f"top_missed={top}  cats={cats}"
        )

    user_msg = (
        f"Current guidance block:\n{current_content or '(empty)'}\n\n"
        f"Epoch summaries:\n" + "\n".join(epoch_lines)
    )

    call = complete(
        system=_SLOW_UPDATE_SYSTEM,
        user=user_msg,
        model=OPTIMIZER_MODEL,
        timeout=120,
    )

    new_content = call.text.strip()
    replacement = (
        f"<!-- SLOW_UPDATE_START -->\n"
        f"{new_content}\n"
        f"<!-- SLOW_UPDATE_END -->"
    )
    skill_path.write_text(SLOW_UPDATE_RE.sub(replacement, skill_text))
    print(f"   Slow update written ({len(new_content)} chars).")


# ─── keep / revert gate ───────────────────────────────────────────────────────

@dataclass
class GateDecision:
    accepted: bool
    delta: float          # mean(selection runs) − previous score
    score: float          # mean of the selection runs
    reason: str


def gate_decision(
    prev_score: float,
    run_scores: list[float],
    min_delta: float = DEFAULT_MIN_DELTA,
    run_failures: list[int] | None = None,
    max_failures: int = DEFAULT_MAX_FAILURES,
) -> GateDecision:
    """Decide whether to keep an edit.

    Accept only if *every* selection run beats `prev_score` by at least
    `min_delta`, and no run had more than `max_failures` failed tasks (a run
    with failures is inconclusive: it says more about the infrastructure than
    about the skill).
    """
    if not run_scores:
        raise ValueError("gate_decision needs at least one selection run")
    score = sum(run_scores) / len(run_scores)
    delta = score - prev_score
    eps = 1e-9
    failures = run_failures or [0] * len(run_scores)
    if any(f > max_failures for f in failures):
        return GateDecision(False, delta, score,
                            f"rejected: {max(failures)} failed task(s) in a selection run "
                            f"(max {max_failures}); re-run to retry them")
    short = [s for s in run_scores if s - prev_score < min_delta - eps]
    if short:
        return GateDecision(False, delta, score,
                            f"rejected: {len(short)}/{len(run_scores)} run(s) improved by less "
                            f"than min_delta={min_delta:.3f}")
    return GateDecision(True, delta, score,
                        f"accepted: all {len(run_scores)} run(s) improved by ≥ {min_delta:.3f}")


# ─── single epoch ─────────────────────────────────────────────────────────────

def _write_result(epoch_dir: Path, result: EpochResult) -> EpochResult:
    (epoch_dir / "epoch_result.json").write_text(json.dumps(asdict(result), indent=2))
    return result


def run_epoch(
    epoch: int,
    prev_selection_score: float,
    epoch_dir: Path,
    dry_run: bool = False,
    min_delta: float = DEFAULT_MIN_DELTA,
    confirm_runs: int = DEFAULT_CONFIRM_RUNS,
    max_failures: int = DEFAULT_MAX_FAILURES,
    tasks_path: Path | None = None,
    skill_path: Path | None = None,
) -> EpochResult:
    tasks_path = Path(tasks_path or TASKS_PATH)
    skill_path = Path(skill_path or SKILL_PATH)
    epoch_dir.mkdir(parents=True, exist_ok=True)
    skill_text = skill_path.read_text()
    train_tasks = select_tasks(tasks_path, "train")
    sel_tasks = select_tasks(tasks_path, "selection")

    def unchanged(train_summary: dict, reason: str, proposal: dict | None) -> EpochResult:
        return _write_result(epoch_dir, EpochResult(
            epoch=epoch, train_mean=train_summary["mean_score"],
            selection_before=prev_selection_score, selection_after=prev_selection_score,
            delta=0.0, accepted=False, proposal=proposal, min_delta=min_delta,
            train_failures=train_summary["n_failed"], reason=reason,
        ))

    # ── 1. train rollout ──────────────────────────────────────────────────────
    print(f"\n══ Epoch {epoch} / train rollout {'(dry-run) ' if dry_run else ''}{'═' * 30}")
    train_path = epoch_dir / "train_results.jsonl"
    run_rollout("train", output_path=train_path, model=ROLLOUT_MODEL,
                tasks_path=tasks_path, skill_path=skill_path)
    train_results = load_results(train_path)
    train_summary = summarise(train_results, expected_tasks=train_tasks)

    print(
        f"\n   Train  mean={train_summary['mean_score']:.3f}  "
        f"catch={train_summary['overall_catch_rate']:.0%}  "
        f"tasks={train_summary['n_tasks']}  failed={train_summary['n_failed']}"
    )
    for cat, v in sorted(train_summary["by_category"].items(), key=lambda kv: kv[1]["rate"]):
        print(f"     {cat:<20} {_bar(v['rate'], 15)}  {v['rate']:.0%}")

    # ── 2. propose edit ───────────────────────────────────────────────────────
    print(f"\n── Propose edit {'─' * 40}")
    proposal = propose_edit(skill_text, train_summary, train_results, epoch, tasks_path=tasks_path)

    if proposal is None:
        print("   Model declined to propose an edit.")
        return unchanged(train_summary, "no edit proposed", None)

    print(f"   Target:    {proposal.target_step}")
    print(f"   Rationale: {proposal.rationale}")
    print(f"   old_text ({len(proposal.old_text)} chars): {proposal.old_text[:80]!r}…")
    (epoch_dir / "proposed_edit.json").write_text(json.dumps(asdict(proposal), indent=2))
    (epoch_dir / "skill_before.md").write_text(skill_text)

    # apply the edit
    new_skill = apply_edit(skill_text, proposal)
    if new_skill is None:
        print("   APPLY FAILED: old_text not found verbatim in skill.md — skipping epoch.")
        return unchanged(train_summary, "apply failed: old_text not found", asdict(proposal))

    (epoch_dir / "skill_after.md").write_text(new_skill)

    if dry_run:
        print("   Dry run — skill.md left unchanged.")
        return unchanged(train_summary, "dry run", asdict(proposal))

    skill_path.write_text(new_skill)

    # ── 3. selection gate (+ optional confirmation re-runs) ──────────────────
    print(f"\n── Selection gate {'─' * 38}")
    run_scores: list[float] = []
    run_failures: list[int] = []
    for run in range(1 + confirm_runs):
        name = "selection_results.jsonl" if run == 0 else f"selection_results_confirm{run}.jsonl"
        sel_path = epoch_dir / name
        run_rollout("selection", output_path=sel_path, model=ROLLOUT_MODEL,
                    tasks_path=tasks_path, skill_path=skill_path)
        sel_summary = summarise(load_results(sel_path), expected_tasks=sel_tasks)
        run_scores.append(sel_summary["mean_score"])
        run_failures.append(sel_summary["n_failed"])
        print(f"   run {run + 1}: score={sel_summary['mean_score']:.3f}  "
              f"failed={sel_summary['n_failed']}")
        # stop early once the edit can no longer pass
        early = gate_decision(prev_selection_score, run_scores, min_delta,
                              run_failures, max_failures)
        if not early.accepted:
            break

    decision = gate_decision(prev_selection_score, run_scores, min_delta,
                             run_failures, max_failures)
    print(
        f"\n   Selection  before={prev_selection_score:.3f}  "
        f"after={decision.score:.3f}  Δ={decision.delta:+.3f}  "
        f"{'ACCEPTED ✓' if decision.accepted else 'REJECTED ✗'}  ({decision.reason})"
    )

    if not decision.accepted:
        skill_path.write_text(skill_text)
        print("   Reverted skill.md to pre-epoch version.")

    return _write_result(epoch_dir, EpochResult(
        epoch=epoch,
        train_mean=train_summary["mean_score"],
        selection_before=prev_selection_score,
        selection_after=decision.score,
        delta=decision.delta,
        accepted=decision.accepted,
        proposal=asdict(proposal),
        min_delta=min_delta,
        selection_scores=run_scores,
        selection_failures=run_failures,
        train_failures=train_summary["n_failed"],
        reason=decision.reason,
    ))


# ─── optimizer loop ───────────────────────────────────────────────────────────

def run_optimizer(
    n_epochs: int = 5,
    dry_run: bool = False,
    start_epoch: int = 1,
    min_delta: float = DEFAULT_MIN_DELTA,
    confirm_runs: int = DEFAULT_CONFIRM_RUNS,
    max_failures: int = DEFAULT_MAX_FAILURES,
    tasks_path: Path | None = None,
    epochs_dir: Path | None = None,
    skill_path: Path | None = None,
) -> list[EpochResult]:
    tasks_path = Path(tasks_path or TASKS_PATH)
    epochs_dir = Path(epochs_dir or EPOCHS_DIR)
    skill_path = Path(skill_path or SKILL_PATH)
    epochs_dir.mkdir(parents=True, exist_ok=True)
    sel_tasks = select_tasks(tasks_path, "selection")

    # ── baseline selection score ───────────────────────────────────────────────
    # Always go through run_rollout: resume reuses results only if they were
    # produced with the current skill text and model, so a stale or partial
    # baseline is re-run instead of silently trusted.
    baseline_dir      = epochs_dir / "epoch_000"
    baseline_dir.mkdir(exist_ok=True)
    baseline_sel_path = baseline_dir / "selection_results.jsonl"
    if start_epoch == 1:
        print("── Baseline: selection rollout ───────────────────────────────────")
        run_rollout("selection", output_path=baseline_sel_path, model=ROLLOUT_MODEL,
                    tasks_path=tasks_path, skill_path=skill_path)

    baseline = summarise(load_results(baseline_sel_path), expected_tasks=sel_tasks)
    baseline_score = baseline.get("mean_score", 0.0)
    print(f"\nBaseline selection score: {baseline_score:.3f}  "
          f"(failed tasks: {baseline.get('n_failed', len(sel_tasks))})")
    if baseline.get("n_failed", 0):
        print("   WARNING: the baseline has failed tasks (counted as 0), which inflates "
              "the first epoch's delta. Re-run to retry them before trusting the gate.")

    # ── if resuming, find the last accepted score ─────────────────────────────
    prev_score = baseline_score
    if start_epoch > 1:
        for e in range(start_epoch - 1, 0, -1):
            rp = epochs_dir / f"epoch_{e:03d}" / "epoch_result.json"
            if rp.exists():
                prev = json.loads(rp.read_text())
                if prev.get("accepted"):
                    prev_score = prev["selection_after"]
                    print(f"Resuming: last accepted selection score = {prev_score:.3f} (epoch {e})")
                    break

    # ── epoch loop ────────────────────────────────────────────────────────────
    train_tasks = select_tasks(tasks_path, "train")
    epoch_summaries: list[dict] = []
    epoch_results:   list[EpochResult] = []

    for epoch in range(start_epoch, start_epoch + n_epochs):
        epoch_dir = epochs_dir / f"epoch_{epoch:03d}"

        result = run_epoch(epoch, prev_score, epoch_dir, dry_run=dry_run,
                           min_delta=min_delta, confirm_runs=confirm_runs,
                           max_failures=max_failures, tasks_path=tasks_path,
                           skill_path=skill_path)
        epoch_results.append(result)

        if result.accepted:
            prev_score = result.selection_after

        # collect train summary for slow_update (train split only)
        train_path = epoch_dir / "train_results.jsonl"
        if train_path.exists():
            epoch_summaries.append(summarise(load_results(train_path), expected_tasks=train_tasks))

        # slow update (always runs, regardless of gate outcome — note that this
        # block is NOT validated by the selection gate)
        if not dry_run and epoch_summaries:
            print(f"\n── Slow update {'─' * 42}")
            slow_update(skill_path, epoch_summaries)

    # ── final report ──────────────────────────────────────────────────────────
    print("\n══ Optimizer complete ════════════════════════════════════════════")
    for r in epoch_results:
        status = "✓ accepted" if r.accepted else "✗ rejected"
        print(
            f"  Epoch {r.epoch:>2}: train={r.train_mean:.3f}  "
            f"sel {r.selection_before:.3f}→{r.selection_after:.3f}  "
            f"Δ={r.delta:+.4f}  {status}  {r.reason}"
        )
    print(f"\n  Final skill: {skill_path}")
    print(f"  Epoch logs:  {epochs_dir}/")
    return epoch_results


# ─── CLI ──────────────────────────────────────────────────────────────────────

def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Optimize skill.md via iterative rollout + edit.")
    p.add_argument("--epochs",      type=int, default=5,
                   help="Number of optimization epochs (default: 5)")
    p.add_argument("--start-epoch", type=int, default=1,
                   help="Resume from this epoch number (default: 1)")
    p.add_argument("--dry-run",     action="store_true",
                   help="Propose edits and log them but do not commit or run selection")
    p.add_argument("--min-delta",   type=float, default=DEFAULT_MIN_DELTA,
                   help="Minimum selection improvement to keep an edit "
                        f"(default: {DEFAULT_MIN_DELTA}; the old behaviour was > 0)")
    p.add_argument("--confirm-runs", type=int, default=DEFAULT_CONFIRM_RUNS,
                   help="Extra selection re-runs that must also clear --min-delta "
                        f"(default: {DEFAULT_CONFIRM_RUNS})")
    p.add_argument("--max-failures", type=int, default=DEFAULT_MAX_FAILURES,
                   help="Failed/timed-out selection tasks tolerated before an edit is "
                        f"rejected as inconclusive (default: {DEFAULT_MAX_FAILURES})")
    p.add_argument("--tasks",       type=Path, default=TASKS_PATH,
                   help="Tasks file (default: data/tasks_v2.json)")
    p.add_argument("--epochs-dir",  type=Path, default=EPOCHS_DIR,
                   help="Where epoch logs are written (default: data/epochs; use a new "
                        "directory to keep the committed v1 results intact)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    run_optimizer(
        n_epochs=args.epochs, dry_run=args.dry_run, start_epoch=args.start_epoch,
        min_delta=args.min_delta, confirm_runs=args.confirm_runs,
        max_failures=args.max_failures, tasks_path=args.tasks, epochs_dir=args.epochs_dir,
    )


if __name__ == "__main__":
    main()
