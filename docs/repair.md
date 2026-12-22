# Repair a Python module with a saved suite

`quinny repair` tests a copy of a standalone Python module, asks a local model to
repair failing behavior and writes the best accepted version to a new path.
It works with the same numbered pytest functions as [offline verification](ci.md).

## Try it

Run this example from a source checkout in an isolated development environment.
Start a llama.cpp server on loopback with a chat model and a context of at least
4,096 tokens. Use its port in the command below. The example assumes port 8080.

```bash
mkdir -p preview
quinny repair examples/todo/todo.qn examples/todo/broken/todo.py \
  --suite examples/todo/suite.py --port 8080 \
  --budget 4096 --max-repair 3 --output preview/todo.py --json
quinny verify examples/todo/todo.qn preview --suite examples/todo/suite.py
```

Review the output before integrating it. The file must have a new path, and
should retain the module name expected by the tests. Only the target module
is copied. Projects requiring sibling modules or other local files need an
adapter that supplies the appropriate test environment.

**Execution safety.** The CLI executes generated Python and the supplied suite.
The temporary directory keeps edits separate from the original file. Run the CLI
in a disposable environment with limited permissions, no secrets and only
trusted local inference endpoints. The benchmark uses an additional restricted
macOS test process.

## How an edit is selected

1. Run the suite. Only `test` criteria count. Try missing standard library
   imports identified by a `NameError` and verify the change locally.
2. Use failed test names and diagnostics to rank candidate functions or
   methods. Ask for one replacement. Keep surrounding definitions intact.
   If no function boundary can be parsed, recovery may replace the module.
3. Recheck changed candidates. Accept one only if it passes every previously
   passing check and at least one additional check. An invalid or unchanged
   response consumes budget too.
4. After two consecutive model attempts without progress, use the optional
   second server once. The first model gets at most `--max-repair` calls.
   Without a second server, the loop stops on the second stall.

Use `--escalate-port 8081` if a larger model is listening on port 8081.
Both servers must support llama.cpp's `/apply-template`, `/tokenize`,
`/completion` and `/v1/models` endpoints. Requests go to 127.0.0.1.

## Budget and output

`--budget` defaults to 4,096 total input and output tokens. Supply `--spent`
to charge a previously generated draft to that same limit. For example,
`--spent 900 --budget 4096` leaves 3,196 tokens across both models.
Each request counts its rendered template and uses at most 896 output tokens.
The loop stops when there is insufficient room for another attempt.
Tokens from different models count equally even if their compute costs differ.

`--json` includes the per-step target, model, input and output counts, passed
criterion IDs, acceptance decision, and stop reason. An exit status of 0 means
all required checks passed. Status 1 leaves a partially successful result,
which may be the initial draft. Status 2 reports invalid input or a runner
connection problem. Tests cover only their specified behavior. Check additional
cases before relying on a repair.
