"""Targeted repair, budget accounting and model handoff without network calls."""
from pathlib import Path

import pytest

from quinny.contract import Criterion, CriterionResult
from quinny.repair import repair_python


class Fake:
    def __init__(self, name, *answers, size=120):
        self.name = name
        self.answers = iter(answers)
        self.size = size
        self.calls = []

    def encode(self, prompt):
        return [1] * self.size

    def complete(self, ids, limit):
        self.calls.append((len(ids), limit))
        return next(self.answers), min(40, limit)


def checks(*passed, detail="assert expected", label="compute"):
    return [CriterionResult(Criterion(i, "T", "test", label),
                            "PASS" if ok else "FAIL", "" if ok else detail)
            for i, ok in enumerate(passed, 1)]


BAD = "def compute(x):\n    return x\n"
FIX = "def compute(x):\n    return x + 1\n"


def test_local_method_only():
    src = ("class A:\n    def keep(self):\n        return 1\n"
           "    def remove(self):\n        return 0\n\n# preserve this\n")
    model = Fake("weak", "class A:\n    def keep(self): return 999\n    def remove(self): return 2")
    result = repair_python("A", src, lambda s: checks("return 2" in s, label="remove"), model)
    assert result.source == src.replace("def remove(self):\n        return 0", "def remove(self): return 2")
    assert len(model.calls) == 1


def test_missing_import_after_future_without_model():
    src = '"""about"""\nfrom __future__ import annotations\ndef compute(): return math.pi\n'
    result = repair_python("spec", src, lambda s: checks("import math" in s,
        detail="NameError: name 'math' is not defined"), Fake("a"))
    compile(result.source, "impl.py", "exec")
    assert result.spent == 0 and "import math" in result.source


def test_no_trade_and_no_charge_for_passing_draft():
    model = Fake("base", FIX)
    r = repair_python("spec", BAD, lambda s: checks(s == BAD, s != BAD), model, rounds=1)
    assert r.source == BAD and r.spent == 160
    r = repair_python("spec", BAD, lambda s: checks(True), Fake("a"), spent=321)
    assert r.spent == 321 and r.source == BAD and not r.steps


def test_two_stalls_then_one_handoff():
    weak, strong = Fake("weak", BAD, "broken("), Fake("strong", FIX)
    r = repair_python("spec", BAD, lambda s: checks("x + 1" in s),
                      weak, fallback=strong, spent=700)
    assert len(weak.calls) == 2 and len(strong.calls) == 1
    assert r.weak_source == BAD and r.source == FIX
    assert r.spent == 700 + 3 * 160


def test_recheck_and_iterate_without_handoff():
    final = FIX.replace("+ 1", "+ 2")
    m = Fake("weak", FIX, final)
    r = repair_python("spec", BAD, lambda s: checks("+" in s, "+ 2" in s),
                      m, fallback=Fake("strong"))
    assert len(m.calls) == 2 and r.weak_source == r.source == final


def test_budget_and_no_overspend():
    m = Fake("a", FIX)
    r = repair_python("spec", BAD, lambda s: checks(False), m, spent=3896)
    assert m.calls == [(120, 80)] and r.spent == 4056
    assert r.source == BAD
    with pytest.raises(ValueError):
        repair_python("spec", BAD, lambda s: checks(True), m, spent=5000)


def test_wrong_target_or_missing_check_cannot_be_accepted():
    m = Fake("small", "def other(): pass", FIX)
    def verify(src):
        return checks(True) if src != BAD else checks(True, False)
    with pytest.raises(ValueError, match="criteria"):
        repair_python("spec", BAD, verify, m)


def test_cli_writes_separate_verified_copy_and_never_overwrites(tmp_path, monkeypatch, capsys):
    import json
    from quinny.cli import main
    import quinny.local_model

    spec = tmp_path / "count.qn"
    spec.write_text("project P\ntask T\n    goal\n        Count\n    test\n        Add one.\n")
    suite = tmp_path / "suite.py"
    suite.write_text("from impl import compute\ndef test_c01(): assert compute(2) == 3\n")
    target, out = tmp_path / "impl.py", tmp_path / "fixed.py"
    target.write_text(BAD)
    weak = Fake("base", BAD, BAD)
    strong = Fake("coder", FIX)
    monkeypatch.setattr(quinny.local_model, "LocalModel",
                        lambda port: weak if port == 1111 else strong)
    args = ["repair", str(spec), str(target), "--suite", str(suite), "--port", "1111",
            "--escalate-port", "2222", "--budget", "4096", "-o", str(out), "--json"]
    assert main(args) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["passed"] == 1 and result["spent"] == 480
    assert result["steps"][-1]["stage"] == "fallback"
    assert out.read_text() == FIX and target.read_text() == BAD
    out.write_text("keep")
    assert main(args) == 2
    assert out.read_text() == "keep"


def test_feedback_never_includes_advisory_results():
    prompts = []
    model = Fake("a", FIX)
    model.encode = lambda prompt: prompts.append(prompt) or [1]
    advisory = CriterionResult(Criterion(2, "T", "success", "not part of the test"), "FAIL")
    r = repair_python("spec", BAD, lambda s: checks(s == FIX) + [advisory], model)
    assert r.total == 1 and r.passed == 1 and "not part of the test" not in prompts[0]


def test_recorded_no_dot_alias(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from quinnybench.runner.repair_eval import Recorded
    m = Recorded(Fake("qwen3", FIX), tmp_path)
    assert m.complete([1], 80)[0] == FIX
    replay = Recorded(Fake("qwen3"), tmp_path)
    assert replay.complete([1], 80)[0] == FIX
    with pytest.raises(ValueError, match="Configuration changed"):
        Recorded(Fake("qwen3"), tmp_path).complete([2], 80)


def test_regressing_handoff_preserves_last_accepted_source():
    weak = Fake("weak", FIX, FIX, "bad(")
    other = FIX.replace("+ 1", "+ 2")
    strong = Fake("strong", other)
    result = repair_python("spec", BAD, lambda s: checks(s == FIX, s == other),
                           weak, fallback=strong)
    assert len(strong.calls) == 1 and len(weak.calls) == 3
    assert result.source == result.weak_source == FIX
    assert result.spent == 640 and not result.steps[-1].accepted


def test_handoff_cannot_exceed_remaining_budget():
    weak = Fake("weak", BAD, BAD)
    strong = Fake("strong", FIX, size=1000)
    result = repair_python("spec", BAD, lambda s: checks(s == FIX),
                           weak, fallback=strong, budget=1050)
    assert len(weak.calls) == 2 and not strong.calls
    assert result.stop == "budget" and result.spent == 320
    assert result.source == BAD


def test_prefix_cannot_skip_rejected_attempt_or_keep_partial_patch(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from quinnybench.runner.repair_eval import capped_prefix
    steps = [
        dict(input_tokens=0, output_tokens=0, accepted=True, candidate="local"),
        dict(input_tokens=50, output_tokens=30, accepted=False, candidate="bad"),
        dict(input_tokens=30, output_tokens=50, accepted=True, candidate="new"),
        dict(input_tokens=20, output_tokens=10, accepted=True, candidate="last"),
    ]
    info = dict(steps=steps, draft_tokens=100)
    assert capped_prefix("draft", info, 259) == ("local", 259)
    assert capped_prefix("draft", info, 260) == ("new", 260)
    assert capped_prefix("draft", info, 310) == ("last", 290)
    with pytest.raises(ValueError):
        capped_prefix("draft", info, 99)


def test_staged_primary_resumes_without_any_new_generation(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from quinnybench.runner.repair_eval import HandoffPending, Recorded, Staged
    small = Fake("small", BAD, BAD)
    large = Fake("large", FIX)

    def attempt(primary, secondary):
        return repair_python("spec", BAD, lambda s: checks(s == FIX),
                             Recorded(primary, tmp_path),
                             fallback=Recorded(secondary, tmp_path), spent=130)

    with pytest.raises(HandoffPending):
        attempt(Staged("small", small, tmp_path),
                Staged("large", None, tmp_path, deferred=True))
    result = attempt(Staged("small", None, tmp_path), large)
    assert len(small.calls) == 2 and len(large.calls) == 1
    assert result.spent == 610 and result.source == FIX
    with pytest.raises(RuntimeError, match="Missing primary"):
        Staged("small", None, tmp_path).encode("another prompt")


def test_transport_rejects_truncated_prompts_and_missing_usage(monkeypatch):
    from quinny.local_model import LocalModel
    model = LocalModel.__new__(LocalModel)
    model.seed = 1
    for reply in ({"tokens_evaluated": 1, "truncated": True}, {"content": "abc"},
                  {"tokens_evaluated": 1, "tokens_predicted": None, "content": "abc"}):
        monkeypatch.setattr(model, "_post", lambda *args, **kwargs: reply)
        with pytest.raises(ValueError):
            model.complete([123], 5)
