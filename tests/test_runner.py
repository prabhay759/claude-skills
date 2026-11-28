import json
import os
import subprocess
from pathlib import Path

import pytest

import src.runner as runner
from tests.conftest import make_call

TASKS = [
    {"id": "task_001", "split": "selection", "scenario": "s", "pr_title": "t",
     "pr_description": "d", "diff": "+x",
     "bugs": [{"id": "bug_1", "bug_key": "no_ttl", "category": "performance",
               "keywords": ["TTL"], "description": ""}]},
    {"id": "task_002", "split": "selection", "scenario": "s", "pr_title": "t",
     "pr_description": "d", "diff": "+y",
     "bugs": [{"id": "bug_1", "bug_key": "sql_injection", "category": "security",
               "keywords": ["SQL injection"], "description": ""},
              {"id": "bug_2", "bug_key": "any_type", "category": "type_safety",
               "keywords": ["any"], "description": ""}]},
    {"id": "task_003", "split": "selection", "scenario": "s", "pr_title": "t",
     "pr_description": "d", "diff": "+z", "bugs": []},
    {"id": "task_004", "split": "train", "scenario": "s", "pr_title": "t",
     "pr_description": "d", "diff": "+w", "bugs": []},
]


@pytest.fixture
def env(tmp_path, monkeypatch):
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(TASKS))
    skill = tmp_path / "skill.md"
    skill.write_text("skill v1")
    calls = []

    def fake_complete(system, user, model, json_schema=None, timeout=300):
        calls.append(user)
        if "+x" in user:
            raise subprocess.TimeoutExpired("claude", timeout)
        if "+y" in user:
            return make_call("[SEVERITY: HIGH] Line 1 — SQL injection\nCategory: security")
        return make_call("No issues found.")

    monkeypatch.setattr(runner, "complete", fake_complete)
    return {"tasks": tasks_path, "skill": skill, "out": tmp_path / "out" / "sel.jsonl",
            "calls": calls}


def _run(env, **kw):
    return runner.run_rollout("selection", output_path=env["out"], tasks_path=env["tasks"],
                              skill_path=env["skill"], verbose=False, workers=2, **kw)


def test_failures_are_recorded_not_dropped(env):
    results = _run(env)
    by_id = {r["task_id"]: r for r in results}
    assert set(by_id) == {"task_001", "task_002", "task_003"}
    assert by_id["task_001"]["status"] == "timeout"
    assert by_id["task_001"]["score"] == 0.0
    assert by_id["task_001"]["missed"] == ["no_ttl"]
    assert by_id["task_002"]["status"] == "ok" and by_id["task_002"]["score"] == 0.5
    assert len(runner.load_results(env["out"])) == 3   # written to disk too


def test_errors_are_recorded(env, monkeypatch):
    def boom(**kw):
        raise RuntimeError("Claude session limit: resets 3pm")
    monkeypatch.setattr(runner, "complete", lambda *a, **k: boom())
    results = _run(env)
    assert {r["status"] for r in results} == {"error"}
    assert "session limit" in results[0]["error"]


def test_summary_counts_failures_and_missing_as_zero(env):
    _run(env)
    expected = runner.select_tasks(env["tasks"], "selection")
    s = runner.summarise(runner.load_results(env["out"]), expected_tasks=expected)
    assert s["n_tasks"] == 3 and s["n_ok"] == 2 and s["n_timeout"] == 1
    assert s["failed_task_ids"] == ["task_001"]
    assert s["mean_score"] == 0.25          # (0 + 0.5) / 2 buggy tasks
    assert s["mean_score_ok_only"] == 0.5   # the old, optimistic number
    assert s["clean_pass_rate"] == 1.0
    assert s["top_missed_bugs"] == [("any_type", 1)]   # timeout is not a skill miss

    # a task with no record at all is "missing" and also counts as 0
    only_one = [r for r in runner.load_results(env["out"]) if r["task_id"] == "task_002"]
    s2 = runner.summarise(only_one, expected_tasks=expected)
    assert s2["n_missing"] == 2 and s2["mean_score"] == 0.25
    assert s2["by_category"]["performance"] == {"caught": 0, "total": 1, "rate": 0.0}


def test_legacy_records_without_status_still_summarise():
    legacy = [{"task_id": "a", "n_bugs": 1, "score": 1.0, "caught": ["k"], "missed": [],
               "by_category": {"logic": {"caught": 1, "total": 1}},
               "usage": {"input_tokens": 1, "output_tokens": 1, "cache_read_input_tokens": 0}}]
    s = runner.summarise(legacy)
    assert s["mean_score"] == 1.0 and s["n_failed"] == 0


def test_resume_reruns_failed_tasks_and_keeps_successes(env):
    _run(env)
    env["calls"].clear()
    second = _run(env)
    # only the timed-out task is retried
    assert [r["task_id"] for r in second] == ["task_001"]
    assert len(env["calls"]) == 1
    backups = list(env["out"].parent.glob("sel.stale-*.jsonl"))
    assert len(backups) == 1
    assert {r["task_id"] for r in runner.load_results(env["out"])} == {"task_001", "task_002", "task_003"}


def test_resume_does_not_reuse_results_from_another_skill(env):
    _run(env)
    env["skill"].write_text("skill v2 — edited")
    env["calls"].clear()
    second = _run(env)
    assert len(second) == 3 and len(env["calls"]) == 3
    sha = runner.skill_hash("skill v2 — edited")
    assert all(r["skill_sha256"] == sha for r in runner.load_results(env["out"]))


def test_resume_does_not_reuse_legacy_records_without_skill_hash(env):
    env["out"].parent.mkdir(parents=True)
    env["out"].write_text(json.dumps({"task_id": "task_002", "score": 1.0}) + "\n")
    results = _run(env)
    assert {r["task_id"] for r in results} == {"task_001", "task_002", "task_003"}


def test_load_results_last_record_wins(tmp_path):
    p = tmp_path / "r.jsonl"
    p.write_text(json.dumps({"task_id": "a", "score": 0.0}) + "\n"
                 + json.dumps({"task_id": "a", "score": 1.0}) + "\n")
    assert runner.load_results(p) == [{"task_id": "a", "score": 1.0}]


def test_default_paths_do_not_depend_on_cwd(tmp_path, monkeypatch):
    import src.optimizer as optimizer
    from src import paths
    monkeypatch.chdir(tmp_path)
    root = Path(runner.__file__).resolve().parent.parent
    assert paths.ROOT_DIR == root
    assert runner.SKILL_PATH.is_absolute() and runner.SKILL_PATH.exists()
    assert runner.DEFAULT_TASKS.is_absolute() and runner.DEFAULT_TASKS.exists()
    assert optimizer.EPOCHS_DIR.is_absolute() and optimizer.EPOCHS_DIR.exists()
    assert optimizer.SKILL_PATH == paths.SKILL_PATH
    assert os.getcwd() == str(tmp_path)


def test_cli_main_reports_failures(env, capsys):
    runner.main(["--split", "selection", "--tasks", str(env["tasks"]),
                 "--skill", str(env["skill"]), "--output", str(env["out"]), "--quiet"])
    out = capsys.readouterr().out
    assert "failed 1: 1 timeout" in out
    assert "task_001" in out
