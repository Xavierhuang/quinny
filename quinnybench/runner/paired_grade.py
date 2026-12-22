"""Score QuinnyBench submissions offline using Quinny in isolated macOS workers."""
from __future__ import annotations

import argparse
import ast
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import re
import shlex
import sys
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from quinny import contract
from quinny.graph import build_graph
from quinny.parser import parse_file
from .paired_generate import SEED, digest, write_json, TASKS_DIR


# A looping submission must not suppress results for all subsequent cases.
TIMEOUT_FIXTURE = """
import signal
import pytest

def timeout(signum, frame):
    raise TimeoutError("Test exceeded 0.5 seconds")

@pytest.fixture(autouse=True)
def case_timeout():
    previous = signal.signal(signal.SIGALRM, timeout)
    signal.setitimer(signal.ITIMER_REAL, 0.5)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
"""


def prepare(task):
    plan = parse_file(task / "contract.qn")
    build_graph(plan)
    suite = (task / "suite.py").read_text()
    funcs = [n for n in ast.parse(suite).body if isinstance(n, ast.FunctionDef)
             and n.name.startswith("test_")]
    # The checked-in tests use descriptive names. Adapt only their identifiers
    # to Quinny's numbering. Do not assume one prose line per test function.
    names = [f.name for f in funcs]
    assert len(names) == len(set(names)) and len(names) > 1
    ordered = sorted(names, key=lambda n: digest(f"{SEED}/{task.name}/{n}"))
    visible = set(ordered[:len(names) // 2])
    cases = []
    parts = {}
    for i, fn in enumerate(funcs, 1):
        cases.append(dict(index=i, name=fn.name,
                          split="public" if fn.name in visible else "hidden"))
    for group in ("public", "hidden"):
        lines = suite.splitlines(keepends=True)
        criteria = []
        for fn, case in zip(funcs, cases):
            if case["split"] != group:
                for i in range(fn.lineno - 1, fn.end_lineno):
                    lines[i] = "\n"
                continue
            i = case["index"]
            lines[fn.lineno - 1] = lines[fn.lineno - 1].replace(fn.name, f"test_c{i:02d}", 1)
            criteria.append(contract.Criterion(i, plan.name, "test", fn.name[5:].replace("_", " ")))
        parts[group] = ("".join(lines), criteria)
    hashes = {p: digest((task / p).read_text()) for p in ("contract.qn", "prompt.md", "suite.py")}
    return dict(task=task.name, category=json.loads((task / "meta.json").read_text())["category"],
                cases=cases, hashes=hashes), parts


def feedback(public):
    # Only feedback-split entries are accepted here. Never expose hidden scores.
    bad = [r for r in public if r.status != "PASS"]
    if not bad:
        return "Quinny's visible checks passed. Preserve the working behavior."
    lines = ["Quinny found these issues on visible checks:"]
    for r in bad:
        reason = re.sub(r"tmp\w+_quinny_contract_test", "suite", r.detail)
        reason = " ".join(reason.split())[:120]
        if r.status == "ERROR" and all(x.status == "ERROR" and x.detail == r.detail for x in bad):
            lines.append("Module could not run. " + reason)
            break
        lines.append("- " + r.criterion.text + (" | " + reason if reason else ""))
    return "\n".join(lines)[:560]


def grade_one(job):
    root, model, stage, task, meta, parts, replay = job
    folder = root / model / task.name / stage
    src = task / "reference" / "impl.py" if model == "reference" else folder / "impl.py"
    code = src.read_text()
    fingerprint = digest(json.dumps(meta, sort_keys=True) + TIMEOUT_FIXTURE + code)
    target = folder / ("replay.json" if replay else "grade.json")
    if replay:
        assert json.loads((folder / "grade.json").read_text())["fingerprint"] == fingerprint
    if target.exists() and json.loads(target.read_text())["fingerprint"] == fingerprint:
        return
    report = dict(fingerprint=fingerprint, code_sha256=digest(code), python_hash_seed=SEED)
    for split in ("public", "hidden"):
        suite, criteria = parts[split]
        with tempfile.TemporaryDirectory(prefix="qb_case_") as temp:
            impl = Path(temp)
            (impl / "impl.py").write_text(code)
            (impl / "conftest.py").write_text(TIMEOUT_FIXTURE)
            rows = contract.run_suite(impl, suite, criteria)
        for r in rows:
            if r.status == "ERROR" and any(s in r.detail for s in (
                "did not produce", "Operation not permitted", "sandbox_apply",
                "No module named 'pytest'", "runner exited with 4")):
                raise RuntimeError(f"{task.name} infrastructure error {r.detail}")
        if model == "reference" and any(r.status != "PASS" for r in rows):
            raise RuntimeError(f"Reference failed for {task.name}: {rows[:3]}")
        report[split] = [dict(index=r.criterion.index, status=r.status, detail=r.detail)
                         for r in rows]
        if split == "public":
            report["feedback"] = feedback(rows)
    folder.mkdir(parents=True, exist_ok=True)
    write_json(target, report)
    print(model, task.name, stage, "graded", flush=True)


def sandbox_runner(path):
    # Keep user data, unrelated temporary files and other submissions out of
    # scope. Give each pytest invocation only its own writable case and report.
    if sys.platform != "darwin" or not Path("/usr/bin/sandbox-exec").is_file():
        raise RuntimeError("Use an isolated macOS grader with sandbox-exec")
    profile = path / "worker.sb"
    profile.write_text("""(version 1)
(allow default)
(deny network*)
(deny file-read-data (subpath "/Users") (subpath "/Volumes")
    (subpath "/private/tmp") (subpath "/private/var/folders"))
(deny file-write*)
(deny process-exec)
(allow process-exec (literal (param "PYBIN")) (subpath (param "BASE")))
(allow file-read-data (subpath "/System") (subpath "/usr/lib")
    (subpath "/usr/share") (subpath "/private/etc") (subpath "/dev")
    (subpath "/opt/homebrew/Cellar") (subpath "/usr/local/Cellar")
    (subpath (param "BASE")) (subpath (param "VENV"))
    (subpath (param "CASE")) (subpath (param "REPORT")))
(allow file-write* (literal "/dev/null") (subpath (param "CASE")) (subpath (param "REPORT")))
""")
    shim = path / "isolated-python"
    py = Path(sys.executable)
    command = shlex.join(["/usr/bin/sandbox-exec", "-D", "PYBIN=" + str(py.resolve()),
                          "-D", "BASE=" + str(Path(sys.base_prefix).resolve()),
                          "-D", "VENV=" + str(Path(sys.prefix).resolve())])
    shim.write_text("""#!/bin/sh
set -eu
ulimit -t 6
ulimit -f 8192
test "$4" = "--junitxml"
exec /usr/bin/env -i PATH=/usr/bin:/bin LANG=en_US.UTF-8 HOME="$PWD" TMPDIR="$PWD" PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 PYTHONHASHSEED=""" + str(SEED) + " " + command +
        ' -D CASE="$PWD" -D REPORT="${5%/*}" -f ' + shlex.quote(str(profile)) +
        " " + shlex.quote(str(py)) + ' -P -s -B "$@"\n')
    shim.chmod(0o700)
    return str(shim)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("models", nargs="+")
    p.add_argument("--stage", choices=["draft", "review", "replay"], default="draft")
    p.add_argument("--workers", type=int, default=4)
    p.add_argument("--first", action="store_true")
    args = p.parse_args()
    tasks = sorted(t for t in TASKS_DIR.iterdir() if (t / "suite.py").is_file())
    data = [(t, *prepare(t)) for t in tasks]
    assert len(data) == 40
    manifest = [m for _, m, _ in data]
    file = args.out / "split.json"
    args.out.mkdir(exist_ok=True, parents=True)
    if file.exists():
        assert json.loads(file.read_text()) == manifest
    else:
        write_json(file, manifest)
    jobs = []
    for model in args.models:
        for task, meta, parts in data[:1] if args.first else data:
            stages = {"draft": ["draft"], "review": ["self", "quinny"],
                      "replay": ["draft", "self", "quinny"]}[args.stage]
            for stage in (["draft"] if model == "reference" else stages):
                jobs.append((args.out, model, stage, task, meta, parts, args.stage == "replay"))
    tempfile.tempdir = str(Path(tempfile.gettempdir()).resolve())
    with tempfile.TemporaryDirectory(prefix="qb_runner_") as work:
        runner = sandbox_runner(Path(work))
        with patch.object(contract, "sys", SimpleNamespace(executable=runner)):
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                list(pool.map(grade_one, jobs))


if __name__ == "__main__":
    main()
