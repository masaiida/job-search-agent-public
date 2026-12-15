"""Scoring rubric — every score must decompose into auditable components.

Before this, scoring was one instruction ("70+ is a strong fit, penalize
mismatches") with no rubric and no weights, so the model invented a scale per
run and a 44 could not be explained or compared to a 12.
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from _rubric_fixture import RUBRIC_PROFILE, SETTINGS  # noqa: E402

from job_agent import matching  # noqa: E402
from job_agent.llm import LLM  # noqa: E402
from job_agent.models import Role  # noqa: E402


class _FakeLLM:
    settings = SETTINGS

    def __init__(self, payload):
        self.payload = payload
        self.prompt = None

    def complete(self, prompt, **k):
        self.prompt = prompt
        return json.dumps(self.payload)

    @staticmethod
    def extract_json(text):
        return json.loads(text)


def _role(title="Head of Supply Chain, Logistics", desc="Own the logistics budget."):
    return Role(company="acme", title=title,
                apply_url="https://job-boards.greenhouse.io/acme/jobs/123456",
                location="Remote - US", description=desc)


def test_rubric_weights_sum_to_100():
    assert sum(w for _, w, _ in matching.rubric(RUBRIC_PROFILE)) == 100


def test_prompt_contains_the_rubric_and_the_description():
    llm = _FakeLLM([{"seniority_fit": 25, "domain_fit": 30, "scope_ownership": 20,
                     "location_fit": 15, "company_fit": 10, "rationale": "x"}])
    matching.score_roles(llm, [_role()])
    for key, weight, _ in matching.rubric(RUBRIC_PROFILE):
        assert f"{key} (0-{weight})" in llm.prompt
    assert "Own the logistics budget." in llm.prompt


def test_score_is_the_sum_of_components_not_the_models_total():
    # The model's own total is ignored — the score must be reproducible from
    # the parts shown to the user.
    llm = _FakeLLM([{"seniority_fit": 10, "domain_fit": 6, "scope_ownership": 4,
                     "location_fit": 0, "company_fit": 6,
                     "relevance_score": 99, "rationale": "ops role"}])
    role = matching.score_roles(llm, [_role()])[0]
    assert role.relevance_score == 26
    assert role.score_breakdown == {
        "seniority_fit": 10, "domain_fit": 6, "scope_ownership": 4,
        "location_fit": 0, "company_fit": 6}


def test_components_are_clamped_to_their_weights():
    llm = _FakeLLM([{"seniority_fit": 999, "domain_fit": -5, "scope_ownership": "x",
                     "location_fit": 15, "company_fit": 10, "rationale": ""}])
    role = matching.score_roles(llm, [_role()])[0]
    assert role.score_breakdown["seniority_fit"] == 25    # capped at weight
    assert role.score_breakdown["domain_fit"] == 0        # negative -> 0
    assert role.score_breakdown["scope_ownership"] == 0   # unparseable -> 0
    assert role.relevance_score == 50


def test_format_breakdown_is_readable_and_shows_denominators():
    llm = _FakeLLM([{"seniority_fit": 25, "domain_fit": 15, "scope_ownership": 10,
                     "location_fit": 15, "company_fit": 5, "rationale": ""}])
    role = matching.score_roles(llm, [_role()])[0]
    out = matching.format_breakdown(role, RUBRIC_PROFILE)
    assert "seniority_fit 25/25" in out
    assert "domain_fit 15/30" in out
    assert "company_fit 5/10" in out


def test_roles_sorted_high_to_low():
    llm = _FakeLLM([
        {"seniority_fit": 5, "domain_fit": 5, "scope_ownership": 0,
         "location_fit": 0, "company_fit": 0, "rationale": ""},
        {"seniority_fit": 25, "domain_fit": 30, "scope_ownership": 20,
         "location_fit": 15, "company_fit": 10, "rationale": ""},
    ])
    out = matching.score_roles(llm, [_role(title="A"), _role(title="B")])
    assert [r.title for r in out] == ["B", "A"]
    assert out[0].relevance_score == 100


def test_malformed_output_falls_back_without_crashing():
    llm = _FakeLLM({"not": "a list"})
    role = matching.score_roles(llm, [_role()])[0]
    assert role.relevance_score == 0
    assert role.score_breakdown == {}
    assert "Could not score" in role.rationale


def test_empty_roles_is_noop():
    assert matching.score_roles(_FakeLLM([]), []) == []


# ── batched scoring, and never crashing the run ─────────────────────────────
#
# One run died in score_roles with "No JSON found in model
# output" and an EMPTY response body. Removing the location filter took the
# scored field from ~10 roles to 87, all sent in ONE call; 87 result objects
# do not fit in max_tokens 8000. score_roles already had a neutral fallback
# for a length mismatch, but extract_json raises before reaching it.

class _Recorder:
    """Counts calls and returns a canned response per call."""

    settings = SETTINGS

    def __init__(self, responses):
        self._responses = list(responses)
        self.batch_sizes = []

    def complete(self, prompt, **kw):
        import json as _json
        # The payload is the JSON array of roles in the prompt.
        start = prompt.index("Roles (JSON):") + len("Roles (JSON):")
        arr = prompt[start:prompt.index("Return ONLY a JSON array")].strip()
        self.batch_sizes.append(len(_json.loads(arr)))
        return self._responses.pop(0)

    @staticmethod
    def extract_json(text):
        return LLM.extract_json(text)


def _ok(n):
    import json as _json
    return _json.dumps([{"seniority_fit": 25, "domain_fit": 30,
                         "scope_ownership": 20, "location_fit": 15,
                         "company_fit": 10, "rationale": "r"} for _ in range(n)])


def _roles(n):
    return [Role(company=f"c{i}", title=f"VP Supply Chain {i}",
                 apply_url=f"https://x/{i}") for i in range(n)]


def test_scoring_is_split_into_batches():
    """87 roles in one call is what broke the run."""
    llm = _Recorder([_ok(20), _ok(20), _ok(20), _ok(20), _ok(7)])
    out = matching.score_roles(llm, _roles(87))
    assert llm.batch_sizes == [20, 20, 20, 20, 7]
    assert len(out) == 87
    assert all(r.relevance_score == 100 for r in out)


def test_a_small_field_still_uses_a_single_call():
    llm = _Recorder([_ok(9)])
    matching.score_roles(llm, _roles(9))
    assert llm.batch_sizes == [9]


def test_an_empty_response_no_longer_crashes_the_run():
    """The exact failure: empty body -> extract_json raises."""
    llm = _Recorder([""])
    out = matching.score_roles(llm, _roles(5))
    assert len(out) == 5
    assert all(r.relevance_score == 0 for r in out)
    assert all("unparseable" in r.rationale for r in out)


def test_a_raising_model_call_does_not_crash_the_run():
    class _Boom:
        settings = SETTINGS

        def complete(self, *a, **k):
            raise RuntimeError("overloaded")
        extract_json = staticmethod(LLM.extract_json)
    out = matching.score_roles(_Boom(), _roles(3))
    assert [r.relevance_score for r in out] == [0, 0, 0]
    assert all("RuntimeError" in r.rationale for r in out)


def test_one_bad_batch_does_not_lose_the_others():
    """A failure in batch 2 must not cost the 40 roles either side of it."""
    llm = _Recorder([_ok(20), "", _ok(20)])
    out = matching.score_roles(llm, _roles(60))
    assert len(out) == 60
    assert sum(1 for r in out if r.relevance_score == 100) == 40
    assert sum(1 for r in out if r.relevance_score == 0) == 20


def test_an_unscorable_role_is_never_hard_gated():
    """A scoring failure must not look like a positive hard-requirement
    judgement — that would silently delete the role instead of showing 0."""
    from job_agent.pipeline import gate_hard_requirements
    llm = _Recorder([""])
    out = matching.score_roles(llm, _roles(3))
    assert all(r.score_breakdown == {} for r in out)
    kept, gated = gate_hard_requirements(out, RUBRIC_PROFILE)
    assert len(kept) == 3 and gated == []


def test_results_stay_sorted_across_batches():
    import json as _json
    lo = _json.dumps([{"seniority_fit": 1, "domain_fit": 1,
                       "scope_ownership": 1, "location_fit": 1,
                       "company_fit": 1, "rationale": "lo"}] * 20)
    hi = _json.dumps([{"seniority_fit": 25, "domain_fit": 30,
                       "scope_ownership": 20, "location_fit": 15,
                       "company_fit": 10, "rationale": "hi"}] * 5)
    # Batch 1 is the first 20 roles (all low), batch 2 the last 5 (all high).
    out = matching.score_roles(_Recorder([lo, hi]), _roles(25))
    assert out[0].relevance_score == 100 and out[-1].relevance_score == 5


# ── salvaging a malformed scoring response ──────────────────────────────────
#
# In one run, two batches of 20 "returned unparseable output (9041 chars)" and
# (7154 chars). 40 of ~140 roles scored 0. raw_decode is all-or-nothing, so one
# bad object at the end discarded the nineteen good ones before it — and the
# log recorded only a character count, so the cause could not be worked out.

def _obj(n, score=25):
    return ", ".join(
        '{"seniority_fit": %d, "domain_fit": 30, "scope_ownership": 20, '
        '"location_fit": 15, "company_fit": 10, "rationale": "r%d"}' % (score, i)
        for i in range(n))


def test_salvage_recovers_a_truncated_array():
    """The real shape: the array is cut off mid-object."""
    text = "[" + _obj(19) + ', {"seniority_fit": 25, "domain_f'
    got = matching.salvage_json_array(text)
    assert len(got) == 19
    assert got[0]["rationale"] == "r0"


def test_salvage_recovers_from_a_complete_array_too():
    assert len(matching.salvage_json_array("[" + _obj(5) + "]")) == 5


def test_salvage_handles_fences_and_leading_prose():
    text = "Here are the scores:\n```json\n[" + _obj(3) + "]\n```\nHope that helps."
    assert len(matching.salvage_json_array(text)) == 3


def test_salvage_handles_an_unclosed_fence():
    text = "```json\n[" + _obj(2)
    assert len(matching.salvage_json_array(text)) == 2


def test_salvage_returns_empty_on_nothing_usable():
    for text in ("", None, "I was unable to score these roles.", "{}"):
        assert matching.salvage_json_array(text) == []


def test_a_truncated_batch_scores_the_prefix_and_neutrals_only_the_tail():
    """The whole point: 19 good scores must survive one bad 20th."""
    llm = _Recorder(["[" + _obj(19) + ', {"seniority_f'])
    out = matching.score_roles(llm, _roles(20))
    scored = [r for r in out if r.score_breakdown]
    assert len(scored) == 19
    assert all(r.relevance_score == 100 for r in scored)
    unscored = [r for r in out if not r.score_breakdown]
    assert len(unscored) == 1 and unscored[0].relevance_score == 0


def test_a_surplus_response_is_truncated_not_discarded():
    llm = _Recorder([_ok(25)])
    out = matching.score_roles(llm, _roles(20))
    assert len(out) == 20
    assert all(r.relevance_score == 100 for r in out)


def test_unparseable_output_is_logged_with_its_content(capsys):
    """The previous log said only "(9041 chars)" — undiagnosable."""
    llm = _Recorder(["I could not complete this scoring request, sorry."])
    matching.score_roles(llm, _roles(3))
    log = capsys.readouterr().out
    assert "starts:" in log and "ends:" in log
    assert "could not complete" in log


def test_the_scoring_token_budget_leaves_room_for_a_full_batch():
    """20 objects with rationales did not fit in 8000."""
    assert matching._SCORE_MAX_TOKENS >= 16000
