import json
from collections import Counter

from src import paths
from src.dataset import generator


def test_v1_regenerates_byte_identical_to_committed_file(tmp_path):
    generator.generate("v1", data_dir=tmp_path)
    assert (tmp_path / "tasks.json").read_bytes() == paths.TASKS_V1_PATH.read_bytes()


def test_v2_regenerates_byte_identical_to_committed_file(tmp_path):
    generator.generate("v2", data_dir=tmp_path)
    assert (tmp_path / "tasks_v2.json").read_bytes() == paths.TASKS_V2_PATH.read_bytes()


def test_generation_is_deterministic():
    assert generator.build_tasks_v1() == generator.build_tasks_v1()
    assert generator.build_tasks_v2() == generator.build_tasks_v2()


def test_v1_shape():
    tasks = generator.build_tasks_v1()
    assert len(tasks) == 150
    assert Counter(t["split"] for t in tasks) == {"train": 80, "selection": 20, "test": 50}
    assert sum(len(t["bugs"]) for t in tasks) == 330
    assert all(1 <= len(t["bugs"]) <= 3 for t in tasks)
    assert [t["id"] for t in tasks] == [f"task_{i:03d}" for i in range(1, 151)]


def test_v2_keeps_v1_untouched_and_adds_clean_controls():
    v1 = generator.build_tasks_v1()
    v2 = generator.build_tasks_v2()
    assert v2[:150] == v1
    clean = v2[150:]
    assert [t["id"] for t in clean] == [f"task_{i}" for i in range(151, 157)]
    assert all(t["bugs"] == [] for t in clean)
    assert Counter(t["split"] for t in clean) == generator.CLEAN_SPLIT_SIZES
    assert sorted(t["scenario"] for t in clean) == sorted(generator.SCENARIOS)
    # a clean diff must differ from every buggy variant of the same scenario
    buggy_diffs = {t["diff"] for t in v1}
    assert all(t["diff"] not in buggy_diffs for t in clean)


def test_clean_auth_code_has_every_fix():
    code = generator.SCENARIOS["auth_service"]["generate_code"](set())
    assert "process.env.JWT_SECRET" in code
    assert "revoked: true" in code
    assert "'15m'" in code


def test_committed_tasks_file_is_valid_json():
    assert len(json.loads(paths.TASKS_V1_PATH.read_text())) == 150
