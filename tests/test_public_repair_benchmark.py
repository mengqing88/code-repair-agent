from dataclasses import replace
from io import BytesIO
import json
import subprocess
from zipfile import ZipFile

import pytest

from evaluation import public_repair_benchmark as benchmark


@pytest.mark.parametrize(("stage", "code", "stdout", "stderr", "expected"), [
    ("baseline", 1, "", benchmark.BUG_MARKER + "\n", "reproduced"),
    ("baseline", 0, benchmark.PASS_MARKER + "\n", "", "not_reproduced"),
    ("baseline", 0, "", "", "probe_or_infrastructure_failure"),
    ("baseline", 1, "", "ImportError: cannot import library", "probe_or_infrastructure_failure"),
    ("baseline", 125, "", benchmark.BUG_MARKER, "probe_or_infrastructure_failure"),
    ("reference", 0, benchmark.PASS_MARKER + "\n", "", "reference_passed"),
    ("reference", 0, "", "", "probe_or_infrastructure_failure"),
    ("reference", 1, "", benchmark.BUG_MARKER, "defect_persists"),
])
def test_probe_requires_explicit_completion_or_defect_evidence(stage, code, stdout, stderr, expected):
    assert benchmark.classify_probe(code, stdout, stderr, stage) == expected


@pytest.mark.parametrize(("code", "stdout", "stderr", "expected"), [
    (0, benchmark.PASS_MARKER + "\n", "", "candidate_passed"),
    (0, "", "", "probe_or_infrastructure_failure"),
    (1, "", benchmark.FAIL_MARKER + "\n", "candidate_failed"),
    (1, "", benchmark.BUG_MARKER + "\n", "candidate_failed"),
    (125, "", benchmark.FAIL_MARKER, "probe_or_infrastructure_failure"),
])
def test_candidate_probe_classification_requires_oracle_marker(code, stdout, stderr, expected):
    assert benchmark.classify_candidate_probe(code, stdout, stderr) == expected


@pytest.mark.parametrize("path", ["tests/test_core.py", "src/config.json"])
def test_candidate_patch_rejects_paths_outside_python_source_tree(path):
    patch = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-old\n+new\n"
    with pytest.raises(benchmark.RepairToolError, match="src/"):
        benchmark.apply_candidate_patch(patch, workspace=None)


def test_candidate_patch_applies_only_after_scope_validation(tmp_path):
    workspace = tmp_path / "workspace"
    source = workspace / "src" / "sample.py"
    source.parent.mkdir(parents=True)
    source.write_text("answer = 1\n", encoding="utf-8")
    subprocess.run(["git", "init", "--quiet", str(workspace)], check=True)
    patch = ("--- a/src/sample.py\n+++ b/src/sample.py\n@@ -1 +1 @@\n"
             "-answer = 1\n+answer = 2\n")

    result = benchmark.apply_candidate_patch(patch, workspace)

    assert result["paths"] == ["src/sample.py"]
    assert source.read_text(encoding="utf-8") == "answer = 2\n"


def test_candidate_is_scored_on_a_copy_only_after_admission(tmp_path, monkeypatch):
    case_id = "attrs-1513"
    baseline = tmp_path / "baseline"
    original = baseline / "src" / "sample.py"
    original.parent.mkdir(parents=True)
    original.write_text("answer = 1\n", encoding="utf-8")
    candidate = tmp_path / "candidate.diff"
    candidate.write_bytes(b"--- a/src/sample.py\r\n+++ b/src/sample.py\r\n@@ -1 +1 @@\r\n-answer = 1\r\n+answer = 2\r\n")
    oracle = tmp_path / "oracle.py"

    def observe(source, mounted_oracle, stage):
        assert mounted_oracle == oracle
        assert stage == "candidate"
        assert (source / "sample.py").read_text(encoding="utf-8") == "answer = 2\n"
        return {"category": "candidate_passed"}

    monkeypatch.setattr(benchmark, "probe", observe)
    assert benchmark.score_candidate(case_id, None, baseline, oracle, tmp_path, True)["category"] == "candidate_not_provided"
    blocked = benchmark.score_candidate(case_id, candidate, baseline, oracle, tmp_path, False)
    assert blocked["reason"] == "public_defect_benchmark_not_admitted"
    assert not (tmp_path / "candidate-work").exists()

    result = benchmark.score_candidate(case_id, candidate, baseline, oracle, tmp_path, True)

    assert result["category"] == "candidate_passed"
    assert result["diff_sha256"] == benchmark.sha256(candidate.read_bytes())
    assert result["workflow_evaluated"] is result["reviewable"] is False
    assert original.read_text(encoding="utf-8") == "answer = 1\n"


def test_source_scale_counts_only_admitted_python_sources(tmp_path):
    snapshot = tmp_path / "snapshot"
    (snapshot / "src" / "pkg").mkdir(parents=True)
    (snapshot / "src" / "pkg" / "core.py").write_text("value = 1\n\n# comment\n", encoding="utf-8")
    (snapshot / "src" / "ignored.txt").write_text("not python\n", encoding="utf-8")
    (snapshot / "tests").mkdir()
    (snapshot / "tests" / "test_core.py").write_text("assert True\n", encoding="utf-8")
    (snapshot / "LICENSE").write_text("license", encoding="utf-8")

    scale = benchmark.source_scale(snapshot)

    assert scale["file_count"] == 1
    assert scale["physical_lines"] == 3
    assert scale["nonblank_lines"] == 2
    assert scale["tier"] == "small"
    assert scale["rule"] == benchmark.SCALE_RULE
    assert benchmark.source_scale(snapshot)["fingerprint_sha256"] == scale["fingerprint_sha256"]
    (snapshot / "src" / "pkg" / "core.py").write_text("value = 2\n\n# comment\n", encoding="utf-8")
    assert benchmark.source_scale(snapshot)["fingerprint_sha256"] != scale["fingerprint_sha256"]


@pytest.mark.parametrize(("files", "lines", "expected"), [
    (17, 12_674, "small"),
    (99, 50_000, "small"),
    (100, 9_999, "small"),
    (100, 10_000, "medium"),
    (499, 50_000, "medium"),
    (500, 49_999, "medium"),
    (500, 50_000, "large"),
])
def test_scale_tier_requires_both_file_and_line_thresholds(files, lines, expected):
    assert benchmark.scale_tier(files, lines) == expected


@pytest.mark.parametrize(("categories", "stage", "consistent", "category"), [
    (["reproduced", "reproduced"], "baseline", True, "reproduced"),
    (["reproduced", "not_reproduced"], "baseline", False, "not_reproduced"),
    (["reference_passed", "probe_or_infrastructure_failure"], "reference", False,
     "probe_or_infrastructure_failure"),
    (["reference_passed", "reference_passed"], "reference", True, "reference_passed"),
])
def test_repeat_stage_admits_only_when_every_probe_agrees(tmp_path, monkeypatch, categories, stage,
                                                          consistent, category):
    results = iter(categories)
    monkeypatch.setattr(benchmark, "probe", lambda source, oracle, observed: {"category": next(results)})

    observed = benchmark.repeat_stage(tmp_path, tmp_path / "oracle.py", stage, 2)

    assert observed["consistent"] is consistent
    assert observed["category"] == category
    assert observed["expected_category"] == benchmark.STAGE_EXPECTED[stage]
    assert [run["category"] for run in observed["runs"]] == categories
    assert observed["upstream_full_suite_run"] is False


def _fake_snapshot(case, version, destination):
    source = destination / "src" / "sample.py"
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("value = 1\n", encoding="utf-8")


def test_run_records_scale_and_repeats_and_blocks_inconsistent_admission(tmp_path, monkeypatch):
    monkeypatch.setattr(benchmark, "snapshot", _fake_snapshot)
    outcomes = {"baseline": ["reproduced", "reproduced"],
                "reference": ["reference_passed", "reference_passed"]}
    calls = []

    def observe(source, oracle, stage):
        calls.append(stage)
        return {"category": outcomes[stage].pop(0)}

    monkeypatch.setattr(benchmark, "probe", observe)

    output = tmp_path / "admitted"
    assert benchmark.run(output, ["attrs-1513"]) is True
    report = json.loads((output / "report.json").read_text(encoding="utf-8"))
    case = report["cases"]["attrs-1513"]
    assert case["admitted"] is True
    assert case["scale_tier"] == "small"
    assert case["scale"]["baseline"]["file_count"] == 1
    assert case["stages"]["baseline"]["repeats"] == 2
    assert case["stages"]["baseline"]["consistent"] is True
    assert case["stages"]["baseline"]["preparation_seconds"] >= 0
    assert case["resource_peak"]["observed"] is False
    assert report["repeat_policy"]["repeats"] == 2
    assert calls.count("baseline") == calls.count("reference") == 2

    outcomes.update(baseline=["reproduced", "not_reproduced"],
                    reference=["reference_passed", "reference_passed"])
    blocked = tmp_path / "blocked"
    assert benchmark.run(blocked, ["attrs-1513"]) is False
    blocked_case = json.loads(
        (blocked / "report.json").read_text(encoding="utf-8"))["cases"]["attrs-1513"]
    assert blocked_case["admitted"] is False
    assert blocked_case["stages"]["baseline"]["consistent"] is False
    assert blocked_case["candidate"]["category"] == "candidate_not_provided"


def test_run_rejects_admission_with_fewer_than_two_repeats(tmp_path):
    with pytest.raises(ValueError, match="at least 2 repeats"):
        benchmark.run(tmp_path / "unused", ["attrs-1513"], repeats=1)
    assert not (tmp_path / "unused").exists()


def test_snapshot_keeps_only_python_sources_and_license(tmp_path, monkeypatch):
    archive = BytesIO()
    with ZipFile(archive, "w") as contents:
        contents.writestr("sample-revision/LICENSE", "license")
        contents.writestr("sample-revision/src/sample/core.py", "answer = 42\n")
        contents.writestr("sample-revision/tests/test_core.py", "upstream test")
    data = archive.getvalue()
    case = replace(benchmark.CASES["attrs-1513"], repository="example/sample")
    monkeypatch.setattr(benchmark, "fetch", lambda url: data)

    destination = tmp_path / "snapshot"
    with pytest.raises(ValueError, match="SHA-256 mismatch"):
        benchmark.snapshot(case, ("revision", "wrong"), destination)
    assert not destination.exists()
    benchmark.snapshot(case, ("revision", benchmark.sha256(data)), destination)
    assert (destination / "LICENSE").read_text() == "license"
    assert (destination / "src/sample/core.py").read_text() == "answer = 42\n"
    assert not (destination / "tests").exists()
