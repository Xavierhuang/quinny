"""Audit the paired run, then report paired, task-clustered estimates."""
from __future__ import annotations
import argparse
import csv
import json
import random
import statistics
from pathlib import Path

from .paired_generate import (
    BUDGET, DRAFT_MAX, REVIEW_MAX, SEED, TASKS_DIR, digest, review_prompt, write_json,
)
from .run import extract_output
from .paired_grade import feedback, prepare
from quinny.contract import CriterionResult

ARMS = ("draft", "self", "quinny")
VARIANTS = (*ARMS, "guard", "selfguard")


def read(p):
    return json.loads(p.read_text())


def load_task(root, name, task, meta, parts):
    directory = root / name / task.name
    row = dict(model=name, task=task.name, category=meta["category"])
    scores = {}
    codes = {}
    for split in ("public", "hidden"):
        row[split + "_n"] = len(parts[split][1])
    for arm in ARMS:
        d = directory / arm
        usage = read(d / "usage.json")
        grade = read(d / "replay.json")
        original = read(d / "grade.json")
        assert grade["python_hash_seed"] == SEED
        assert original["fingerprint"] == grade["fingerprint"]
        source = (d / "impl.py").read_text()
        assert source == extract_output((d / "reply.txt").read_text(), "code-from-md")
        codes[arm] = source
        prompt = (d / "prompt.txt").read_text()
        assert usage["model"] == name
        assert digest(source) == grade["code_sha256"] == usage["code_sha256"]
        assert digest(prompt) == usage["prompt_sha256"]
        assert usage["budget"] == BUDGET and usage["seed"] == SEED
        assert usage["temperature"] == 0
        assert usage["total"] == usage["prior"] + usage["input"] + usage["output"] <= BUDGET
        assert usage["output"] <= usage["limit"] == min(
            DRAFT_MAX if arm == "draft" else REVIEW_MAX, BUDGET - usage["prior"] - usage["input"])
        if arm == "draft":
            assert usage["prior"] == 0 and (task / "prompt.md").read_text() == prompt
            draft = source
            # Audit the actual first-pass feedback used during generation.
            # Replays are for scoring only, never for changing saved prompts.
            public_rows = [CriterionResult(c, r["status"], r["detail"])
                           for c, r in zip(parts["public"][1], original["public"])]
            hint = feedback(public_rows)
            assert hint == original["feedback"]
        else:
            assert usage["prior"] == row["draft_tokens"]
            instruction = hint if arm == "quinny" else "Review the draft yourself using the requirements."
            assert prompt == review_prompt((task / "prompt.md").read_text(), draft, instruction)
        for key in ("input", "output", "limit", "stop"):
            row[arm + "_" + key] = usage[key]
        row[arm + "_tokens"] = usage["total"]
        scores[arm] = {}
        for split in ("public", "hidden"):
            assert [r["index"] for r in grade[split]] == [c.index for c in parts[split][1]]
            scores[arm][split] = {r["index"] for r in grade[split] if r["status"] == "PASS"}
            previous = {r["index"] for r in original[split] if r["status"] == "PASS"}
            row[arm + "_" + split + "_rescore_changes"] = len(previous ^ scores[arm][split])
        row[arm + "_errors"] = sum(r["status"] == "ERROR" for s in ("public", "hidden") for r in grade[s])
    row["identical_code"] = int(codes["self"] == codes["quinny"])
    row["identical_scores"] = int(scores["self"] == scores["quinny"])
    assert not row["identical_code"] or row["identical_scores"]
    row["self_edited"] = int(codes["self"] != codes["draft"])
    row["quinny_edited"] = int(codes["quinny"] != codes["draft"])
    for variant, candidate in [("guard", "quinny"), ("selfguard", "self")]:
        take = scores[candidate]["public"] > scores["draft"]["public"]
        scores[variant] = scores[candidate] if take else scores["draft"]
        row[variant + "_revised"] = int(take)
    for arm in VARIANTS:
        row[arm + "_public"] = len(scores[arm]["public"])
        row[arm + "_hidden"] = len(scores[arm]["hidden"])
        row[arm + "_all"] = row[arm + "_public"] + row[arm + "_hidden"]
        row[arm + "_solved"] = int(row[arm + "_all"] == len(meta["cases"]))
    row["hidden_change"] = row["quinny_hidden"] - row["self_hidden"]
    row["guard_change"] = row["guard_hidden"] - row["self_hidden"]
    return row


def interval(rows, change):
    # Sample entire tasks, retaining each pair and all cases within a task.
    rng = random.Random(SEED)
    pairs = [(r[change], r["hidden_n"]) for r in rows]
    draws = []
    for _ in range(20000):
        picked = rng.choices(pairs, k=len(pairs))
        draws.append(100 * sum(x for x, y in picked) / sum(y for x, y in picked))
    draws.sort()
    return [round(draws[i], 2) for i in (500, 19499)]


def summarize(rows):
    def count(k):
        return sum(r[k] for r in rows)
    s = {"tasks": len(rows), "public": count("public_n"), "hidden": count("hidden_n")}
    for col in ["identical_code", "identical_scores", "self_edited", "quinny_edited"]:
        s[col] = count(col)
    for arm in VARIANTS:
        s[arm] = {k: count(f"{arm}_{k}") for k in ("public", "hidden", "all", "solved")}
        if arm in ARMS:
            s[arm]["tokens"] = count(arm + "_tokens")
            s[arm]["mean_tokens"] = round(s[arm]["tokens"]/len(rows), 1)
            s[arm]["max_tokens"] = max(r[arm + "_tokens"] for r in rows)
            s[arm]["limits"] = sum(r[arm + "_stop"] == "limit" for r in rows)
        else:
            s[arm]["revised"] = count(arm + "_revised")
    for key in ("hidden_change", "guard_change"):
        s[key] = dict(points=round(100 * count(key)/s["hidden"], 2),
                      ci95=interval(rows, key),
                      wins=sum(r[key] > 0 for r in rows),
                      ties=sum(r[key] == 0 for r in rows),
                      losses=sum(r[key] < 0 for r in rows),
                      equal_task_points=round(100 * statistics.mean(
                          r[key]/r["hidden_n"] for r in rows), 2))
    return s


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("root", type=Path)
    p.add_argument("models", nargs="+")
    args = p.parse_args()
    root = args.root
    manifest = read(root / "split.json")
    assert len(manifest) == 40
    items = []
    for meta in manifest:
        task = TASKS_DIR / meta["task"]
        check, parts = prepare(task)
        assert meta == check
        ref = read(root / "reference" / task.name / "draft" / "replay.json")
        assert ref["python_hash_seed"] == SEED
        assert len(ref["public"]) + len(ref["hidden"]) == len(meta["cases"])
        assert all(r["status"] == "PASS" for split in ("public","hidden") for r in ref[split])
        items.append((task, meta, parts))
    all_rows, report = [], {}
    for model in args.models:
        rows = [load_task(root, model, *item) for item in items]
        result = summarize(rows)
        print(model, [result[a]["hidden"] for a in VARIANTS], result["hidden_change"],
              [result[a]["solved"] for a in VARIANTS], flush=True)
        all_rows.extend(rows)
        report[model] = result
    write_json(root / "summary.json", report)
    # Keep the three models for the same problem together when resampling.
    pooled = []
    for meta in manifest:
        group = [r for r in all_rows if r["task"] == meta["task"]]
        assert len(group) == len(args.models)
        pooled.append({k: sum(r[k] for r in group)
                       for k in ("hidden_change", "guard_change", "hidden_n")})
    combined = {
        "models": args.models,
        "task_pairs": len(all_rows),
        "total_hidden": sum(r["hidden_n"] for r in all_rows),
        "identical_code": sum(r["identical_code"] for r in all_rows),
        "unique_inference_tokens": sum(
            r["self_tokens"] + r["quinny_tokens"] - r["draft_tokens"] for r in all_rows),
        "hidden_change_ci95": interval(pooled, "hidden_change"),
    }
    for arm in ARMS:
        combined[arm] = {k: sum(r[f"{arm}_{k}"] for r in all_rows)
                         for k in ("tokens", "hidden", "solved", "public", "input", "output")}
    write_json(root / "pooled.json", combined)
    with (root / "tasks.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(all_rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(all_rows)


if __name__ == "__main__":
    main()
