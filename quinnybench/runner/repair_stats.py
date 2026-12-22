"""Check every saved transition and token debit before comparing held-out scores."""
from __future__ import annotations

import argparse
import csv
import json
from itertools import groupby
from statistics import mean

from .paired_generate import BUDGET, SEED, digest, write_json
from .paired_grade import prepare, TIMEOUT_FIXTURE
from .paired_stats import interval
from .repair_eval import BASE, ROOT, ROUTES, TASKS_DIR, capped_prefix, read

SCORED = ("draft", "self", "old", "weak", "final", "capped")
STAGES = (*SCORED, "capped_weak", "one_repair")
COMPARISONS = {"weak_gain": ("old", "weak"), "gain": ("old", "final"),
               "handoff_gain": ("weak", "final"), "vs_self": ("self", "final"),
               "capped_gain": ("old", "capped"),
               "capped_weak_gain": ("old", "capped_weak")}


def check_grade(folder, file, meta, code):
    grading = read(folder / file)
    assert grading["python_hash_seed"] == SEED and grading["code_sha256"] == digest(code)
    assert grading["fingerprint"] == digest(json.dumps(meta, sort_keys=True) + TIMEOUT_FIXTURE + code)
    sets = {}
    for group in ("public", "hidden"):
        expected = [case["index"] for case in meta["cases"] if case["split"] == group]
        assert [v["index"] for v in grading[group]] == expected
        sets[group] = {r["index"] for r in grading[group] if r["status"] == "PASS"}
    return sets


def audit(model, meta):
    old = BASE / model / meta["task"]
    new = ROOT / model / meta["task"]
    info = read(new / "run.json")
    assert info["model"] == model and info["fallback"] == ROUTES[model]
    row = dict(model=model, task=meta["task"], category=meta["category"],
               public_n=sum(c["split"] == "public" for c in meta["cases"]),
               hidden_n=sum(c["split"] == "hidden" for c in meta["cases"]))
    code, scores = {}, {}
    for arm in SCORED:
        previous = arm in ("draft", "self", "old")
        folder = old / ("quinny" if arm == "old" else arm) if previous else new / arm
        code[arm] = (folder / "impl.py").read_text()
        s = check_grade(folder, "replay.json" if previous else "grade.json", meta, code[arm])
        scores[arm] = s
        for split in ("public", "hidden"):
            row[f"{arm}_{split}"] = len(s[split])
        row[f"{arm}_solved"] = int(len(s["public"] | s["hidden"]) == len(meta["cases"]))
        if previous:
            rec = read(folder / "usage.json")
            assert rec["code_sha256"] == digest(code[arm])
            assert rec["total"] == rec["prior"] + rec["input"] + rec["output"] <= BUDGET
            row[arm + "_tokens"] = rec["total"]
        elif arm == "capped":
            prefix, tokens = capped_prefix(code["draft"], info, row["old_tokens"])
            assert code[arm] == prefix and tokens <= row["old_tokens"]
            row["capped_tokens"] = tokens
        else:
            assert info[f"{arm}_hash"] == digest(code[arm])
        for other in code:
            if code[arm] == code[other]:
                assert scores[arm] == scores[other], (model, meta["task"], arm, other)
    assert info["draft_hash"] == digest(code["draft"])
    assert info["draft_tokens"] == row["draft_tokens"]
    best = scores["draft"]["public"]
    src = code["draft"]
    spent = info["draft_tokens"]
    row.update(primary_calls=0, local_accepted=0, primary_accepted=0, handoffs=0,
               fallback_accepted=0, fallback_tokens=0, limit_hits=0, stop=info["stop"])
    stalled = 0
    for step in info["steps"]:
        assert best == set(step["before"])
        after = set(step["after"])
        assert step["accepted"] == (after > best)
        cost = step["input_tokens"] + step["output_tokens"]
        assert 0 <= step["output_tokens"] <= step["limit"]
        assert spent + step["input_tokens"] + step["limit"] <= BUDGET
        spent += cost
        stage = step["stage"]
        assert not row["handoffs"]
        if stage == "local":
            assert cost == 0
        else:
            row["limit_hits"] += int(step["output_tokens"] == step["limit"])
            if stage == "fallback":
                assert stalled >= 2 and step["model"] == ROUTES[model]
                assert src == code["weak"] and best == scores["weak"]["public"]
                row["handoffs"] = 1
                row["fallback_tokens"] = cost
                call = 1
            else:
                assert stage == "primary" and step["model"] == model
                row["primary_calls"] += 1
                call = row["primary_calls"]
            cached = read(new / f"{step['model']}-call{call}.json")
            assert (cached["input"], cached["used"], cached["limit"], cached["reply"]) == (
                step["input_tokens"], step["output_tokens"], step["limit"], step["reply"])
        if step["accepted"]:
            src = step["candidate"]
            best = after
            row[stage + "_accepted"] += 1
            stalled = 0
        elif stage == "primary":
            stalled += 1
    assert len(list(new.glob("*-call*.json"))) == row["primary_calls"] + row["handoffs"]
    assert row["primary_calls"] <= 3
    assert info["spent"] == spent <= BUDGET
    assert src == code["final"] and best == scores["final"]["public"]
    assert len(best) == info["passed"] and info["total"] == row["public_n"]
    assert row["handoffs"] or code["weak"] == code["final"]
    row["weak_tokens"] = spent - row["fallback_tokens"]
    row["final_tokens"] = spent
    # Two controls at once: no larger model, and no more tokens than the
    # previous version spent on the individual draft. Only reuse identical code.
    primary = [s for s in info["steps"] if s["stage"] != "fallback"]
    attempts = [i for i, step in enumerate(primary) if step["stage"] == "primary"]
    single = primary[:attempts[1]] if len(attempts) > 1 else primary
    for label, steps in [("capped_weak", primary), ("one_repair", single)]:
        prefix, tokens = capped_prefix(code["draft"], dict(info, steps=steps), row["old_tokens"])
        match = next((k for k in ("weak", "capped", "draft") if code[k] == prefix), None)
        if match is None:
            raise ValueError(f"Grade a new prefix for {model}/{meta['task']}/{label}")
        assert tokens <= min(row["old_tokens"], row["weak_tokens"])
        row[label + "_tokens"] = tokens
        for metric in ("public", "hidden", "solved"):
            row[label + "_" + metric] = row[match + "_" + metric]
    row["later_primary_accepted"] = sum(primary[i]["accepted"] for i in attempts[1:])
    row["weak_changed"] = int(code["weak"] != code["draft"])
    row["final_changed"] = int(code["final"] != code["draft"])
    for name, (a, b) in COMPARISONS.items():
        row[name] = row[b + "_hidden"] - row[a + "_hidden"]
    return row


def summarize(rows):
    def total(field):
        return sum(r[field] for r in rows)
    out = {k: total(k) for k in ("public_n", "hidden_n", "local_accepted", "primary_calls",
                                 "primary_accepted", "handoffs", "fallback_accepted",
                                 "fallback_tokens", "weak_changed", "final_changed", "limit_hits",
                                 "later_primary_accepted")}
    out["pairs"] = len(rows)
    for arm in STAGES:
        stats = {k: total(arm + "_" + k) for k in ("public", "hidden", "solved", "tokens")}
        stats["max_tokens"] = max(r[arm + "_tokens"] for r in rows)
        stats["mean_tokens"] = round(stats["tokens"] / len(rows), 1)
        stats["rate"] = round(100 * stats["hidden"] / out["hidden_n"], 2)
        out[arm] = stats
    clusters = []
    for _, cases in groupby(sorted(rows, key=lambda r: r["task"]), key=lambda r: r["task"]):
        same = list(cases)
        clusters.append({key: sum(r[key] for r in same) for key in [*COMPARISONS, "hidden_n"]})
    assert len(clusters) == 40
    for change in COMPARISONS:
        out[change] = dict(points=round(100 * total(change) / out["hidden_n"], 2),
                           ci95=interval(clusters, change),
                           wins=sum(r[change] > 0 for r in rows),
                           ties=sum(r[change] == 0 for r in rows),
                           losses=sum(r[change] < 0 for r in rows),
                           equal_task_points=round(100 * mean(r[change] / r["hidden_n"]
                                                              for r in rows), 2))
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--models", nargs="+", choices=list(ROUTES), default=list(ROUTES))
    args = p.parse_args()
    manifest = read(BASE / "split.json")
    config = read(ROOT / "run.json")
    assert digest((BASE / "split.json").read_text()) == config["split_hash"]
    assert config["routes"] == ROUTES and config["token_ceiling"] == BUDGET
    assert len({meta["task"] for meta in manifest}) == len(manifest) == 40
    for meta in manifest:
        assert prepare(TASKS_DIR / meta["task"])[0] == meta
    rows = []
    report = {}
    for model in args.models:
        group = [audit(model, meta) for meta in manifest]
        rows.extend(group)
        report[model] = summarize(group)
    report["pooled"] = summarize(rows)
    for name, d in report.items():
        print(name, [(k, d[k]["hidden"], d[k]["solved"], d[k]["mean_tokens"]) for k in STAGES],
              d["gain"], d["handoffs"], d["fallback_accepted"])
    write_json(ROOT / "summary.json", report)
    with (ROOT / "tasks.csv").open("w", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(rows[0]), lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)


if __name__ == "__main__":
    main()
