"""Log projection must keep original evidence and reject fabricated excerpt joins."""
from copy import deepcopy
import hashlib

import pytest

from code_repair.execution_context import model_execution_view
from code_repair.reproduction import _comparison_evidence_options, _validate_comparison_evidence


def test_bounded_views_leave_complete_logs_and_original_hash_unchanged():
    text = "begin\n" + "x" * 12000 + "\nAssertionError: expected two, got one\n" + "y" * 12000 + "\nend\n"
    original = {"stdout": text, "stderr": "", "returncode": 1, "stdout_log": "/saved/stdout.log"}
    before = deepcopy(original)
    view = model_execution_view(original)
    assert original == before and view is not original
    assert len(view["stdout"]) <= 2000
    assert view["stdout"].startswith("begin") and view["stdout"].endswith("end\n")
    assert view["stdout_log"] == original["stdout_log"]
    assert view["log_view"]["stdout"]["sha256"] == hashlib.sha256(text.encode()).hexdigest()
    options = _comparison_evidence_options(original)
    reference = next(item["id"] for item in options if "AssertionError" in item["text"])
    comparison = {"comparison": "matched", "evidence": reference}
    _validate_comparison_evidence(comparison, original, options)
    assert comparison["evidence"] == "AssertionError: expected two, got one"
    with pytest.raises(ValueError, match="连续原文"):
        _validate_comparison_evidence({"comparison": "matched", "evidence": view["stdout"]}, original, options)


def test_short_logs_are_sent_in_full_and_absent_execution_is_empty():
    value = {"stdout": "actual failure", "stderr": "", "returncode": 1}
    assert model_execution_view(value) == value
    assert model_execution_view(None) == {}
