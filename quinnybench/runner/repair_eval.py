"""Replay the 40-task paired drafts with budgeted repair. Grade only after selection."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch

from quinny import contract
from quinny.local_model import LocalModel
from quinny.repair import repair_python
from .paired_generate import BUDGET, SEED, TASKS_DIR, digest, write_json
from .paired_grade import TIMEOUT_FIXTURE, grade_one, prepare, sandbox_runner

BASE = TASKS_DIR.parent / "results" / "paired-20261221"
ROOT = TASKS_DIR.parent / "results" / "repair-20261221"
ROUTES = {"qwen2.5": "qwen2.5-coder", "qwen3": "qwen2.5-coder",
          "qwen2.5-coder": "deepseek-coder"}
PORTS = {"qwen2.5": 18759, "qwen2.5-coder": 18760, "qwen3": 18761,
         "deepseek-coder": 18762}


def read(path):
    return json.loads(path.read_text())


def capped_prefix(source, info, cap):
    """Keep only complete steps from a trace, charging even rejected attempts."""
    spent = info["draft_tokens"]
    if spent > cap:
        raise ValueError("The draft exceeds the replay budget")
    for step in info["steps"]:
        if spent + step["input_tokens"] > cap:
            break
        spent += step["input_tokens"] + step["output_tokens"]
        if spent > cap:
            # Stop the recorded stream at the cap and discard its partial reply.
            return source, cap
        if step["accepted"]:
            source = step["candidate"]
    return source, spent


def freeze_prefix(model, task):
    old = BASE / model / task.name
    folder = ROOT / model / task.name
    draft = (old / "draft" / "impl.py").read_text()
    cap = read(old / "quinny" / "usage.json")["total"]
    source, _ = capped_prefix(draft, read(folder / "run.json"), cap)
    target = folder / "capped" / "impl.py"
    target.parent.mkdir(exist_ok=True)
    if target.exists():
        if target.read_text() != source:
            raise ValueError(f"Changed replay for {target}")
        return
    target.write_text(source)


class HandoffPending(Exception):
    """Finish the primary batch before loading the larger model."""


class Staged:
    """Cache rendered token IDs when only one server fits in memory."""
    def __init__(self, name, model, folder, *, deferred=False):
        self.name = name
        self.model = model
        self.folder = folder
        self.deferred = deferred

    def encode(self, prompt):
        if self.deferred:
            raise HandoffPending
        path = self.folder / f"{self.name}-{digest(prompt)}.ids.json"
        if path.exists():
            return read(path)
        if not self.model:
            raise RuntimeError(f"Missing primary token record: {path}")
        ids = self.model.encode(prompt)
        write_json(path, ids)
        return ids

    def complete(self, ids, limit):
        if not self.model:
            raise RuntimeError("Missing recorded primary reply")
        return self.model.complete(ids, limit)


class Recorded:
    """Allow interrupted runs to reuse the exact prior call at each turn."""
    def __init__(self, model, folder):
        self.model = model
        self.name = model.name
        self.filename = folder / self.name
        self.calls = 0

    def encode(self, prompt):
        return self.model.encode(prompt)

    def complete(self, ids, limit):
        self.calls += 1
        path = self.filename.with_name(f"{self.name}-call{self.calls}.json")
        key = digest(json.dumps([ids, limit, self.name, SEED]))
        if path.exists():
            prior = read(path)
            if prior["key"] != key:
                raise ValueError(f"Configuration changed. Use a new run directory: {path}")
            return prior["reply"], prior["used"]
        reply, used = self.model.complete(ids, limit)
        write_json(path, {"key": key, "input": len(ids), "limit": limit, "reply": reply, "used": used})
        return reply, used


def check_public(code, public):
    suite, criteria = public
    with tempfile.TemporaryDirectory(prefix="qbr_") as tmp:
        impl = Path(tmp)
        (impl / "impl.py").write_text(code)
        (impl / "conftest.py").write_text(TIMEOUT_FIXTURE)
        rows = contract.run_suite(impl, suite, criteria)
    for row in rows:
        if row.status == "ERROR" and any(s in row.detail for s in (
            "did not produce", "Operation not permitted", "sandbox_apply",
            "No module named 'pytest'", "runner exited with 4")):
            raise RuntimeError(f"Runner error: {row.detail}")
    return rows


def repair_task(primary, backup, task, public):
    initial = BASE / primary.name / task.name / "draft"
    out = ROOT / primary.name / task.name
    out.mkdir(parents=True, exist_ok=True)
    if (out / "run.json").exists():
        return
    draft = (initial / "impl.py").read_text()
    spec = (task / "prompt.md").read_text()
    usage = read(initial / "usage.json")
    assert usage["code_sha256"] == digest(draft) and usage["prompt_sha256"] == digest(spec)
    assert usage["total"] == usage["input"] + usage["output"] and usage["budget"] == BUDGET
    traces = []

    def record(step, prompt, reply, candidate):
        traces.append(dict(**asdict(step), prompt=prompt, reply=reply, candidate=candidate))

    outcome = repair_python(spec, draft, lambda code: check_public(code, public),
                            Recorded(primary, out), fallback=Recorded(backup, out),
                            budget=BUDGET, spent=usage["total"], rounds=3, trace=record)
    info = {"model": primary.name, "fallback": backup.name, "draft_tokens": usage["total"],
            "draft_hash": digest(draft), "spent": outcome.spent, "stop": outcome.stop,
            "passed": outcome.passed, "total": outcome.total, "steps": traces}
    for key, src in [("weak", outcome.weak_source), ("final", outcome.source)]:
        (out / key).mkdir(exist_ok=True)
        (out / key / "impl.py").write_text(src)
        info[key + "_hash"] = digest(src)
    write_json(out / "run.json", info)
    print(primary.name, task.name, outcome.stop, outcome.spent, flush=True)


def run_staged(name, phase, server, task, public):
    folder = ROOT / name / task.name
    primary = Staged(name, server if phase == "primary" else None, folder)
    fallback = (Staged(ROUTES[name], None, folder, deferred=True)
                if phase == "primary" else server)
    try:
        repair_task(primary, fallback, task, public)
    except HandoffPending:
        print(name, task.name, "awaiting handoff", flush=True)


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("phase", choices=["repair", "primary", "fallback", "score"])
    p.add_argument("models", nargs="+", choices=list(ROUTES))
    p.add_argument("--workers", type=int, default=6)
    args = p.parse_args()
    manifest = read(BASE / "split.json")
    assert len(manifest) == 40
    data = []
    for meta in manifest:
        task = TASKS_DIR / meta["task"]
        checked, parts = prepare(task)
        if checked != meta:
            raise RuntimeError(f"Task drift in {task}")
        data.append((task, meta, parts))
    ROOT.mkdir(parents=True, exist_ok=True)
    if args.phase == "score":
        for name in args.models:
            for task, _, _ in data:
                freeze_prefix(name, task)
    tempfile.tempdir = str(Path(tempfile.gettempdir()).resolve())
    with tempfile.TemporaryDirectory(prefix="qbr_runner_") as work:
        runner = sandbox_runner(Path(work))
        with patch.object(contract, "sys", SimpleNamespace(executable=runner)):
            with ThreadPoolExecutor(max_workers=args.workers) as pool:
                for name in args.models:
                    if args.phase == "repair":
                        primary = LocalModel(PORTS[name], name=name, seed=SEED)
                        fallback = LocalModel(PORTS[ROUTES[name]], name=ROUTES[name], seed=SEED)
                        jobs = [pool.submit(repair_task, primary, fallback, task, parts["public"])
                                for task, _, parts in data]
                        for job in jobs:
                            job.result()
                    elif args.phase in ("primary", "fallback"):
                        active = name if args.phase == "primary" else ROUTES[name]
                        server = LocalModel(PORTS[active], name=active, seed=SEED)
                        jobs = [pool.submit(run_staged, name, args.phase, server, task, parts["public"])
                                for task, _, parts in data]
                        for job in jobs:
                            job.result()
                    else:
                        jobs = [(ROOT, name, stage, task, meta, parts, False)
                                for task, meta, parts in data for stage in ("weak", "final", "capped")]
                        list(pool.map(grade_one, jobs))


if __name__ == "__main__":
    main()
