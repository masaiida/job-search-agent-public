"""scripts/add_board.py — reading a board slug out of a posting URL. No network.

Every company and slug here is invented.
"""

import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import add_board  # noqa: E402

_ROOT = Path(__file__).resolve().parents[1]


def _slug(url):
    r = add_board.parse(url)
    return r["ats"], r["slug"], r["certain"]


def test_greenhouse_url_shapes():
    for url in ("https://job-boards.greenhouse.io/acme/jobs/1000000001",
                "https://boards.greenhouse.io/acme/jobs/1000000001",
                "https://job-boards.eu.greenhouse.io/acme/jobs/1000000001",
                "boards.greenhouse.io/acme/jobs/1000000001?gh_src=abc",
                "https://boards.greenhouse.io/embed/job_app?for=acme&token=1000000001",
                "https://boards-api.greenhouse.io/v1/boards/acme/jobs"):
        assert _slug(url) == ("greenhouse", "acme", True), url


def test_lever_and_ashby_url_shapes():
    assert _slug("https://jobs.lever.co/Globex/12345678-1234-1234-1234-1234567890ab") \
        == ("lever", "globex", True)
    assert _slug("https://jobs.eu.lever.co/globex/12345678-1234-1234-1234-1234567890ab/apply") \
        == ("lever", "globex", True)
    assert _slug("https://jobs.ashbyhq.com/wonka/aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee") \
        == ("ashby", "wonka", True)


def test_a_company_hosted_embed_is_a_guess_not_a_fact():
    """The slug is not in the URL at all, so it must never be reported as
    certain, and --add must refuse it."""
    ats, slug, certain = _slug("https://www.initech.com/careers/open?gh_jid=1000000001")
    assert (ats, slug, certain) == ("greenhouse", "initech", False)
    assert _slug("https://careers.initech.com/job?gh_jid=1&source=initechco") \
        == ("greenhouse", "initechco", False)


def test_unreadable_ats_and_job_boards_return_no_slug():
    for url in ("https://acme.wd1.myworkdayjobs.com/en-US/careers/job/VP_R123",
                "https://jobs.smartrecruiters.com/Acme/123-vp-supply-chain",
                "https://www.linkedin.com/jobs/view/123",
                "https://www.acme.com/careers",
                "https://boards.greenhouse.io/embed/job_app",
                ""):
        r = add_board.parse(url)
        assert r["ats"] is None and r["slug"] == "", url
        assert r["note"], url


def test_add_turns_an_empty_list_into_a_block_list_and_keeps_comments():
    text = (_ROOT / "config" / "boards.yaml").read_text(encoding="utf-8")
    new, changed = add_board.add_to_registry(text, "lever", "globex")
    assert changed
    assert yaml.safe_load(new)["lever"] == ["globex"]
    assert "How to add a company" in new          # instructions survive
    new2, _ = add_board.add_to_registry(new, "lever", "initech")
    assert yaml.safe_load(new2)["lever"] == ["globex", "initech"]
    assert yaml.safe_load(new2)["greenhouse"] == []


def test_add_is_idempotent_and_never_duplicates_across_ats():
    text = "greenhouse:\n  - acme\nlever: []\nashby: []\n"
    same, changed = add_board.add_to_registry(text, "greenhouse", "acme")
    assert not changed and same == text
    # Already registered under another ATS: one of them would be wrong.
    same, changed = add_board.add_to_registry(text, "lever", "acme")
    assert not changed


def test_main_adds_only_certain_slugs(tmp_path, capsys):
    reg = tmp_path / "boards.yaml"
    reg.write_text("greenhouse: []\nlever: []\nashby: []\n", encoding="utf-8")
    rc = add_board.main([
        "https://job-boards.greenhouse.io/acme/jobs/1",
        "https://www.initech.com/careers?gh_jid=2",
        "--add", "--registry", str(reg)])
    assert rc == 0
    data = yaml.safe_load(reg.read_text())
    assert data["greenhouse"] == ["acme"]          # the guess was NOT added
    assert "UNVERIFIED GUESS" in capsys.readouterr().out


def test_main_fails_when_any_url_is_unreadable(tmp_path):
    reg = tmp_path / "boards.yaml"
    reg.write_text("greenhouse: []\n", encoding="utf-8")
    assert add_board.main(["https://www.acme.com/careers", "--registry", str(reg)]) == 1
