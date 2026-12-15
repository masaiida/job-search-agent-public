"""The rubric belongs to the user: `scoring.rubric` in the profile replaces
the fallback entirely, including which components are must-haves."""

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import matching, pipeline  # noqa: E402
from job_agent.models import Role  # noqa: E402

PROFILE = {
    "targeting": {"domains": ["fleet tracking"]},
    "search": {"min_relevance_score": 60},
    "scoring": {"rubric": [
        {"key": "craft", "points": 40, "must_have": True,
         "guidance": "Hands-on work in {domains}?"},
        {"key": "team", "points": 35, "guidance": "Small team, high trust?"},
        {"key": "commute", "points": 25, "guidance": "Within an hour?"},
    ]},
}


class _FakeLLM:
    def __init__(self, payload, profile):
        self.payload, self.prompt = payload, None
        self.settings = SimpleNamespace(profile=profile)

    def complete(self, prompt, **k):
        self.prompt = prompt
        return json.dumps(self.payload)

    @staticmethod
    def extract_json(text):
        return json.loads(text)


def _role():
    return Role(company="globex", title="Staff Engineer",
                apply_url="https://example.com/jobs/1", description="x")


def test_custom_rubric_is_what_gets_scored():
    keys = [k for k, _, _ in matching.rubric(PROFILE)]
    assert keys == ["craft", "team", "commute"]
    assert "fleet tracking" in matching.rubric(PROFILE)[0][2]


def test_prompt_lists_only_the_users_components_and_must_haves():
    p = matching.build_prompt(PROFILE, "[]")
    assert "craft (0-40)" in p and "commute (0-25)" in p
    assert "seniority_fit" not in p and "domain_fit" not in p
    assert "A 0 on craft DISQUALIFIES" in p
    assert "60+" in p


def test_no_must_haves_means_no_disqualify_sentence_and_no_gate():
    prof = {"scoring": {"rubric": [
        {"key": "a", "points": 50, "guidance": "x"},
        {"key": "b", "points": 50, "guidance": "y"}]}}
    assert "DISQUALIFIES" not in matching.build_prompt(prof, "[]")
    r = _role()
    r.score_breakdown = {"a": 0, "b": 0}
    kept, gated = pipeline.gate_hard_requirements([r], prof)
    assert kept == [r] and gated == []


def test_scores_parse_and_gate_against_the_custom_keys():
    llm = _FakeLLM([{"craft": 0, "team": 35, "commute": 25,
                     "seniority_fit": 25, "rationale": "x"}], PROFILE)
    role = matching.score_roles(llm, [_role()])[0]
    assert role.score_breakdown == {"craft": 0, "team": 35, "commute": 25}
    assert role.relevance_score == 60
    assert matching.format_breakdown(role, PROFILE) == \
        "craft 0/40 · team 35/35 · commute 25/25"
    kept, gated = pipeline.gate_hard_requirements([role], PROFILE)
    assert kept == [] and gated[0][1] == "craft 0"


@pytest.mark.parametrize("rubric, msg", [
    ([{"key": "a", "points": 60, "guidance": "x"},
      {"key": "b", "points": 30, "guidance": "y"}], "add up to 90"),
    ([{"key": "A b", "points": 100, "guidance": "x"}], "lowercase"),
    ([{"key": "a", "points": 50, "guidance": "x"},
      {"key": "a", "points": 50, "guidance": "x"}], "twice"),
    ([{"key": "a", "points": 0, "guidance": "x"}], "whole number"),
    ([{"key": "a", "points": 100}], "guidance is empty"),
    ("not a list", "must be a list"),
])
def test_a_malformed_rubric_fails_loudly(rubric, msg):
    with pytest.raises(matching.RubricError, match=msg):
        matching.rubric({"scoring": {"rubric": rubric}})


def test_blank_scoring_stops_the_run_instead_of_falling_back():
    for prof in ({}, {"scoring": None}, {"scoring": {"rubric": []}}):
        with pytest.raises(matching.RubricError, match="No scoring rubric"):
            matching.rubric(prof)
        assert matching.has_rubric(prof) is False


def test_breakdown_without_a_rubric_still_prints():
    r = _role()
    r.score_breakdown = {"a": 3}
    assert matching.format_breakdown(r, {}) == "a 3"


def test_the_example_profile_is_a_complete_valid_example():
    import yaml
    prof = yaml.safe_load((Path(__file__).resolve().parents[1] / "config"
                           / "profile.example.yaml").read_text())
    assert len(matching.rubric(prof)) >= 2


def test_the_run_refuses_an_unedited_example_or_a_missing_rubric():
    import yaml
    example = yaml.safe_load((Path(__file__).resolve().parents[1] / "config"
                              / "profile.example.yaml").read_text())
    assert "fictional example" in pipeline.profile_problem(example)
    mine = dict(example, identity={"email": "me@mail.test"})
    assert pipeline.profile_problem(mine) == ""
    del mine["scoring"]
    assert "No scoring rubric" in pipeline.profile_problem(mine)
