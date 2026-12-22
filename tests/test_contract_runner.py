"""End-to-end acceptance checks using local runners and no model."""
import subprocess

import pytest

from quinny.contract import Criterion, _parse_tap, run_suite


def checks(count):
    return [Criterion(i, "Store", "test", f"check {i}") for i in range(1, count + 1)]


def test_pytest_results_come_from_the_runner_not_printed_text(tmp_path):
    results = run_suite(tmp_path, """
import pytest

@pytest.mark.parametrize("n", [0, 1])
def test_c01(n):
    assert n > 0

def test_c02():
    print("test_c02 PASSED")
    assert False, "failure despite output"

def test_c03():
    pass
""", checks(3))
    assert [r.status for r in results] == ["FAIL", "FAIL", "PASS"]
    assert "0 > 0" in results[0].detail
    assert "failure despite output" in results[1].detail
    assert not results[2].detail
    assert not list(tmp_path.glob("*_quinny_contract_test.py"))


def test_skipped_parameter_and_absent_test_both_block_the_gate(tmp_path):
    results = run_suite(tmp_path, """
import pytest

@pytest.mark.parametrize("n", [0, 1])
def test_c01(n):
    if not n:
        pytest.skip("unsupported case")
""", checks(2))
    assert [r.status for r in results] == ["MISSING", "MISSING"]
    assert "unsupported case" in results[0].detail
    assert "test_c02" in results[1].detail


def test_collection_error_reports_the_cause(tmp_path):
    result, = run_suite(tmp_path, "import missing_quinny_example_module", checks(1))
    assert result.status == "ERROR"
    assert "missing_quinny_example_module" in result.detail


def test_runner_crash_after_success_cannot_pass(tmp_path, monkeypatch):
    def crashed(cmd, **kwargs):
        return subprocess.CompletedProcess(cmd, -9, stdout="ok 1 - c01\n", stderr="")

    monkeypatch.setattr(subprocess, "run", crashed)
    result, = run_suite(tmp_path, "", checks(1), "js")
    assert result.status == "ERROR"
    assert "-9" in result.detail


def test_bad_pytest_output_cannot_pass(tmp_path):
    result, = run_suite(tmp_path, """
import os

def test_c01():
    print("test_c01 PASSED", flush=True)
    os._exit(0)
""", checks(1))
    assert result.status == "ERROR"
    assert "report" in result.detail.lower()


def test_teardown_error_overrides_pass(tmp_path):
    result, = run_suite(tmp_path, """
import pytest

@pytest.fixture
def resource():
    yield
    raise RuntimeError("cleanup failed")

def test_c01(resource):
    pass
""", checks(1))
    assert result.status == "ERROR"
    assert "cleanup failed" in result.detail


@pytest.mark.parametrize("lang", ["python", "js", "ts", "go", "swift"])
def test_runner_timeout_cleans_up(tmp_path, monkeypatch, lang):
    def timeout(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(subprocess, "run", timeout)
    monkeypatch.setattr("tempfile.tempdir", str(tmp_path))
    result, = run_suite(tmp_path, "", checks(1), lang)
    assert result.status == "ERROR"
    assert "timed out" in result.detail
    assert not list(tmp_path.iterdir())


def test_tap_respects_directives_and_keeps_failures():
    output = """TAP version 13
ok 1 - c01 # SKIP pending
not ok 2 - c02
ok 3 - c02
ok 4 - c03 # TODO
ok c04
not ok c05 - wrong result
"""
    assert _parse_tap(output) == {
        1: "MISSING", 2: "FAIL", 3: "MISSING", 4: "PASS", 5: "FAIL",
    }
