import json

import pytest

import src.optimizer as opt
import src.runner as runner
from src import paths
from tests.conftest import make_call


# ─── gate ────────────────────────────────────────────────────────────────────

def test_gate_rejects_noise_level_improvement():
    # epoch 3 was accepted on +0.0073 under the old "delta > 0" rule
    d = opt.gate_decision(0.951, [0.9583], min_delta=0.02)
    assert not d.accepted
    assert d.delta == pytest.approx(0.0073)


def test_gate_accepts_clear_improvement():
    d = opt.gate_decision(0.80, [0.85], min_delta=0.02)
    assert d.accepted and d.score == pytest.approx(0.85)


def test_gate_min_delta_zero_keeps_old_behaviour_for_positive_delta():
    assert opt.gate_decision(0.5, [0.5001], min_delta=0.0).accepted


def test_gate_requires_every_confirmation_run():
    assert opt.gate_decision(0.80, [0.86, 0.83], min_delta=0.02).accepted
    d = opt.gate_decision(0.80, [0.86, 0.81], min_delta=0.02)
    assert not d.accepted and "1/2" in d.reason


def test_gate_rejects_runs_with_failures():
    d = opt.gate_decision(0.2, [0.9], min_delta=0.02, run_failures=[3], max_failures=0)
    assert not d.accepted and "failed" in d.reason
    assert opt.gate_decision(0.2, [0.9], 0.02, run_failures=[3], max_failures=3).accepted


def test_gate_boundary_is_inclusive():
    assert opt.gate_decision(0.90, [0.92], min_delta=0.02).accepted


# ─── leakage ─────────────────────────────────────────────────────────────────

def _train_results():
    tasks = [t for t in json.loads(paths.TASKS_V1_PATH.read_text()) if t["split"] == "train"]
    t = next(t for t in tasks if len(t["bugs"]) == 1)
    return t, [{"task_id": t["id"], "scenario": t["scenario"], "split": "train",
                "status": "ok", "n_bugs": 1, "score": 0.0, "caught": [],
                "missed": [t["bugs"][0]["bug_key"]],
                "by_category": {t["bugs"][0]["category"]: {"caught": 0, "total": 1}},
                "review": "Looks fine to me.",
                "usage": {"input_tokens": 0, "output_tokens": 0, "cache_read_input_tokens": 0}}]


def test_failure_analysis_never_shows_scorer_keywords():
    task, results = _train_results()
    text = opt.build_failure_analysis(runner.summarise(results), results,
                                      tasks_path=paths.TASKS_V1_PATH)
    assert task["bugs"][0]["description"] in text        # train ground truth is fine
    assert "keyword" not in text.lower()
    assert str(task["bugs"][0]["keywords"][:4]) not in text


@pytest.mark.parametrize("split", ["test", "selection"])
def test_failure_analysis_refuses_non_train_results(split):
    _, results = _train_results()
    results[0]["split"] = split
    with pytest.raises(opt.LeakageError):
        opt.build_failure_analysis(runner.summarise(results), results)


def test_train_task_map_has_no_held_out_tasks():
    m = opt._train_task_map(paths.TASKS_V2_PATH)
    assert m and all(t["split"] == "train" for t in m.values())


def test_skill_example_mirrors_no_planted_bug():
    from src.dataset.scenarios import SCENARIOS
    from src.scorer import _normalise, keyword_in
    skill = paths.SKILL_PATH.read_text()
    example = _normalise(skill[skill.index("## Output example"):skill.index("<!-- SLOW_UPDATE_START")])
    hits = {(b, k) for sc in SCENARIOS.values() for b, v in sc["bugs"].items()
            for k in v["keywords"] if keyword_in(k, example)}
    # 'performance' is a category label every example finding format contains
    assert hits <= {("n_plus_one", "performance")}
    for banned in ("jwt_secret", "refresh token", "findbyid", "revoked"):
        assert banned not in example


# ─── full epoch with every model call mocked ─────────────────────────────────

@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    tasks = json.loads(paths.TASKS_V2_PATH.read_text())
    tasks_path = tmp_path / "tasks.json"
    tasks_path.write_text(json.dumps(tasks))
    skill = tmp_path / "skill.md"
    skill.write_text("# Skill\n\nStep 3: look for bugs.\n\n"
                     "<!-- SLOW_UPDATE_START -->\n<!-- SLOW_UPDATE_END -->\n")
    keywords = " ".join(kw for t in tasks for b in t["bugs"] for kw in b["keywords"])

    def fake_rollout_complete(system, user, model, json_schema=None, timeout=300):
        # the "improved" skill catches everything; the seed skill catches nothing
        return make_call(keywords if "CHECK EVERYTHING" in system else "No issues found.")

    proposals = []

    def fake_optimizer_complete(system, user, model, json_schema=None, timeout=300):
        if json_schema:   # propose_edit
            proposals.append(user)
            return make_call(structured={"target_step": "Step 3", "rationale": "r",
                                         "old_text": "look for bugs.",
                                         "new_text": "look for bugs. CHECK EVERYTHING."})
        return make_call("- slow update bullet")

    monkeypatch.setattr(runner, "complete", fake_rollout_complete)
    monkeypatch.setattr(opt, "complete", fake_optimizer_complete)
    return {"tasks": tasks_path, "skill": skill, "epochs": tmp_path / "epochs",
            "proposals": proposals}


def test_run_optimizer_accepts_real_improvement_and_logs_gate(sandbox):
    results = opt.run_optimizer(n_epochs=1, tasks_path=sandbox["tasks"],
                                epochs_dir=sandbox["epochs"], skill_path=sandbox["skill"],
                                min_delta=0.02, confirm_runs=1)
    r = results[0]
    assert r.accepted and r.selection_before == 0.0 and r.selection_after == 1.0
    assert len(r.selection_scores) == 2 and r.selection_failures == [0, 0]
    assert "CHECK EVERYTHING" in sandbox["skill"].read_text()
    assert "- slow update bullet" in sandbox["skill"].read_text()
    saved = json.loads((sandbox["epochs"] / "epoch_001" / "epoch_result.json").read_text())
    assert saved["min_delta"] == 0.02 and saved["accepted"] is True
    # the optimizer prompt contained train data only and no keyword lists
    prompt = sandbox["proposals"][0]
    assert "Score keywords" not in prompt


def test_run_epoch_reverts_when_gate_fails(sandbox):
    before = sandbox["skill"].read_text()
    r = opt.run_epoch(1, prev_selection_score=1.0, epoch_dir=sandbox["epochs"] / "e1",
                      tasks_path=sandbox["tasks"], skill_path=sandbox["skill"], min_delta=0.02)
    assert not r.accepted and "min_delta" in r.reason
    assert sandbox["skill"].read_text() == before


def test_run_epoch_rejects_when_selection_tasks_fail(sandbox, monkeypatch):
    import subprocess

    def flaky(system, user, model, json_schema=None, timeout=300):
        if "CHECK EVERYTHING" in system:
            raise subprocess.TimeoutExpired("claude", timeout)
        return make_call("No issues found.")

    monkeypatch.setattr(runner, "complete", flaky)
    r = opt.run_epoch(1, prev_selection_score=0.0, epoch_dir=sandbox["epochs"] / "e1",
                      tasks_path=sandbox["tasks"], skill_path=sandbox["skill"])
    assert not r.accepted
    assert r.selection_failures == [22]
    assert "failed" in r.reason


def test_dry_run_never_touches_skill(sandbox):
    before = sandbox["skill"].read_text()
    r = opt.run_epoch(1, 0.0, sandbox["epochs"] / "e1", dry_run=True,
                      tasks_path=sandbox["tasks"], skill_path=sandbox["skill"])
    assert not r.accepted and r.reason == "dry run"
    assert sandbox["skill"].read_text() == before


def test_old_epoch_results_still_load():
    for p in sorted(paths.EPOCHS_DIR.glob("epoch_*/epoch_result.json")):
        opt.EpochResult(**json.loads(p.read_text()))
