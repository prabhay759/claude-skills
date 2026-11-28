"""Shared fixtures. No test may ever reach the real `claude` CLI."""

from __future__ import annotations

import pytest

import src.backend as backend


@pytest.fixture(autouse=True)
def _forbid_real_model_calls(monkeypatch):
    """Fail loudly if anything tries to spawn a real subprocess via the backend."""
    def _blocked(*args, **kwargs):
        raise AssertionError(f"real subprocess call attempted: {args[:1]}")
    monkeypatch.setattr(backend.subprocess, "run", _blocked)
    yield


def make_call(text: str = "", structured: dict | None = None):
    return backend.CallResult(
        text=text,
        structured=structured,
        usage={"input_tokens": 10, "output_tokens": 5,
               "cache_creation_input_tokens": 0, "cache_read_input_tokens": 3},
        cost_usd=0.001,
    )
