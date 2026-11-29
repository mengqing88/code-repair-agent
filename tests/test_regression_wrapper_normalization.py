"""W03: bounded AST normalization of a single complete test function wrapper."""
import ast
import json

import pytest

from code_repair.defect_regression import _test_function, generate_regression_test
from code_repair.model_contracts import AmbiguousTestWrapper, normalize_single_test_function
from code_repair.resilience import Fault


PLAIN_BODY = "from target import value\nassert value == 2"
WRAPPER = ("def test_reported_behavior():\n"
           "    from target import value\n"
           "    assert value == 2")


def _response(body):
    return json.dumps({"test_body": body, "question": "",
                       "clarification_required": False, "clarification_reasons": []})


def _model(body):
    return lambda prompt: _response(body)


def test_normalizer_extracts_body_without_executing_source():
    body, unwrapped = normalize_single_test_function(WRAPPER)
    assert unwrapped is True
    assert body == PLAIN_BODY
    plain_body, plain_unwrapped = normalize_single_test_function("  " + PLAIN_BODY + "\n")
    assert plain_unwrapped is False
    assert plain_body == PLAIN_BODY


def test_plain_body_and_single_wrapper_produce_identical_test_code():
    plain = generate_regression_test("value 应为 2", {}, model_call=_model(PLAIN_BODY))
    wrapped = generate_regression_test("value 应为 2", {}, model_call=_model(WRAPPER))

    assert wrapped["test_code"] == plain["test_code"]
    assert "def test_reported_behavior" not in wrapped["test_code"]
    assert "assert value == 2" in wrapped["test_code"]
    tree = ast.parse(wrapped["test_code"])
    assert any(isinstance(node, ast.Assert) for node in ast.walk(tree))
    compile(tree, "test_reported_defect.py", "exec")


@pytest.mark.parametrize("body", [
    "@pytest.mark.parametrize('x', [1])\ndef test_x(x):\n    assert x == 1",
    "def test_x(tmp_path):\n    assert tmp_path",
    "async def test_x():\n    assert True",
    "x = 1\ndef test_x():\n    assert x == 1",
    "def test_x():\n    assert True\ndef test_y():\n    assert True",
    "def helper():\n    def test_x():\n        assert True",
    "def test_x() -> None:\n    assert True",
])
def test_ambiguous_wrappers_are_rejected_by_normalizer(body):
    with pytest.raises(AmbiguousTestWrapper):
        normalize_single_test_function(body)


@pytest.mark.parametrize("body", [
    "@pytest.mark.parametrize('x', [1])\ndef test_x(x):\n    assert x == 1",
    "def test_x(tmp_path):\n    assert tmp_path",
    "async def test_x():\n    assert True",
    "x = 1\ndef test_x():\n    assert x == 1",
])
def test_invalid_wrappers_still_go_through_correction_and_are_rejected(body):
    calls = []

    def model(prompt):
        calls.append(prompt)
        return _response(body)

    with pytest.raises(Fault) as error:
        generate_regression_test("报告", {}, model_call=model)
    assert error.value.code == "schema_invalid"
    assert len(calls) == 11


EMPTY_INNER_WRAPPER = "def test_x():\n    def inner():\n        assert False"


def test_wrapper_with_only_an_inner_definition_still_fails_executable_check():
    function, tree = _test_function(EMPTY_INNER_WRAPPER)
    assert "inner" in function
    assert "assert False" in function

    with pytest.raises(Fault) as error:
        generate_regression_test("报告", {}, model_call=_model(EMPTY_INNER_WRAPPER))
    assert error.value.code == "schema_invalid"


def test_helper_function_next_to_assertions_keeps_original_body_behaviour():
    body = "def helper():\n    return 2\nassert helper() == 2"
    result = generate_regression_test("报告", {}, model_call=_model(body))
    assert "helper()" in result["test_code"]
    assert "def test_reported_defect()" in result["test_code"]
