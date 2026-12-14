"""Tests for the JSON extraction helper (no network)."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent.llm import LLM  # noqa: E402


def test_extract_plain_array():
    assert LLM.extract_json('[{"a": 1}]') == [{"a": 1}]


def test_extract_fenced_json():
    text = "Here you go:\n```json\n[{\"company\": \"Acme\"}]\n```\nDone."
    assert LLM.extract_json(text) == [{"company": "Acme"}]


def test_extract_object_with_prose():
    text = 'The result is {"score": 88, "why": "fit"} — hope that helps.'
    assert LLM.extract_json(text) == {"score": 88, "why": "fit"}


def test_extract_raises_without_json():
    try:
        LLM.extract_json("no json here")
    except ValueError:
        return
    raise AssertionError("expected ValueError")
