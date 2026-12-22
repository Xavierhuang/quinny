"""Quinny's verification layer: compile a plan's acceptance criteria (the
`test` and `success` fields) into an executable test suite and run it against
ANY implementation — human- or agent-written, in any supported language.

This is the inverse of code generation. Instead of asking a model to *write*
code from intent (which one-shot models already do better than a decomposing
pipeline), Quinny turns intent into an objective, model-agnostic *gate* that
verifies whatever code you point it at. Verification is the thing LLMs are bad
at doing for themselves, so a durable, reviewable `.qn` contract is worth having.

Language targets (`--lang`) include Python, JavaScript, TypeScript, Go and
Swift. Each runner maps its results back to the same numbered criteria.
"""
from __future__ import annotations

import ast
import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

from quinny.graph import build_graph
from quinny.nodes import Project, ProseField
from quinny.parser import parse_file
from quinny._capabilities import make_client, thinking_kwargs


@dataclass
class Criterion:
    index: int
    node: str
    kind: str      # "test" | "success"
    text: str


@dataclass
class CriterionResult:
    criterion: Criterion
    status: str    # "PASS" | "FAIL" | "ERROR" | "MISSING"
    detail: str = ""   # failure detail (expected-vs-got) for FAIL/ERROR rows


def extract_criteria(project: Project) -> list[Criterion]:
    out: list[Criterion] = []
    for decl in project.all_declarations():
        for f in decl.fields:
            if isinstance(f, ProseField) and f.kind in ("test", "success"):
                for line in f.lines:
                    line = line.strip()
                    if line:
                        out.append(Criterion(len(out) + 1, decl.name, f.kind, line))
    return out


# ---------------------------- language targets ----------------------------

def _surface_py(impl_dir: Path) -> str:
    parts = []
    for py in sorted(impl_dir.glob("*.py")):
        if py.name.startswith("_") or py.name == "main.py":
            continue
        try:
            tree = ast.parse(py.read_text())
        except SyntaxError:
            continue
        names = [n.name for n in tree.body
                 if isinstance(n, (ast.ClassDef, ast.FunctionDef))]
        if names:
            parts.append(f"- {py.name}: {', '.join(names)}")
    return "\n".join(parts) or "(no importable modules found)"


def _surface_js(impl_dir: Path) -> str:
    parts = []
    for js in sorted(impl_dir.glob("*.js")):
        if js.name.endswith(".test.js") or js.name == "main.js":
            continue
        text = js.read_text()
        names = set(re.findall(r"\b(?:class|function)\s+([A-Za-z_]\w*)", text))
        names |= set(re.findall(r"exports\.([A-Za-z_]\w*)", text))
        for block in re.findall(r"module\.exports\s*=\s*{([^}]*)}", text):
            names |= set(re.findall(r"([A-Za-z_]\w*)", block))
        if names:
            parts.append(f"- {js.name}: exports {', '.join(sorted(names))}")
    return "\n".join(parts) or "(no modules found)"


def _surface_ts(impl_dir: Path) -> str:
    parts = []
    for ts in sorted(impl_dir.glob("*.ts")):
        if (ts.name.endswith(".test.ts") or ts.name.endswith(".spec.ts")
                or ts.name == "main.ts"):
            continue
        text = ts.read_text()
        names: set[str] = set()
        # export function/class/const/let/var/interface/type/enum
        names |= set(re.findall(
            r"\bexport\s+(?:default\s+)?"
            r"(?:async\s+)?(?:function|class|const|let|var|interface|type|enum)"
            r"\s+([A-Za-z_$][\w$]*)", text))
        # export { foo, bar as baz }
        for block in re.findall(r"\bexport\s*\{([^}]*)\}", text):
            for tok in block.split(","):
                m = re.match(r"\s*([A-Za-z_$][\w$]*)", tok)
                if m:
                    names.add(m.group(1))
        # CommonJS style still works in TS
        names |= set(re.findall(r"exports\.([A-Za-z_$][\w$]*)", text))
        if names:
            parts.append(f"- {ts.name}: exports {', '.join(sorted(names))}")
    return "\n".join(parts) or "(no TypeScript modules found)"


def _surface_swift(impl_dir: Path) -> str:
    parts = []
    for sw in sorted(impl_dir.glob("*.swift")):
        if sw.name == "main.swift":
            continue
        text = sw.read_text()
        types = re.findall(r"\b(?:struct|class|enum|protocol)\s+([A-Za-z_]\w*)", text)
        # full method signatures so the model calls them the right way
        api = [m.strip() for m in re.findall(
            r"((?:mutating\s+)?(?:static\s+)?func\s+\w+\s*\([^)]*\)[^\n{]*)", text)]
        api += [m.strip() for m in re.findall(r"(init\s*\([^)]*\)[^\n{]*)", text)]
        if types or api:
            head = f"- {sw.name}: types [{', '.join(dict.fromkeys(types))}]"
            parts.append(head + (f"  |  API: {'; '.join(api)}" if api else ""))
    return "\n".join(parts) or "(no Swift declarations found)"


def _surface_go(impl_dir: Path) -> str:
    parts = []
    for go in sorted(impl_dir.glob("*.go")):
        if go.name.endswith("_test.go") or go.name == "main.go":
            continue
        text = go.read_text()
        pkg_m = re.search(r"^\s*package\s+([A-Za-z_]\w*)", text, re.MULTILINE)
        pkg = pkg_m.group(1) if pkg_m else "?"
        # Exported names in Go start with an uppercase letter.
        exported = set()
        for m in re.finditer(r"^\s*(?:func|type|const|var)\s+([A-Z]\w*)",
                              text, re.MULTILINE):
            exported.add(m.group(1))
        # func (r Receiver) Method(...) — methods on exported receivers
        for m in re.finditer(
                r"^\s*func\s+\(\s*\w+\s+\*?([A-Z]\w*)\s*\)\s+([A-Z]\w*)",
                text, re.MULTILINE):
            exported.add(f"{m.group(1)}.{m.group(2)}")
        if exported:
            parts.append(f"- {go.name} (package {pkg}): {', '.join(sorted(exported))}")
    return "\n".join(parts) or "(no Go declarations found)"


def _parse_go_test(out: str) -> dict[int, str]:
    """Parse `go test -v` output. Lines look like:
        === RUN   TestC01
        --- PASS: TestC01 (0.00s)
        --- FAIL: TestC02 (0.00s)
    """
    status = {}
    for m in re.finditer(r"^--- (PASS|FAIL):\s+TestC(\d+)\b", out, re.MULTILINE):
        status[int(m.group(2))] = "PASS" if m.group(1) == "PASS" else "FAIL"
    return status


def _run_go(impl_dir: Path, suite_src: str, build: Path) -> subprocess.CompletedProcess:
    """Go is package-scoped. We copy the impl's .go files (skipping main.go
    and *_test.go), drop the emitted suite next to them as
    `quinny_contract_test.go`, ensure a go.mod is present, and run
    `go test -v` in that dir. A missing go.mod would break the build, so we
    synthesize a minimal one if the impl dir doesn't have one already."""
    import shutil
    for go in impl_dir.glob("*.go"):
        if go.name == "main.go" or go.name.endswith("_test.go"):
            continue
        # Skip a previously-emitted Quinny suite that happens to sit in the
        # same dir (e.g. user passed --emit ./suite.go). Copying it would
        # redeclare TestC01... alongside the file we're about to write.
        text = go.read_text()
        if re.search(r"^\s*func\s+TestC\d+\s*\(", text, re.MULTILINE):
            continue
        shutil.copy(go, build / go.name)
    # Reuse impl's go.mod if present (preserves module path); else synthesize.
    src_mod = impl_dir / "go.mod"
    if src_mod.exists():
        shutil.copy(src_mod, build / "go.mod")
    else:
        (build / "go.mod").write_text("module quinny_contract\n\ngo 1.21\n")
    (build / "quinny_contract_test.go").write_text(suite_src)
    return subprocess.run(["go", "test", "-v", "./..."], cwd=str(build),
                          capture_output=True, text=True, timeout=180)


def _run_swift(impl_dir: Path, suite_src: str, build: Path) -> subprocess.CompletedProcess:
    """Swift is compiled: copy the implementation's declaration files, drop the
    generated test as main.swift (top-level code must live there), compile them
    together (one module — the test uses the impl's types directly, no import),
    run, and return the TAP output. A compile error means every criterion fails."""
    import shutil
    for sw in impl_dir.glob("*.swift"):
        if sw.name == "main.swift":
            continue
        shutil.copy(sw, build / sw.name)
    (build / "main.swift").write_text(suite_src)
    srcs = [str(p) for p in build.glob("*.swift")]
    exe = build / "runner"
    comp = subprocess.run(["swiftc", *srcs, "-o", str(exe)],
                          capture_output=True, text=True, timeout=180)
    if comp.returncode != 0:
        return comp
    return subprocess.run([str(exe)], capture_output=True, text=True, timeout=60)


# Multiple parameter cases or teardown reports can share a criterion.
_SEVERITY = {"PASS": 0, "MISSING": 1, "FAIL": 2, "ERROR": 3}


class _RunnerError(Exception):
    """A runner failure that cannot be assigned to an individual criterion."""


def _parse_pytest(report: Path, indices: set[int]) -> tuple[dict[int, str], dict[int, str]]:
    """Use pytest's JUnit report. Captured stdout can contain arbitrary text."""
    try:
        root = ET.parse(report)
    except (OSError, ET.ParseError) as exc:
        raise _RunnerError("pytest did not produce a valid JUnit report") from exc

    status, details = {}, {}
    for case in root.iter("testcase"):
        name = case.get("name", "")
        match = re.fullmatch(r"test_c(\d+)(?:\[.*\])?", name)
        index = int(match[1]) if match else None
        result, detail = "PASS", ""
        for tag, outcome in (("error", "ERROR"), ("failure", "FAIL"), ("skipped", "MISSING")):
            issue = case.find(tag)
            if issue is None:
                continue
            result = outcome
            detail = issue.get("message") or issue.get("type") or tag
            if detail == "collection failure" and issue.text and issue.text.strip():
                detail = issue.text.strip().splitlines()[-1].removeprefix("E ").strip()
            break
        if index not in indices:
            if result in ("FAIL", "ERROR"):
                raise _RunnerError(f"{name}: {detail}"[:300])
            continue
        if index not in status or _SEVERITY[result] > _SEVERITY[status[index]]:
            status[index] = result
            details[index] = detail[:300]
    return status, details


def _parse_tap(out: str) -> dict[int, str]:
    status = {}
    for line in out.splitlines():
        # Node prints "ok 1 - c01" and Swift prints "ok c01".
        match = re.match(r"^(not ok|ok)\s+(?:\d+\s+-\s+)?c(\d+)\b", line.strip())
        if not match:
            continue
        index = int(match[2])
        result = "PASS" if match[1] == "ok" else "FAIL"
        if re.search(r"\s+#\s*(?:skip|todo)\b", line, re.IGNORECASE):
            result = "MISSING"
        if index not in status or _SEVERITY[result] > _SEVERITY[status[index]]:
            status[index] = result
    return status


_SYSTEM_PY = """You write a pytest acceptance suite that checks whether an \
implementation satisfies a specification. Output ONLY one Python module — no \
prose, no markdown fences.

Rules:
- Import the public API from the implementation's ACTUAL modules (listed below).
- Write EXACTLY one test function per numbered criterion, named test_c01, \
test_c02, ... matching the numbers. Put the criterion text in the docstring.
- Each test asserts the described behavior; use `pytest.raises` for errors.
- Only standard library + pytest. Do not test anything outside the criteria."""

_SYSTEM_JS = """You write a Node.js acceptance suite (using the built-in \
`node:test` and `node:assert`, no npm packages) that checks whether an \
implementation satisfies a specification. Output ONLY one JavaScript file — no \
prose, no markdown fences.

Rules:
- `require` the public API from the implementation's ACTUAL modules (listed below).
- Write EXACTLY one `test('c01', () => { ... })` per numbered criterion, named \
c01, c02, ... matching the numbers.
- Each test asserts the described behavior with `node:assert`; use \
`assert.throws` for error criteria.
- Only Node built-ins. Do not test anything outside the criteria."""


_SYSTEM_TS = """You write a TypeScript acceptance suite (using the built-in \
`node:test` and `node:assert`, no npm packages) that checks whether an \
implementation satisfies a specification. Output ONLY one TypeScript file — no \
prose, no markdown fences.

Rules:
- `import` the public API from the implementation's ACTUAL modules (listed \
below). Use `import { X } from './module.ts'` — include the `.ts` extension \
because we run under `node --experimental-strip-types`.
- Write EXACTLY one `test('c01', () => { ... })` per numbered criterion, named \
c01, c02, ... matching the numbers.
- Each test asserts the described behavior with `node:assert`; use \
`assert.throws` for error criteria.
- Only Node built-ins. Do not test anything outside the criteria.
- Prefer plain values over TypeScript type gymnastics in the tests — types are \
stripped at runtime; assertions run on values."""


_SYSTEM_GO = """You write a Go acceptance suite using the standard `testing` \
package (no third-party libraries). Output ONLY one Go file — no prose, no \
markdown fences.

Rules:
- The file will be dropped INTO the same package as the impl (same directory), \
so use the impl's types and functions DIRECTLY — do NOT add an import for the \
impl. The `package <name>` line at the top MUST match the impl's package.
- Import only `"testing"` from the standard library (add others only if strictly \
needed, e.g. `"errors"`, `"math"`).
- Write EXACTLY one `func TestC01(t *testing.T) { ... }` per numbered criterion, \
named TestC01, TestC02, ... matching the numbers. Use `t.Errorf` on failure \
(NOT `t.Fatal`, so a failure doesn't hide later criteria).
- Call the API EXACTLY as its signatures show. Panics on the impl side become \
test failures automatically. For error criteria, call `defer func() { \
if recover() == nil { t.Errorf(\"expected panic\") } }()` or check the returned \
error explicitly."""


_SYSTEM_SWIFT = """You write a Swift acceptance suite that checks whether an \
implementation satisfies a specification. Output ONLY Swift top-level code (it \
becomes main.swift) — no prose, no markdown fences.

Rules:
- The test is COMPILED TOGETHER with the implementation as one module, so use its \
types directly — NO import.
- For each numbered criterion, run a check and print exactly `ok cNN` on pass or \
`not ok cNN - <reason>` on fail (NN = the criterion number). Do NOT stop on the \
first failure — check every criterion.
- Use plain `if`/comparisons or do/catch for error criteria (assert would abort \
the whole run). Only the Swift standard library.
- Call the API EXACTLY as its signatures show: instance methods are `x.method(...)` \
(not free functions); value types (structs) are created with `var x = Type()` and \
mutating methods need a `var`; `throws` methods need `try` inside do/catch."""


LANGS = {
    "python": {
        "system": _SYSTEM_PY, "surface": _surface_py,
        "suffix": "_quinny_contract_test.py",
    },
    "js": {
        "system": _SYSTEM_JS, "surface": _surface_js, "parse": _parse_tap,
        "suffix": ".quinny.contract.test.js",
        "cmd": lambda p: ["node", "--test", "--test-reporter=tap", str(p)],
    },
    "ts": {
        # Runs under `node --experimental-strip-types` (stable behind flag from
        # Node 22.6; default from Node 23.6). Types are stripped at run time —
        # no tsc, no npm install, no ts-node. Matches JS's "no npm packages"
        # posture. If the user's Node is < 22.6, they'll see a flag-unknown
        # error; recommend upgrading rather than shipping a tsx dep.
        "system": _SYSTEM_TS, "surface": _surface_ts, "parse": _parse_tap,
        "suffix": ".quinny.contract.test.ts",
        "cmd": lambda p: ["node", "--experimental-strip-types",
                          "--test", "--test-reporter=tap", str(p)],
    },
    "go": {
        # Uses `go test -v` in a temp dir with the impl's .go files + the
        # emitted test file; synthesizes a minimal go.mod if the impl dir
        # doesn't ship one.
        "system": _SYSTEM_GO, "surface": _surface_go, "parse": _parse_go_test,
        "compile_run": _run_go,
    },
    "swift": {
        "system": _SYSTEM_SWIFT, "surface": _surface_swift, "parse": _parse_tap,
        "compile_run": _run_swift,   # compiled — handled specially in run_suite
    },
}


def build_suite(spec_text: str, impl_dir: Path, criteria: list[Criterion],
                model: str, lang: str = "python") -> str:
    cfg = LANGS[lang]
    listing = cfg["surface"](impl_dir)
    crit_block = "\n".join(f"{c.index}. [{c.node}/{c.kind}] {c.text}"
                           for c in criteria)
    user = (
        f"Implementation modules and their public names:\n{listing}\n\n"
        f"Specification (for context):\n{spec_text}\n\n"
        f"Criteria to test (one test each):\n{crit_block}\n\n"
        f"Emit the {lang} test module now."
    )
    client = make_client()
    resp = client.messages.create(
        model=model, max_tokens=8000, system=cfg["system"],
        messages=[{"role": "user", "content": user}],
        **thinking_kwargs(model),
    )
    raw = "\n".join(b.text for b in resp.content
                    if getattr(b, "type", None) == "text")
    m = re.match(r"```(?:\w+)?\s*\n(.*?)\n```", raw, re.DOTALL)
    return m.group(1) if m else raw.strip()


def _run_interpreted(impl_dir: Path, suite_src: str, lang: str,
                     report: Path) -> subprocess.CompletedProcess:
    cfg = LANGS[lang]
    # Relative imports in handwritten and generated suites resolve from the impl.
    with tempfile.NamedTemporaryFile("w", suffix=cfg["suffix"], dir=impl_dir,
                                     delete=False, encoding="utf-8") as fh:
        suite_path = Path(fh.name)
        fh.write(suite_src)
    try:
        env = os.environ.copy()
        if lang == "python":
            env.pop("PYTEST_ADDOPTS", None)
            env.update(PYTHONPATH=str(impl_dir), PYTHONDONTWRITEBYTECODE="1")
            cmd = [sys.executable, "-m", "pytest", str(suite_path),
                   "--junitxml", str(report), "--tb=short", "--color=no",
                   "-o", "addopts=", "-p", "no:cacheprovider"]
        else:
            cmd = cfg["cmd"](suite_path)
        return subprocess.run(cmd, cwd=impl_dir, env=env, capture_output=True,
                              text=True, timeout=120)
    finally:
        suite_path.unlink(missing_ok=True)


def _run_checks(impl_dir: Path, suite_src: str, lang: str, work: Path,
                indices: set[int]) -> tuple[dict[int, str], dict[int, str]]:
    cfg = LANGS[lang]
    report = work / "results.xml"
    if "compile_run" in cfg:
        proc = cfg["compile_run"](impl_dir, suite_src, work)
    else:
        proc = _run_interpreted(impl_dir, suite_src, lang, report)

    if lang == "python":
        if not report.exists():
            cause = proc.stderr.strip().splitlines()
            reason = f": {cause[-1]}" if cause else ""
            raise _RunnerError(f"pytest did not produce a JUnit report{reason}"[:300])
        status, details = _parse_pytest(report, indices)
    else:
        status, details = cfg["parse"](proc.stdout), {}

    # Exit 1 is normal for failed tests, including advisory criteria. A crash
    # or an unexplained nonzero exit must never count as a successful run.
    failed = any(status.get(i) in ("FAIL", "ERROR") for i in indices)
    if proc.returncode and not (proc.returncode == 1 and failed):
        lines = (proc.stderr.strip() or proc.stdout.strip()).splitlines()
        cause = lines[-1] if lines else "no diagnostic output"
        raise _RunnerError(f"{lang} runner exited with {proc.returncode}: {cause}"[:300])
    return status, details


def run_suite(impl_dir: Path, suite_src: str, criteria: list[Criterion],
              lang: str = "python") -> list[CriterionResult]:
    if not criteria:
        return []
    try:
        with tempfile.TemporaryDirectory(prefix="quinny_") as tmp:
            status, details = _run_checks(impl_dir.resolve(), suite_src, lang,
                                          Path(tmp), {c.index for c in criteria})
    except subprocess.TimeoutExpired as exc:
        error = f"{lang} runner timed out after {exc.timeout}s"
    except (_RunnerError, OSError) as exc:
        error = str(exc)
    else:
        results = []
        for c in criteria:
            detail = details.get(c.index, "")
            if c.index not in status:
                prefix = {"python": "test_c", "go": "TestC"}.get(lang, "c")
                detail = f"No result for {prefix}{c.index:02d}"
            results.append(CriterionResult(c, status.get(c.index, "MISSING"), detail))
        return results
    return [CriterionResult(c, "ERROR", error) for c in criteria]


def _plan_criteria(plan_path: Path) -> list[Criterion]:
    project = parse_file(plan_path)
    build_graph(project)
    criteria = extract_criteria(project)
    # Avoid executing code or spending tokens on a gate that can only score 0/0.
    if not any(c.kind == "test" for c in criteria):
        raise ValueError("Verification requires at least one test criterion. "
                         "Success criteria are advisory.")
    return criteria


def verify(plan_path: Path, impl_dir: Path, model: str,
           emit: Path | None = None, lang: str = "python") -> list[CriterionResult]:
    criteria = _plan_criteria(plan_path)
    suite = build_suite(plan_path.read_text(), impl_dir, criteria, model, lang)
    if emit is not None:
        emit.write_text(suite if suite.endswith("\n") else suite + "\n")
    return run_suite(impl_dir, suite, criteria, lang)


def run_saved(plan_path: Path, impl_dir: Path, suite_path: Path,
              lang: str = "python") -> list[CriterionResult]:
    """Re-run a previously emitted suite — no LLM call. Emit once, review, then
    run deterministically forever (this is how you lock a contract into CI)."""
    criteria = _plan_criteria(plan_path)
    return run_suite(impl_dir, suite_path.read_text(), criteria, lang)
