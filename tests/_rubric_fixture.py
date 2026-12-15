"""A test-only scoring rubric.

The template ships no rubric: every user writes their own in
`scoring.rubric`. Tests of the scoring and gating machinery need one, so this
is it. Its keys and weights mirror a rubric that ran in production, which is
what the regression cases in the tests were measured against.
"""

from types import SimpleNamespace

RUBRIC_PROFILE = {"scoring": {"rubric": [
    {"key": "seniority_fit", "points": 25, "must_have": True,
     "guidance": "Level and function match what the person wants."},
    {"key": "domain_fit", "points": 30, "must_have": True,
     "guidance": "The role's own area is one of {domains}."},
    {"key": "scope_ownership", "points": 20, "must_have": True,
     "guidance": "The role carries the ownership the person wants."},
    {"key": "location_fit", "points": 15,
     "guidance": "{preferred} earns full marks. A preference, not a gate."},
    {"key": "company_fit", "points": 10,
     "guidance": "The company is one the person would want to join."},
]}}

SETTINGS = SimpleNamespace(profile=RUBRIC_PROFILE)
