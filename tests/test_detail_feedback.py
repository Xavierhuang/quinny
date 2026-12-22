"""The repair loop needs expected and actual values for each failed criterion."""
from quinny.contract import Criterion, CriterionResult, run_suite


def test_detail_extracts_expected_vs_got(tmp_path):
    criteria = [Criterion(i, "N", "test", "x") for i in (1, 5, 8)]
    results = run_suite(tmp_path, """
def test_c01():
    pass

def test_c05():
    got = "#ERR!"
    assert got == "#DIV/0!"

def test_c08():
    got = [34, 34, 32]
    assert got == [34, 33, 33]
""", criteria)
    first, fifth, eighth = results
    assert first.status == "PASS" and first.detail == ""
    assert "'#ERR!' == '#DIV/0!'" in fifth.detail
    assert "[34, 34, 32] == [34, 33, 33]" in eighth.detail


def test_no_detail_for_passing_run(tmp_path):
    result, = run_suite(tmp_path, "def test_c01(): pass", [Criterion(1, "N", "test", "x")])
    assert result.status == "PASS" and result.detail == ""


def test_criterion_result_detail_defaults_empty():
    # Old call sites that don't pass detail still work.
    r = CriterionResult(Criterion(1, "N", "test", "x"), "PASS")
    assert r.detail == ""
