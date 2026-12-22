# Running `quinny verify` in CI

Commit the contract and a reviewed suite together. With `--suite`, Quinny runs
the tests locally without a model or API key. The
[Todo example](../examples/todo) includes a passing and a failing implementation
you can use to try this workflow.

## 1. Prepare the suite

To work offline, write pytest functions named `test_c01`, `test_c02`, and so
on. Count every nonempty `test` and `success` line in declaration order,
starting at 1. The suite runs from the implementation directory, so it can
import the same modules as the code under test.

Alternatively, use `--emit` with a configured model. This command generates
and immediately executes code. Use an isolated environment with only the
permissions your tests need.

```bash
quinny verify spec.qn ./src --emit contract_test.py
# open contract_test.py, sanity-check the generated tests, then:
git add spec.qn contract_test.py && git commit -m "Add acceptance contract"
```

Run the saved suite locally with `quinny verify spec.qn ./src --suite contract_test.py`.

## 2. Add the GitHub Action

`.github/workflows/contract.yml`:

```yaml
name: Acceptance contract
on: [push, pull_request]

jobs:
  verify:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Install Quinny and the Python runner
        run: python -m pip install quinny pytest
      - name: Verify the implementation against the contract
        # --suite re-runs the committed suite: deterministic, NO LLM, NO secret.
        run: quinny verify spec.qn ./src --suite contract_test.py
```

Install your implementation's dependencies in the same environment. Use a
trusted suite and implementation. Both run with the job's permissions.

## Reports

Add `--json` to write one JSON object to stdout. The exit code is the same
as for the terminal table.

```bash
quinny verify spec.qn ./src --suite contract_test.py --json > report.json
```

| Exit | Meaning |
| --- | --- |
| 0 | All required `test` criteria passed. |
| 1 | A required check failed, produced an error, was skipped or had no result. |
| 2 | Input error, such as an invalid plan, missing suite or no required tests. |

The report includes `ok`, `passed`, `total` and `criteria`. Verification requires
at least one `test` line. The `success` lines are advisory and do not count
toward the totals. Each row includes `index`, `node`, `kind`, `text`,
`status` and `detail`. A row can be `PASS`, `FAIL`, `ERROR` or `MISSING`.
If a Python test is parameterized, every case must pass. A skipped case or
an absent test produces `MISSING`. An invalid plan or path produces an
object with `ok` set to `false` and an `error` message.

## Updating the contract

When you add, remove, reorder or edit criteria, update the matching tests
and review the mapping again. Quinny matches criteria by number. Commit
both files together so CI runs the suite for that revision.
