"""Dead postings must be remembered, not rediscovered every week.

verify.filter_open printed its drops and discarded them, so nothing learned
that a posting does not exist. Two dead postings were rediscovered, re-scored
and re-dropped on three separate runs. On the last of them they were the #1
and #2 scored roles, in the 90s, and the week surfaced nothing.
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from job_agent import pipeline  # noqa: E402
from job_agent.models import Role  # noqa: E402
from job_agent.store import Store  # noqa: E402

_DEAD = pipeline._DEAD_FOR_GOOD

_DEAD_A = Role(company="Vandelay",
               title="Senior Director of Supply Chain Management, Logistics and Risk",
               apply_url="https://job-boards.greenhouse.io/vandelay/jobs/6000000202")
_DEAD_B = Role(company="Cyberdyne", title="Senior Director, Platform Supply Chains",
               apply_url="https://job-boards.greenhouse.io/cyberdyne/jobs/8000000303")


def test_the_two_repeat_offenders_are_recorded(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    n = pipeline.remember_dead_postings(store, [(_DEAD_A, _DEAD), (_DEAD_B, _DEAD)])
    assert n == 2
    assert {a.status for a in store.list_applications()} == {"closed"}


def test_a_remembered_posting_does_not_come_back_next_run(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    pipeline.remember_dead_postings(store, [(_DEAD_A, _DEAD)])
    assert store.filter_new_roles([_DEAD_A], months=6) == []


def test_it_is_remembered_by_posting_id_not_title(tmp_path):
    """A retitled dead posting is the same dead posting."""
    store = Store(tmp_path / "db.sqlite3")
    pipeline.remember_dead_postings(store, [(_DEAD_A, _DEAD)])
    retitled = Role(company="Vandelay", title="Senior Director, Logistics Supply Chain",
                    apply_url="https://job-boards.greenhouse.io/vandelay/jobs/6000000202")
    assert store.filter_new_roles([retitled], months=6) == []


def test_a_genuine_repost_with_a_new_id_still_surfaces(tmp_path):
    """Greenhouse ids are not reused, so a new id is a new posting."""
    store = Store(tmp_path / "db.sqlite3")
    pipeline.remember_dead_postings(store, [(_DEAD_A, _DEAD)])
    repost = Role(company="Vandelay", title="VP, Logistics Supply Chain",
                  apply_url="https://job-boards.greenhouse.io/vandelay/jobs/9999999999")
    assert store.filter_new_roles([repost], months=6) == [repost]


def test_a_model_read_verdict_is_not_recorded(tmp_path):
    """Only the deterministic two-signal reason blacklists a posting — a model
    misread must not bury a live role for six months."""
    store = Store(tmp_path / "db.sqlite3")
    n = pipeline.remember_dead_postings(
        store, [(_DEAD_A, "model read the posting and it is closed/expired")])
    assert n == 0
    assert store.filter_new_roles([_DEAD_A], months=6) == [_DEAD_A]


def test_no_drops_is_a_noop(tmp_path):
    store = Store(tmp_path / "db.sqlite3")
    assert pipeline.remember_dead_postings(store, []) == 0
    assert pipeline.remember_dead_postings(store, None) == 0


def test_filter_open_hands_back_its_drops():
    """The plumbing: filter_open used to print drops and discard them."""
    import inspect
    from job_agent import verify
    assert "dropped_out" in inspect.signature(verify.filter_open).parameters
