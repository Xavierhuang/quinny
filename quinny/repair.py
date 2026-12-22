"""Budgeted Python repairs guided only by a supplied acceptance suite."""
from __future__ import annotations

import ast
import re
import sys
import textwrap
from dataclasses import dataclass
from typing import Callable, Protocol

from quinny.contract import CriterionResult


class Model(Protocol):
    name: str

    def encode(self, prompt: str) -> list[int]: ...
    def complete(self, ids: list[int], limit: int) -> tuple[str, int]: ...


@dataclass
class Step:
    stage: str
    model: str
    target: str
    before: list[int]
    after: list[int]
    accepted: bool
    reason: str
    input_tokens: int = 0
    output_tokens: int = 0
    limit: int = 0


@dataclass
class Repair:
    source: str
    weak_source: str
    spent: int
    steps: list[Step]
    passed: int
    total: int
    stop: str


_FUNCTIONS = (ast.FunctionDef, ast.AsyncFunctionDef)
_CODE = re.compile(r"^```(?:python|py)?[ \t]*\n(.*?)^```", re.M | re.S | re.I)


def _tree(source):
    try:
        return ast.parse(source)
    except (ValueError, SyntaxError, RecursionError):
        return None


def _add_imports(source, imports):
    tree = _tree(source)
    if not tree or not imports:
        return source
    present = {ast.unparse(n) for n in tree.body if isinstance(n, (ast.Import, ast.ImportFrom))}
    fresh = [line for line in dict.fromkeys(imports) if line not in present]
    if not fresh:
        return source
    lines = source.splitlines(keepends=True)
    anchor = tree.body[0].lineno - 1 if tree.body else 0
    if tree.body and getattr(tree.body[0], "decorator_list", None):
        anchor = tree.body[0].decorator_list[0].lineno - 1
    for i, node in enumerate(tree.body):
        if (i == 0 and ast.get_docstring(tree) is not None) or (
                isinstance(node, ast.ImportFrom) and node.module == "__future__"):
            anchor = node.end_lineno
        else:
            break
    lines[anchor:anchor] = [line + "\n" for line in fresh]
    return "".join(lines)


def _import_fix(source, failures):
    tree = _tree(source)
    if not tree:
        return source
    refs = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Load)}
    missing = {m[1] for r in failures
               if (m := re.search(r"NameError: name '([a-zA-Z_]\w*)' is not defined", r.detail))}
    names = refs & missing & sys.stdlib_module_names
    return _add_imports(source, [f"import {n}" for n in sorted(names) if not n.startswith("_")])


def _target(source, failures):
    """Rank functions and methods by symbol mentions in failed checks."""
    tree = _tree(source)
    if not tree:
        return None, ""
    text = " ".join(r.criterion.text + " " + r.detail for r in failures).lower()
    names = set(re.findall(r"[a-z0-9]+", text))
    candidates = []
    for item in tree.body:
        owner = item.name if isinstance(item, ast.ClassDef) else ""
        for node in (item.body if owner else [item]):
            if isinstance(node, _FUNCTIONS):
                overlap = len(names.intersection(node.name.lower().split("_")))
                score = (node.name.lower() in text.split(), overlap, not node.name.startswith("_"))
                candidates.append((score, node, owner))
    if not candidates:
        return None, ""
    _, node, owner = max(candidates, key=lambda x: x[0])
    return node, owner


def _patch(source, reply, node, owner):
    """Splice just the named definition, leaving unrelated edits out."""
    match = _CODE.search(reply)
    body = textwrap.dedent(match[1] if match else reply).strip() + "\n"
    tree = _tree(body)
    if not tree:
        return None
    if node is None:
        # Recovery for drafts with no parseable function boundary.
        if not any(isinstance(n, (*_FUNCTIONS, ast.ClassDef)) for n in tree.body):
            return None
        return body
    imports, definitions = [], []
    for item in tree.body:
        if isinstance(item, ast.Import) and all(
                n.name.split(".")[0] in sys.stdlib_module_names for n in item.names):
            imports.append(ast.unparse(item))
        if isinstance(item, ast.ImportFrom) and not item.level and item.module and (
                item.module.split(".")[0] in sys.stdlib_module_names):
            imports.append(ast.unparse(item))
        if isinstance(item, ast.ClassDef) and item.name == owner:
            definitions.extend(item.body)
        else:
            definitions.append(item)
    hits = [n for n in definitions if type(n) is type(node) and n.name == node.name]
    if len(hits) != 1:
        return None
    new = hits[0]
    chunk = textwrap.dedent("".join(body.splitlines(True)[new.lineno-1:new.end_lineno]))
    lines = source.splitlines(True)
    start = node.lineno - 1
    indent = lines[start][:node.col_offset]
    lines[start:node.end_lineno] = [textwrap.indent(chunk.rstrip() + "\n", indent)]
    changed = _add_imports("".join(lines), imports)
    return changed if _tree(changed) else None


def _prompt(spec, source, failures, node, owner, retry, compact):
    # Reconstruct the target first. On a stalled attempt show the faulty code.
    spec = re.split(r"(?im)^respond with ", spec)[0].strip()
    if compact:
        spec = spec.split("## Reference cases")[0][:1100]
    evidence = []
    for r in failures:
        reason = re.sub(r"tmp\w+_quinny_contract_test", "suite", r.detail)
        reason = " ".join(reason.split())[:125]
        evidence.append(f"- {r.criterion.text} ({reason})")
    errors = "\n".join(evidence)[:300 if compact else 600]
    target = "the Python module"
    context = ""
    if node is not None:
        target = f"the function {node.name}({ast.unparse(node.args)})"
        if owner:
            target = f"the method {owner}.{node.name}({ast.unparse(node.args)})"
            attrs = sorted({n.attr for n in ast.walk(ast.parse(source)) if isinstance(n, ast.Attribute)
                            and isinstance(n.value, ast.Name) and n.value.id == "self"})
            context = "Existing instance fields and methods: " + ", ".join(attrs)[:220] + "\n"
        if retry:
            lines = source.splitlines()
            old = "\n".join(lines[node.lineno-1:node.end_lineno])[:350 if compact else 1050]
            context += f"Faulty version to correct:\n{old}\n"
    action = "Fix the faulty implementation" if retry else "Implement a fresh solution"
    return (f"{action} for {target}.\n{spec}\n\n{context}"
            f"Failed checks to fix:\n{errors}\n\n"
            f"Return only {target} and needed standard library imports in one Python code block. "
            "Keep the public API and handle all inputs. No examples or tests.")


def _request(model, spec, source, failures, node, owner, retry, remaining, reserve):
    for compact in (False, True):
        prompt = _prompt(spec, source, failures, node, owner, retry, compact)
        ids = model.encode(prompt)
        limit = min(896, remaining - reserve - len(ids))
        if limit >= 64 and (compact or limit >= 256):
            return prompt, ids, limit
    return None


def repair_python(spec: str, source: str, check: Callable[[str], list[CriterionResult]],
                  model: Model, *, fallback: Model | None = None, budget: int = 4096,
                  spent: int = 0, rounds: int = 3, trace=None) -> Repair:
    """Keep only strict improvements. Every generated attempt consumes budget."""
    if budget <= 0 or not 0 <= spent <= budget or rounds < 0:
        raise ValueError("Invalid budget, prior usage or round limit")
    steps = []

    def evaluate(code):
        rows = [r for r in check(code) if r.criterion.kind == "test"]
        keys = {r.criterion.index for r in rows}
        if not keys or len(keys) != len(rows):
            raise ValueError("Expected distinct test criteria")
        return keys, {r.criterion.index for r in rows if r.status == "PASS"}, [
            r for r in rows if r.status != "PASS"]

    keys, best, failures = evaluate(source)

    def consider(candidate, stage, name, target, prompt="", reply="", inputs=0, outputs=0, limit=0):
        nonlocal source, best, failures
        passed, remaining = best, failures
        reason = "invalid patch" if candidate is None else "unchanged"
        if candidate is not None and candidate != source:
            seen, passed, remaining = evaluate(candidate)
            if seen != keys:
                raise ValueError("The set of test criteria changed during repair")
            reason = "improved" if passed > best else "no strict improvement"
        step = Step(stage, name, target, sorted(best), sorted(passed), passed > best,
                    reason, inputs, outputs, limit)
        steps.append(step)
        if trace:
            trace(step, prompt, reply, candidate)
        if step.accepted:
            source, best, failures = candidate, passed, remaining
        return step.accepted

    weak = source
    stalls = 0
    stop = "round limit"
    for turn in range(rounds + 1):
        if not failures:
            break
        fixed = _import_fix(source, failures)
        if fixed != source:
            if consider(fixed, "local", "", "imports"):
                stalls = 0
                weak = source
                if not failures:
                    break
        escalate = stalls >= 2
        if escalate and not fallback:
            stop = "stalled"
            break
        if not escalate and turn >= rounds:
            break
        active = fallback if escalate else model
        node, owner = _target(source, failures)
        target = (owner + "." if owner else "") + node.name if node else "<module>"
        reserve = 0
        if not escalate and fallback and turn + 2 - stalls <= rounds:
            reserve = 1120 if stalls else 1900
        req = _request(active, spec, source, failures, node, owner,
                       stalls == 1, budget - spent, reserve)
        if not req and reserve:
            req = _request(active, spec, source, failures, node, owner,
                           stalls == 1, budget - spent, 0)
        if not req:
            stop = "budget"
            break
        prompt, ids, limit = req
        reply, used = active.complete(ids, limit)
        if not 0 <= used <= limit:
            raise ValueError("Model exceeded its token limit")
        spent += len(ids) + used
        stage = "fallback" if escalate else "primary"
        improved = consider(_patch(source, reply, node, owner), stage, active.name, target,
                            prompt, reply, len(ids), used, limit)
        if escalate:
            stop = "fallback used"
            break
        weak = source
        stalls = 0 if improved else stalls + 1
    return Repair(source, weak, spent, steps, len(best), len(keys),
                  "passed" if not failures else stop)
