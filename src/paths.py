"""
Repository-relative paths.

Everything is resolved from the repository root (the parent of ``src/``), so
the CLIs behave the same no matter which directory they are launched from.
"""

from __future__ import annotations

from pathlib import Path

ROOT_DIR   = Path(__file__).resolve().parent.parent
DATA_DIR   = ROOT_DIR / "data"
EPOCHS_DIR = DATA_DIR / "epochs"
SKILL_PATH = ROOT_DIR / "skill.md"

# v1: the original 150 buggy tasks — the dataset every committed result used.
TASKS_V1_PATH = DATA_DIR / "tasks.json"
# v2: v1 (identical ids, splits and content) + bug-free control PRs.
TASKS_V2_PATH = DATA_DIR / "tasks_v2.json"

