"""
Generates the benchmark datasets.

  v1  data/tasks.json     150 buggy tasks — the dataset every committed result
                          in data/ was produced with. Regenerating it is
                          byte-identical (seed 42); do not change its recipe.
  v2  data/tasks_v2.json  v1 (same ids, splits and content) + 6 bug-free
                          control PRs (one per scenario, every bug fixed),
                          ids task_151–task_156, used to measure false alarms.

v1 details — 150 tasks across 6 scenarios.

Each scenario contributes exactly 25 variants:
  C(5,1) = 5   (single-bug tasks)
  C(5,2) = 10  (two-bug tasks)
  C(5,3) = 10  (three-bug tasks)
  Total  = 25

Splits (deterministic, seeded shuffle):
  train:     80  (optimizer sees these and learns from failures)
  selection: 20  (validation gate, never used for training)
  test:      50  (locked until final reporting)

v2 control tasks are split 2 / 2 / 2 by a separate seeded shuffle, so adding
them never moves a v1 task between splits.

Usage:
  python -m src.dataset.generator              # writes v1 and v2
  python -m src.dataset.generator --version v1
"""

from __future__ import annotations

import json
import random
from itertools import combinations
from pathlib import Path

from src.dataset.scenarios import SCENARIOS
from src.paths import DATA_DIR

SEED = 42
SPLIT_SIZES = {"train": 80, "selection": 20, "test": 50}
CLEAN_SPLIT_SIZES = {"train": 2, "selection": 2, "test": 2}
CLEAN_SEED = SEED + 1   # independent stream: never perturbs the v1 shuffle


def _make_diff(filename: str, code: str) -> str:
    """Wrap TypeScript source in a unified diff for a new file."""
    lines = code.splitlines()
    hunk_header = f"@@ -0,0 +1,{len(lines)} @@"
    diff_lines = [f"+{line}" for line in lines]
    return "\n".join([
        f"--- /dev/null",
        f"+++ b/{filename}",
        hunk_header,
        *diff_lines,
    ])


def _generate_variants(scenario_name: str, scenario: dict) -> list[dict]:
    """Return 25 task dicts for one scenario (all 1/2/3-bug combos)."""
    bug_ids = list(scenario["bugs"].keys())
    assert len(bug_ids) == 5, f"{scenario_name} must have exactly 5 bugs"

    variants: list[dict] = []
    for size in (1, 2, 3):
        for combo in combinations(bug_ids, size):
            active = set(combo)
            code = scenario["generate_code"](active)
            diff = _make_diff(scenario["filename"], code)

            bugs = [
                {
                    "id": f"bug_{i + 1}",
                    "bug_key": bug_id,
                    "category": scenario["bugs"][bug_id]["category"],
                    "description": scenario["bugs"][bug_id]["description"],
                    "keywords": scenario["bugs"][bug_id]["keywords"],
                }
                for i, bug_id in enumerate(sorted(combo))
            ]

            variants.append({
                "scenario": scenario_name,
                "pr_title": scenario["pr_title"],
                "pr_description": scenario["pr_description"],
                "diff": diff,
                "bugs": bugs,
            })

    assert len(variants) == 25
    return variants


def build_tasks_v1() -> list[dict]:
    """The original 150-task dataset (deterministic, seed 42)."""
    all_tasks: list[dict] = []
    for scenario_name, scenario in SCENARIOS.items():
        all_tasks.extend(_generate_variants(scenario_name, scenario))

    assert len(all_tasks) == 150, f"Expected 150 tasks, got {len(all_tasks)}"

    # deterministic shuffle before assigning splits
    rng = random.Random(SEED)
    rng.shuffle(all_tasks)

    splits = (
        ["train"] * SPLIT_SIZES["train"]
        + ["selection"] * SPLIT_SIZES["selection"]
        + ["test"] * SPLIT_SIZES["test"]
    )
    assert len(splits) == 150

    return [
        {"id": f"task_{idx + 1:03d}", "split": split, **task}
        for idx, (task, split) in enumerate(zip(all_tasks, splits))
    ]


def build_clean_tasks(start_index: int = 151) -> list[dict]:
    """One bug-free control PR per scenario (every planted bug fixed)."""
    clean: list[dict] = []
    for scenario_name, scenario in SCENARIOS.items():
        code = scenario["generate_code"](set())
        clean.append({
            "scenario": scenario_name,
            "pr_title": scenario["pr_title"],
            "pr_description": scenario["pr_description"],
            "diff": _make_diff(scenario["filename"], code),
            "bugs": [],
        })

    rng = random.Random(CLEAN_SEED)
    rng.shuffle(clean)
    splits = [s for s, n in CLEAN_SPLIT_SIZES.items() for _ in range(n)]
    assert len(splits) == len(clean)
    return [
        {"id": f"task_{start_index + i:03d}", "split": split, **task}
        for i, (task, split) in enumerate(zip(clean, splits))
    ]


def build_tasks_v2() -> list[dict]:
    """v1 tasks unchanged, followed by the bug-free control tasks."""
    v1 = build_tasks_v1()
    return v1 + build_clean_tasks(start_index=len(v1) + 1)


def _write(tasks: list[dict], out: Path) -> None:
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(tasks, indent=2))
    print(f"Wrote {len(tasks)} tasks to {out}")

    from collections import Counter
    split_counts = Counter(t["split"] for t in tasks)
    scenario_counts = Counter(t["scenario"] for t in tasks)
    total_bugs = sum(len(t["bugs"]) for t in tasks)
    n_clean = sum(1 for t in tasks if not t["bugs"])
    cat_counts = Counter(b["category"] for t in tasks for b in t["bugs"])

    print(f"  Split distribution:    {dict(split_counts)}")
    print(f"  Scenario distribution: {dict(scenario_counts)}")
    print(f"  Total planted bugs:    {total_bugs}")
    print(f"  Bug-free controls:     {n_clean}")
    print(f"  Bug categories:        {dict(cat_counts)}")


def generate(version: str = "all", data_dir: Path = DATA_DIR) -> None:
    if version in ("v1", "all"):
        _write(build_tasks_v1(), data_dir / "tasks.json")
    if version in ("v2", "all"):
        _write(build_tasks_v2(), data_dir / "tasks_v2.json")


if __name__ == "__main__":
    import argparse
    p = argparse.ArgumentParser(description="Generate the benchmark datasets.")
    p.add_argument("--version", choices=["v1", "v2", "all"], default="all")
    generate(p.parse_args().version)
