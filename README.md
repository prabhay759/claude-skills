# claude-skills

An optimisation loop for a Claude **skill document** (`skill.md`), the system
prompt a code-review agent follows. A cheap model reviews pull requests that have
planted bugs. A stronger model reads the misses and proposes one edit to the skill
per epoch. The edit is kept only if it measurably improves a held-out selection
split. It is TextGrad-style prompt optimisation, with a code-review benchmark as
the worked example.

> **Status of the committed results:** the numbers in `data/` (baseline 0.233,
> epochs 1–5, test **0.861**) were produced *before* the scorer, failure-accounting,
> gate and leakage fixes on this branch. They are kept unchanged as a historical
> record. They are **not** comparable with new runs and need a fresh re-run. See
> [Committed results](#committed-results-and-what-they-mean).

## How it works

```
             ┌──────────── skill.md ─────────────┐
             ▼                                   │
  train split (80) ── Haiku reviews ── scorer ── failure analysis
                                                     │
                                         Sonnet proposes ONE edit
                                                     │
  selection split (20) ── Haiku reviews ── gate: keep if Δ ≥ min-delta
                                                     │   (else revert)
                                         Sonnet rewrites SLOW_UPDATE block
  test split (50) ── run once at the very end ── final score
```

| Piece | File | What it does |
|---|---|---|
| Benchmark | `src/dataset/scenarios.py`, `src/dataset/generator.py` | 6 TypeScript scenarios (auth, user repo, API middleware, React hook, Stripe payments, Redis cache), each with 5 bugs that can be switched on independently. Every 1-, 2- and 3-bug combination gives 25 variants per scenario: 150 tasks with 330 planted bugs, split 80 / 20 / 50 with seed 42. |
| Scorer | `src/scorer.py` | **Recall:** a planted bug counts as caught if one of its keywords appears in the review, matched on word boundaries. **Precision proxy:** each `[SEVERITY: …]` finding is checked against the planted bugs, and findings that match none count as spurious. |
| Runner | `src/runner.py` | Runs the reviewer over a split in parallel (`claude --print`). It writes one JSONL record per task, including failed and timed-out tasks, and can resume a run. |
| Backend | `src/backend.py` | A thin wrapper around the `claude` CLI. It detects session-limit and stop-hook corrupted responses. |
| Optimizer | `src/optimizer.py` | The epoch loop: train rollout, propose edit, selection gate, slow update. |
| Skill | `skill.md` | The document being optimised. The `SLOW_UPDATE` block holds cross-epoch guidance. |

Datasets are versioned:

- **v1**: `data/tasks.json`. These are the original 150 tasks, and every committed result used them. Regenerating them is byte-identical.
- **v2**: `data/tasks_v2.json`, the default for new runs. It has the same 150 tasks (same ids, splits and content) plus 6 **bug-free control PRs**, `task_151` to `task_156`, split 2 / 2 / 2. They measure false alarms.

## Setup

Requirements:

- Python 3.10 or newer.
- **[Claude Code](https://docs.anthropic.com/en/docs/claude-code) installed and signed in.** All model calls go through
  `claude --print` and use the CLI's own login, so no `ANTHROPIC_API_KEY` is needed. Check it with `claude --version`
  and then a quick `claude --print "hi"`. Every run uses your Claude plan's usage and can hit its session limits.

```bash
git clone https://github.com/prabhay759/claude-skills && cd claude-skills
python -m venv .venv && source .venv/bin/activate
pip install -e ".[dev]"        # runtime is standard library only; this adds pytest
pytest -q                      # never calls a model: the CLI is mocked
```

If you run Claude Code with a stop hook that inspects git state, make it exit
early when `CLAUDE_OPTIMIZER_SUBPROCESS=1`. Otherwise it can inject text into
the reviewer's responses (see WIKI §14).

## How to run

Every command works from any directory. Default paths are resolved from the
repo root.

```bash
# regenerate the datasets (no model calls)
python -m src.dataset.generator

# smoke test: one train task
python -m src.runner --split train --limit 1

# evaluate the current skill.md on a split
python -m src.runner --split selection --output data/runs/sel.jsonl
python -m src.runner --split test --tasks data/tasks.json   # the original v1 tasks

# optimise; use a new --epochs-dir so the committed v1 epochs stay intact
python -m src.optimizer --epochs 5 --epochs-dir data/runs/v2/epochs
python -m src.optimizer --epochs 5 --epochs-dir data/runs/v2/epochs --min-delta 0.03 --confirm-runs 1
python -m src.optimizer --epochs 1 --dry-run --epochs-dir data/runs/dry   # propose only
python -m src.optimizer --epochs 3 --start-epoch 4 --epochs-dir data/runs/v2/epochs  # resume
```

Key options:

| Flag | Default | Meaning |
|---|---|---|
| `runner --tasks` / `optimizer --tasks` | `data/tasks_v2.json` | Dataset file |
| `runner --timeout` | 300 s | Per-task timeout. A timeout is recorded as `status: "timeout"` |
| `runner --workers` | 8 | Parallel `claude` processes |
| `optimizer --min-delta` | 0.02 | Minimum selection gain needed to keep an edit. The old rule was `> 0` |
| `optimizer --confirm-runs` | 0 | Extra selection re-runs that must also clear `--min-delta` |
| `optimizer --max-failures` | 0 | Failed or timed-out selection tasks allowed before an edit is rejected as inconclusive |
| `optimizer --epochs-dir` | `data/epochs` | Where epoch logs go |

**Resuming:** re-run the same command. A record is reused only if it succeeded
*and* came from the same skill text (sha256) and model. Failed, timed-out and
stale records are re-run. If any records are dropped, the previous file is kept
as `<name>.stale-<timestamp>.jsonl`.

**Test-split discipline:** run the test split once, after optimisation is
finished. The optimizer refuses to put non-train results into its prompts.

## How to read results

The runner prints a summary. This is the real output for the committed test
results (`data/test_results_final.jsonl`) under the new accounting:

```
tasks:          50  (ok 49, failed 1: 0 timeout, 0 error, 1 missing)
failed ids:     task_132
mean score:     0.843  (failures count as 0; ok-only 0.861)
catch rate:     0.841
```

Runs made with this code also print `finding prec.` (with the number of spurious
findings) and, on v2, `clean pass` over the bug-free PRs.

- **mean score** is the mean recall over the tasks that have planted bugs. Failed,
  timed-out and missing tasks **count as 0**. *ok-only* is the old, optimistic
  number over successful tasks only.
- **catch rate** is the number of bugs caught divided by the number of bugs planted.
- **finding precision** is the share of `[SEVERITY: …]` findings that mention a
  planted bug. It is only measured for reviews that use that format.
- **clean pass** is the share of bug-free control PRs where the review raised no
  findings. It is a lower bound, because the "clean" code can still contain real
  issues that were never planted.
- `epoch_NNN/epoch_result.json` holds the gate decision: `selection_before`,
  `selection_after`, `delta`, `accepted`, `min_delta`, the score and failure
  count of each selection run, and a `reason`. Each epoch directory also keeps
  `proposed_edit.json`, `skill_before.md`, `skill_after.md` and the JSONL rollouts.

```python
from pathlib import Path
from src.runner import load_results, select_tasks, summarise, print_summary
expected = select_tasks(Path("data/tasks.json"), "test")
print_summary(summarise(load_results(Path("data/test_results_final.jsonl")), expected))
```

## Committed results and what they mean

`data/epochs/` and `data/test_results_final.jsonl` come from the original run on
v1 with the original code. Their stored scores were **not** changed. The analysis
below re-reads the committed reviews with this branch's code. It makes no model
calls and creates no new runs.

| Run | Committed (ok-only) | Tasks scored | Failures counted as 0 | Boundary scorer + failures as 0 |
|---|---|---|---|---|
| Baseline selection | 0.233 | 20 / 20 | 0.233 | 0.217 |
| Epoch 1 selection (accepted) | 0.951 | **17 / 20** | **0.808** | 0.808 |
| Epoch 2 selection (rejected) | 0.926 | 18 / 20 | 0.833 | 0.833 |
| Epoch 3 selection (accepted, Δ +0.007) | 0.958 | 20 / 20 | 0.958 | 0.958 |
| Epoch 4 selection (rejected) | 0.942 | 20 / 20 | 0.942 | 0.942 |
| Epoch 5 selection (rejected) | 0.942 | 20 / 20 | 0.942 | 0.942 |
| **Test** | **0.861** | **49 / 50** (no `task_132`) | **0.843** | 0.843 |

Caveats about the committed run:

- The baseline (0.233) was distorted by a stop-hook bug, so epoch 1's +0.718 is
  mostly an infrastructure fix. Under the new gate, epoch 1 would be held back
  until its 3 failed selection tasks were retried. Epoch 3's +0.007 is below one
  task flip and would be rejected with `--min-delta 0.02`.
- Until this branch, the `skill.md` output example described three bugs planted
  in the `auth_service` scenario almost word for word. So test tasks partly had
  their answers in the prompt. The example is now generic, which also means the
  committed skill is no longer the one that produced 0.861.
- The optimizer's failure analysis used to show the scorer's keyword lists. It
  no longer does.
- Re-scoring the committed test reviews with the boundary scorer leaves recall
  unchanged at 0.861 (ok-only). It gives a finding precision of 0.671: 53 of 161
  tagged findings match no planted bug.

**Needs a real re-run:** a clean baseline, the epochs and a single test-split
evaluation on v2, with the current `skill.md` and code.

## Limitations

- **Keyword scoring is a proxy.** A review that mentions a keyword while saying
  the code is fine still counts as a catch. Generic keywords (`catch`, `null`,
  `performance`, which is also a category label) match many reviews. The
  boundary matcher removes substring accidents, not these.
- **Splits are by variant, not by scenario.** Train, selection and test share the
  same 6 scenarios and 30 bug types. So the learned guidance in `skill.md`, which
  names the benchmark's bug types and helpers, is tuned to code the test split
  also contains. The test score measures in-distribution generalisation only.
- **The selection split is small** (20 tasks, plus 2 clean ones in v2). Use
  `--min-delta` and `--confirm-runs` and treat small deltas as noise.
- **The slow update is not gated.** The `SLOW_UPDATE` block is rewritten after
  every epoch, including rejected ones, and is never validated on its own.
- **Only 6 bug-free controls exist** (one per scenario), so the clean pass rate
  is coarse.
- The reviewer is non-deterministic, and runs depend on Claude plan limits.

See [WIKI.md](WIKI.md) for the full design write-up and the epoch-by-epoch history.

## License

MIT. See [LICENSE](LICENSE).
