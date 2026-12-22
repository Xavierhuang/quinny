"""Local, paired two-call experiment. This module never executes generated code."""
from __future__ import annotations

import argparse
import concurrent.futures
import hashlib
import json
import time
import urllib.request
from pathlib import Path

from .run import TASKS_DIR, build_prompt, extract_output

SEED = 20261221
BUDGET = 4096
DRAFT_MAX = 896
REVIEW_MAX = 1408
VERSION = 1


def digest(s):
    return hashlib.sha256(s.encode()).hexdigest()


def write_json(path, data):
    tmp = path.with_suffix(".partial")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    tmp.replace(path)


def review_prompt(spec, draft, feedback):
    return (
        f"{spec.rstrip()}\n\nHere is a first attempt at impl.py:\n"
        f"```python\n{draft.rstrip()}\n```\n\n"
        "Review the code for correctness against the original requirements. "
        "Check edge cases, return types and exceptions. Preserve correct behavior.\n"
        + feedback +
        "\nReturn the complete corrected impl.py in a single fenced Python code block. "
        "If the code is already correct, return it unchanged. No explanations."
    )


class LocalModel:
    def __init__(self, port, name):
        self.url = f"http://127.0.0.1:{port}/"
        self.name = name
        self.http = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with self.http.open(self.url + "v1/models", timeout=10) as response:
            names = [m["id"] for m in json.load(response)["data"]]
        if name not in names:
            raise RuntimeError(f"Expected {name}, got {names}")

    def post(self, endpoint, **payload):
        req = urllib.request.Request(
            self.url + endpoint, data=json.dumps(payload).encode(),
            headers={"Content-Type": "application/json"})
        with self.http.open(req, timeout=360) as response:
            return json.load(response)

    def complete(self, path, prompt, spent=0):
        slot = path.name
        path.mkdir(parents=True, exist_ok=True)
        meta = path / "usage.json"
        if meta.exists():
            rec = json.loads(meta.read_text())
            assert rec["prompt_sha256"] == digest(prompt)
            assert rec["model"] == self.name and rec["version"] == VERSION
            assert rec["prior"] == spent and rec["budget"] == BUDGET
            assert digest((path / "impl.py").read_text()) == rec["code_sha256"]
            return rec
        chat = self.post("apply-template", messages=[{"role": "user", "content": prompt}],
                         chat_template_kwargs={"enable_thinking": False})["prompt"]
        ids = self.post("tokenize", content=chat, add_special=True, parse_special=True)["tokens"]
        limit = min(DRAFT_MAX if slot == "draft" else REVIEW_MAX, BUDGET - spent - len(ids))
        if limit < 1:
            raise ValueError(f"No tokens left for {path}")
        start = time.monotonic()
        data = self.post("completion", prompt=ids, temperature=0.0, seed=SEED,
                         n_predict=limit, cache_prompt=False, stream=False)
        output = data["content"]
        used = data["tokens_predicted"]
        if len(ids) != data["tokens_evaluated"] or not 0 <= used <= limit:
            raise ValueError(f"Token accounting mismatch for {path}")
        code = extract_output(output, "code-from-md")
        rec = dict(model=self.name, version=VERSION, seed=SEED, temperature=0.0,
                   prompt_sha256=digest(prompt), code_sha256=digest(code), prior=spent,
                   budget=BUDGET, input=len(ids), output=used, limit=limit,
                   total=spent + len(ids) + used, stop=data["stop_type"],
                   seconds=round(time.monotonic() - start, 3))
        (path / "prompt.txt").write_text(prompt)
        (path / "reply.txt").write_text(output)
        (path / "impl.py").write_text(code)
        write_json(meta, rec)
        print(self.name, path.parent.name, slot, rec["total"], rec["stop"], flush=True)
        return rec


def run_one(client, task, out, phase):
    prompt = build_prompt("code-from-md", task)
    draft = out / "draft"
    usage = client.complete(draft, prompt)
    if phase == "draft":
        return
    source = (draft / "impl.py").read_text()
    feedback = json.loads((draft / "grade.json").read_text())["feedback"]
    arms = [("self", "Review the draft yourself using the requirements."),
            ("quinny", feedback)]
    if int(digest(task.name + client.name), 16) % 2:
        arms.reverse()
    for name, hint in arms:
        client.complete(out / name, review_prompt(prompt, source, hint), usage["total"])


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("out", type=Path)
    p.add_argument("name")
    p.add_argument("port", type=int)
    p.add_argument("phase", choices=["draft", "review"])
    p.add_argument("--workers", type=int, default=6)
    args = p.parse_args()
    client = LocalModel(args.port, args.name)
    tasks = sorted(t for t in TASKS_DIR.iterdir() if (t / "prompt.md").is_file())
    assert len(tasks) == 40
    with concurrent.futures.ThreadPoolExecutor(max_workers=args.workers) as pool:
        jobs = [pool.submit(run_one, client, t, args.out / args.name / t.name, args.phase)
                for t in tasks]
        for job in concurrent.futures.as_completed(jobs):
            job.result()


if __name__ == "__main__":
    main()
