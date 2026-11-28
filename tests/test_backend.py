import json
import subprocess

import pytest

import src.backend as backend


class _Proc:
    def __init__(self, stdout: str, returncode: int = 0, stderr: str = ""):
        self.stdout, self.returncode, self.stderr = stdout, returncode, stderr


def _envelope(**kw) -> str:
    base = {"result": "", "usage": {"input_tokens": 7, "output_tokens": 3,
                                    "cache_read_input_tokens": 2}, "total_cost_usd": 0.01}
    base.update(kw)
    return json.dumps(base)


def test_complete_parses_envelope_without_calling_claude(monkeypatch):
    seen = {}

    def fake_run(cmd, **kwargs):
        seen["cmd"], seen["kwargs"] = cmd, kwargs
        return _Proc(_envelope(result="No issues found."))

    monkeypatch.setattr(backend.subprocess, "run", fake_run)
    call = backend.complete(system="SYS", user="USER", model="m", timeout=7)

    assert call.text == "No issues found."
    assert call.usage["cache_read_input_tokens"] == 2
    assert call.cost_usd == 0.01
    assert seen["cmd"][:2] == ["claude", "--print"]
    assert seen["kwargs"]["timeout"] == 7
    assert seen["kwargs"]["input"] == "USER"
    assert seen["kwargs"]["env"]["CLAUDE_OPTIMIZER_SUBPROCESS"] == "1"


def test_complete_structured_output(monkeypatch):
    monkeypatch.setattr(backend.subprocess, "run",
                        lambda cmd, **kw: _Proc(_envelope(structured_output={"a": 1})))
    call = backend.complete(system="s", user="u", model="m", json_schema={"type": "object"})
    assert call.structured == {"a": 1}
    assert json.loads(call.text) == {"a": 1}


@pytest.mark.parametrize("text", [
    "You've hit your session limit · resets 3:50pm",
    "Stop hook alert: there are untracked files in the repository",
])
def test_complete_rejects_corrupted_responses(monkeypatch, text):
    monkeypatch.setattr(backend.subprocess, "run", lambda cmd, **kw: _Proc(_envelope(result=text)))
    with pytest.raises(RuntimeError):
        backend.complete(system="s", user="u", model="m")


def test_complete_propagates_timeout(monkeypatch):
    def fake_run(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, kw["timeout"])
    monkeypatch.setattr(backend.subprocess, "run", fake_run)
    with pytest.raises(subprocess.TimeoutExpired):
        backend.complete(system="s", user="u", model="m", timeout=1)


def test_autouse_guard_blocks_real_calls():
    with pytest.raises(AssertionError, match="real subprocess call"):
        backend.complete(system="s", user="u", model="m")
