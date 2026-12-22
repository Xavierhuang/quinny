"""The documented offline workflow as a user or CI runner would invoke it."""
import json
import os
from pathlib import Path
import re
import subprocess
import sys

import pytest

from quinny import build_graph, parse


ROOT = Path(__file__).resolve().parents[1]
DEMO = ROOT / "examples" / "todo"


def verify(*args):
    env = {k: v for k, v in os.environ.items() if not k.startswith("ANTHROPIC_")}
    return subprocess.run(
        [sys.executable, "-m", "quinny.cli", "verify", *args],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=30,
    )


@pytest.mark.parametrize("doc", ["README.md", "docs/getting-started.md"])
def test_documented_todo_plan_is_valid(doc):
    text = (ROOT / doc).read_text()
    plan = re.search(r"^project TodoService\n.*?(?=^```)", text, re.M | re.S)
    assert plan
    build_graph(parse(plan.group()))
    if doc == "README.md":
        assert plan.group().strip() == (DEMO / "todo.qn").read_text().strip()


@pytest.mark.parametrize(("impl", "code", "passed"), [("correct", 0, 3), ("broken", 1, 2)])
def test_offline_example(impl, code, passed):
    result = verify(DEMO / "todo.qn", DEMO / impl, "--suite", DEMO / "suite.py", "--json")
    assert result.returncode == code, result.stderr
    data = json.loads(result.stdout)
    assert data["ok"] is (code == 0)
    assert data["passed"] == passed and data["total"] == 3
    last = data["criteria"][-1]
    assert last["node"] == "AddTodo" and last["index"] == 3
    if code:
        assert last["status"] == "FAIL" and "assert" in last["detail"]
    else:
        assert last["status"] == "PASS"


def test_advisory_failure_does_not_block_test(tmp_path):
    plan = tmp_path / "spec.qn"
    plan.write_text("project P\ntask T\n    goal\n        Verify.\n"
                    "    success\n        Advisory.\n    test\n        Required.\n")
    suite = tmp_path / "suite.py"
    suite.write_text("def test_c01(): assert False\ndef test_c02(): pass\n")
    result = verify(plan, tmp_path, "--suite", suite, "--json")
    assert result.returncode == 0
    report = json.loads(result.stdout)
    assert report["passed"] == report["total"] == 1
    assert [r["status"] for r in report["criteria"]] == ["FAIL", "PASS"]


def test_missing_test_explained_in_terminal(tmp_path):
    suite = tmp_path / "suite.py"
    suite.write_text("def test_c01(): pass\n")
    result = verify(DEMO / "todo.qn", tmp_path, "--suite", suite)
    assert result.returncode == 1
    assert "MISSING" in result.stdout and "test_c02" in result.stdout
    assert "1/3" in result.stdout


@pytest.mark.parametrize("plan", [
    "project P\ntask T\n    goal\n        Describe.\n",
    "project P\ntask T\n    goal\n        X\n    success\n        Advisory only.\n",
    "project P\ntask T\n    goal\n        X\n    depends\n        Absent\n    test\n        X\n",
    "not a plan",
    "{}",
    '{"project":"P","declarations":[{"kind":"task","name":"A","goal":"G","test":"oops"}]}',
    '{"project":"P","declarations":[null]}',
    '{"project":"P","declarations":null}',
])
def test_unusable_plan_errors_before_running_suite(tmp_path, plan):
    spec = tmp_path / "spec.qn"
    spec.write_text(plan)
    suite = tmp_path / "suite.py"
    suite.write_text("open('ran', 'w').close()\ndef test_c01(): pass\n")
    result = verify(spec, tmp_path, "--suite", suite, "--json")
    assert result.returncode == 2
    report = json.loads(result.stdout)
    assert report["ok"] is False and report["error"]
    assert not (tmp_path / "ran").exists()


def test_json_report_preserves_unicode_and_markup(tmp_path):
    plan = tmp_path / "spec.qn"
    plan.write_text("project P\ntask T\n    goal\n        X\n    test\n        验证 [bold] 文本\n")
    suite = tmp_path / "suite.py"
    suite.write_text('def test_c01(): assert False, "[/bold] 没有通过"\n')
    result = verify(plan, tmp_path, "--suite", suite, "--json")
    assert result.returncode == 1
    row, = json.loads(result.stdout)["criteria"]
    assert row["text"] == "验证 [bold] 文本"
    assert "[/bold] 没有通过" in row["detail"]


def test_version_matches_project(capsys):
    from quinny.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["--version"])
    assert exc.value.code == 0
    version = re.search(r'^version = "([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M)
    assert capsys.readouterr().out.strip() == f"quinny {version[1]}"


def test_replaying_an_emitted_suite_never_calls_the_model(tmp_path, monkeypatch, capsys):
    from quinny.cli import main
    from quinny import contract

    calls = []

    def generate(*args):
        calls.append(args)
        return (DEMO / "suite.py").read_text()

    monkeypatch.setattr(contract, "build_suite", generate)
    suite = tmp_path / "saved.py"
    command = ["verify", str(DEMO / "todo.qn"), str(DEMO / "correct"), "--json"]
    assert main([*command, "--emit", str(suite)]) == 0
    generated = json.loads(capsys.readouterr().out)
    assert main([*command, "--suite", str(suite)]) == 0
    assert json.loads(capsys.readouterr().out) == generated
    assert len(calls) == 1


def test_conflicting_flags_are_rejected():
    result = verify("a.qn", ".", "--suite", "read.py", "--emit", "write.py")
    assert result.returncode == 2
    assert "--suite" in result.stderr and "--emit" in result.stderr
