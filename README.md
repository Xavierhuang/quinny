# Quinny — AI Code Verification and Automated Repair

Quinny is an open-source CLI for checking AI-generated code against your
acceptance criteria. Write an executable specification in a `.qn` file,
review the tests, and run them on every change. With a saved suite, verification
works offline without an API key.

[Interactive demo](https://lingcode.dev/quinny/) · [Run locally](#quickstart) · [Python repair](docs/repair.md) · [Claude Code](docs/claude-code.md) · [Set up CI](docs/ci.md) · [Language reference](docs/LANGUAGE_SPEC.md)

**What happens when a check fails?** In the [Todo example](examples/todo),
deleting a task makes a buggy store reuse an ID. `quinny verify` identifies
the broken rule. For a standalone Python file, `quinny repair` can ask a local
model to fix the function, rerun the suite, and save a separate candidate for
review. An edit must pass every previously passing check plus at least one more.

**[QuinnyBench results](#local-model-repair-on-quinnybench)** · On 40 Python
tasks across three small Qwen models, the held-out check pass rate rose from
**49.45% to 70.74%** with optional larger-model handoff. Both strategies had a
4,096-token cap per task. The full loop used 55.9% more tokens in practice.
When we replayed the results offline and allowed only one repair by the original
model within each task's previous token usage, the pass rate was **53.68%**.

## How to verify AI-generated code

1. **Define the behavior.** Write a contract or use `quinny scaffold` to draft
   a specification and module stub. Describe concrete rules such as what should
   happen when a customer applies an invalid discount.
2. **Test the implementation.** Run a reviewed suite against Python, JavaScript,
   TypeScript, Go, or Swift. Each result maps to one acceptance criterion.
3. **Fix failures and run again.** Give the report to a coding agent, edit
   the code yourself, or use the [local llama.cpp repair loop](docs/repair.md)
   for Python. Save the tests in version control for the next change.

![Quinny verifies an implementation against a contract and sends failures back for repair](docs/quinnyloop.png)

Created by [LingCode Baby](https://lingcode.dev/baby.html), a macOS IDE that
includes Quinny in its coding workflow.

## Install

For `quinny repair`, JSON reports, and the examples on this page, follow the
[source quickstart](#quickstart). The packaged v0.2.1 release predates these
changes.

### Packaged releases

```bash
# One-liner — installs the Python-free binary on Apple Silicon, else falls back to pip:
curl -fsSL https://raw.githubusercontent.com/Xavierhuang/quinny/main/install.sh | sh

# Or straight from PyPI (needs Python 3.10+):
pip install quinny
```

The installer honors `QUINNY_METHOD=pip|binary`, `QUINNY_VERSION=vX.Y.Z`, and
`QUINNY_PREFIX=<dir>`. Prebuilt binaries are attached to each
[GitHub Release](https://github.com/Xavierhuang/quinny/releases). The Python package requires Python 3.10 or newer.

## Quickstart

Try [the Todo example](examples/todo) without a model or an API key. With Git and
Python 3.10 or newer, install the current source in a virtual environment.

```bash
git clone https://github.com/Xavierhuang/quinny.git
cd quinny
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
cd examples/todo
quinny check todo.qn
quinny verify todo.qn correct --suite suite.py
```

All three checks pass. Now run the same suite against an implementation with
a bug.

```bash
quinny verify todo.qn broken --suite suite.py --json
```

This command intentionally exits with code `1`. The report shows `2` of `3`
checks passed. The third test catches a reused ID. After deleting item 2,
the broken store assigns ID 2 again because it counts the remaining items.

Here is the complete [contract](examples/todo/todo.qn). Each line under
`test` corresponds to one function in [suite.py](examples/todo/suite.py).

```
project TodoService

component Store
    goal
        Keep an in-memory mapping of integer IDs to todo items.

task AddTodo
    goal
        Add and remove todos without reusing IDs.
    depends
        Store
    test
        Adding the same text twice returns distinct integer IDs.
        Removing an item leaves only the other items in the store.
        Adding an item after removal never reuses an earlier ID.
```

For your own project, you can write a suite by hand or generate and run one
with `quinny verify spec.qn ./src --emit contract_test.py`. Generation requires
[credentials](#credentials). Review the tests before committing them, then
[run the saved suite in CI](docs/ci.md).

### How reliable is the gate?

The results below describe the implementations and suites in
[`benchmarks/`](benchmarks/). For your own project, review each numbered test
and try a known defect to confirm that the right check fails.

**Synthetic** — implementations with known, exact defects (`verify_usability.py`):

| Metric | Result |
|---|---|
| False-PASS (green-lights a real defect) | **0 / 60** |
| False-FAIL (fails correct code) | **0 / 60** |
| Accuracy vs ground truth | **100%** |
| Consistency across runs | **100%** |

**Real-world** — 13 model-generated implementations across three domains (a data
structure, a formula engine, a 9-module interpreter), verify's gate vs an
*independent* hand-written held-out suite (`verify_realworld.py`):

| Metric | Result |
|---|---|
| Agreement with held-out ground truth | **12 / 13 = 92%** |
| Mean gate score on **good** impls | **89%** |
| Mean gate score on **broken** impls | **0%** |
| False-PASS (green-lit broken code) | **0 / 13** |

**Determinism** (`verify_determinism.py`) — emit a suite once, then re-run it via
`--suite`: **60 re-runs, zero verdict drift** (correct impl 6/6 every run, broken
0/6 every run). A saved suite removes variation from generation. Its results
still depend on your implementation, tests and environment.

**OSS-bug shapes** (`verify_oss_bugs.py`) — 5 fixtures modeled on real-world
CVE-shaped patterns (negative-quantity checkout, coupon stacking, zip-slip
path traversal, session-token expiry ignored, rate-limit off-by-one):

| Metric | Result |
|---|---|
| False-PASS (green-lit a buggy impl) | **0 / 5** |
| Defect criteria caught across buggy impls | **12 / 20** |

**Scale** (`verify_scale.py`) — sweep acceptance criteria per spec, on two models:

*Haiku 4.5*

| N criteria | emit time | suite lines | passed / N | coverage |
|---:|---:|---:|---:|---:|
| 10   | 12.3s | 73  | 10/10   | 100% |
| 25   | 13.2s | 158 | 25/25   | 100% |
| 50   | 24.1s | 316 | 50/50   | 100% |
| 100  | 45.8s | 623 | 100/100 | 100% |

*Kimi K2* (via LingCode proxy, `kimi-k2.7`)

| N criteria | emit time | suite lines | passed / N | coverage |
|---:|---:|---:|---:|---:|
| 250  | 79.0s | 23 | 250/250   | 100% |
| 500  | 32.4s | 22 | 500/500   | 100% |
| 1000 | 65.7s | 18 | 1000/1000 | 100% |

The committed suite path (`--suite`) skips model generation. Its runtime
depends on the runner and the work each test performs.

**Subtle-bug classes** (`verify_subtle.py`) — 6 defect variants each targeting
one criterion: off-by-one at capacity, silent NaN in aggregation, unicode
NFC/NFD confusion, wrong exception type, TTL integer overflow, TTL=0 semantics.
The kind of bug humans reliably miss in review:

| Metric | Result |
|---|---|
| False-PASS (missed a subtle defect) | **0 / 6** |
| Surgical FAIL (exact criterion the defect targets) | 6 / 6 |
| False-FAIL on correct impl | 0 |

Reproduce these six cases offline from the repository root.

```bash
python benchmarks/verify_subtle.py --suite benchmarks/fixtures/subtle/suite.py
```

**Real-OSS** (`verify_real_oss.py`) — the strongest single data point in the
suite: verify pointed at [`cachetools`](https://github.com/tkem/cachetools)
(~2k stars, 15+ years old, *not* authored by us). A thin wrapper exposes
`LRUCache` and `TTLCache`; the .qn spec targets 8 documented API guarantees.
Then a targeted mutation is injected (LRU-recency bypass on reads):

| Variant | Verdict | Ground truth |
|---|---|---|
| pristine cachetools (shipping code) | 8/8 PASS | ✅ 0 cried-wolf on real library |
| mutated (LRU-recency defect) | 7/8 PASS, C3 fails | ✅ surgical: exactly the injected bug |

Neither failure mode fired: the gate did not cry wolf on real shipping code,
and it identified the exact criterion the mutation targeted with zero
collateral. This is the answer to *"of course the gate catches bugs you
wrote"* — the library, the wrapper wiring, and the test scaffolding all
work end-to-end on code we did not author.

**Add your own library.** The harness auto-discovers every subdirectory
under `benchmarks/fixtures/real_oss/` with a `manifest.py` — five files
and no code changes to add a new one. Full recipe in
[`benchmarks/fixtures/real_oss/README.md`](benchmarks/fixtures/real_oss/README.md).
Every library that lands there is one more independent data point for
the gate's honesty on code the Quinny author didn't touch.

**Format equivalence: DSL vs JSON** (`verify_formats.py`) — same
acceptance criteria expressed once in `.qn` DSL and once in `.json`.
Both formats extract to the same 6 criteria and produce identical
verify verdicts against the same committed suite. Conclusion: **the
DSL is a matter of taste, not capability** — teams that prefer JSON
can use it and lose nothing. (Bug fix landed in the same commit:
`ast_to_json` was silently dropping repeated `test` blocks, so this
claim was actually broken in main until this benchmark surfaced it.)

**Across all six benchmarks: 0 false-PASS on ~90 implementations** spanning
synthetic defects, real model-generated code, CVE-shaped bug patterns,
subtle-defect classes, and a real published library. The handful of
disagreements are verify being *stricter* than the reference — the safe
direction for a gate. That reliability is what makes the write→verify→fix
loop below actually work.

**Cross-language** — the `.qn` contract is language-agnostic; only
the emitted suite differs. `--lang python` → pytest, `--lang js` → Node's `node:test`,
`--lang ts` → same runner under `node --experimental-strip-types` (Node 22.6+),
`--lang go` → `go test -v` in the impl's package (synthesizes a `go.mod` if missing),
`--lang swift` → a test compiled alongside the code with `swiftc`. The same contract
that gates Python gates a correct **JavaScript** impl (6/6) and a **Swift** one (a
correct cart 4/4, a broken cart 2/4 — catching exactly the two planted defects).
Verify kept its **0 false-PASS** safety property in every language. Adding a
language (Rust, …) is one entry in the `LANGS` registry.

Concrete `test` criteria **gate** the build; high-level `success` summaries are
shown as **advisory** (they're often unfalsifiable, so they never fail your build).

### Does it actually improve the code an agent produces?

The tables above show verify *catches* broken code. This measures the **outcome**:
give the same model the loop it enables — write → verify → fix the failures →
repeat — and grade the result with an *independent* held-out suite. Full method +
reproduce steps in [`benchmarks/VERIFY_LOOP_RESULTS.md`](benchmarks/VERIFY_LOOP_RESULTS.md).

**Headline result — frontier reliability at cheap-model prices.** On the two
integrated tasks where a cheap model's one-shot is actually unreliable:

| Task | Haiku one-shot | Haiku + Quinny loop | Opus one-shot | cost of Quinny |
|---|---|---|---|---|
| **fsheet** (formula engine, 17 tests) | 94% — a run drops to 65% | **100%** | 100% | 2.7× Haiku tokens |
| **mini_sheet** (formula engine, 14 tests) | 70% — a run drops to **0/14** | **98%** | ~100% | 2.9× Haiku tokens |

On these two tasks, the Haiku loop reached 98–100% of checks at 2.7–2.9
times Haiku's one-shot token usage. These results depend on the task and suite.
See the [full comparison across nine tasks](benchmarks/opus_comparison.md).

### Local model repair on QuinnyBench

We ran three small Qwen models on the same [40 Python tasks](quinnybench/tasks).
Each model started from its saved drafts. The repair loop used 193 checks for
feedback and reserved 213 for scoring.

| Repair strategy | Held-out checks passed | Tasks fully solved across three models |
|---|---:|---:|
| Previous single revision | 316/639 (49.45%) | 17/120 |
| Targeted repairs before handoff | 344/639 (53.83%) | 18/120 |
| Targeted repairs with optional larger-model handoff | 452/639 (70.74%) | 35/120 |

Each run had a 4,096-token cap per task, including the draft. The full loop
used 55.9% more tokens overall than the previous single revision. An offline
replay that allowed one repair by the original model and capped each task at
its previous actual usage passed 343/639 checks (53.68%). One task lost a
held-out check despite passing more feedback checks.

[Try the repair command](docs/repair.md) · [Experiment report](quinnybench/results/repair-20261221/REPORT.md) · [Per-task data](quinnybench/results/repair-20261221/tasks.csv)

## The CLI

| Command | What it does | Needs an LLM? |
|---|---|---|
| `quinny scaffold "<english>"` | Scope the testable logic from a plain idea → draft a contract + a module stub | **yes** |
| `quinny import <spec.md>` | Turn a [GitHub Spec Kit](https://github.com/github/spec-kit) `spec.md` into a `.qn` contract (stories → components, Given/When/Then → gating tests) | no |
| `quinny check <file>` | Parse + validate the task graph (missing deps, cycles) | no |
| `quinny graph <file>` | Print the task graph | no |
| `quinny plan  <file>` | Show execution layers | no |
| `quinny verify <file> <impl/>` | Compile `test` criteria → run them against code → gate (`--lang python`/`js`/`ts`/`go`/`swift`) | **yes** (or `--suite`, no) |
| [`quinny repair <plan> <module.py>`](docs/repair.md) | Propose, test and keep targeted edits to a standalone Python module under a token cap | Local llama.cpp |
| `quinny gen "<english>"` | Translate English → a `.qn` plan | **yes** |
| `quinny build <file>` | Generate code from a `.qn` | **yes** |

Use `--emit <path>` to save a generated suite or `--suite <path>` to run a
saved suite offline. Add `--json` for a [machine-readable report](docs/ci.md#reports).

## Credentials

`verify`/`gen`/`build` call an LLM via the Anthropic SDK: set `ANTHROPIC_API_KEY`,
or point at any Anthropic-compatible proxy with `ANTHROPIC_BASE_URL` +
`ANTHROPIC_AUTH_TOKEN`. `QUINNY_MODEL` sets the default model.
`check`/`graph`/`plan` and `verify --suite` need **no** credentials.

## The language

Quinny uses indentation for structure. The implementation handles loops and variables.

```
project    task       component
goal       input      output
constraint depends    uses
test       success
```

Full reference: **[docs/LANGUAGE_SPEC.md](docs/LANGUAGE_SPEC.md)** ·
Writing plans with an LLM: **[docs/AI_PROMPT.md](docs/AI_PROMPT.md)** ·
Walkthrough: **[docs/getting-started.md](docs/getting-started.md)** ·
With Claude Code: **[docs/claude-code.md](docs/claude-code.md)**.

## Status

Quinny reads `.qn` and JSON plans. The verification runners support Python,
JavaScript, TypeScript, Go and Swift. The `gen` and `build` commands are experimental.

## Contributing

Issues and PRs welcome. Please keep the language small
and add a test for any parser/graph/validator change.

## License

[Apache-2.0](LICENSE).
