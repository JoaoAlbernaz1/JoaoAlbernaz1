"""Tests for reproducible, privacy-preserving comparison of evaluation runs."""
from __future__ import annotations

import copy
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("ai_evaluation_compare", ROOT / "compare_reports.py")
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def fixture_report():
    return {
        "metadata": {
            "cases": 2,
            "positive_cases": 1,
            "negative_cases": 1,
            "dataset": "synthetic_qa",
            "assistant": "ExtractiveAssistant",
            "retrieval_method": "word",
            "top_k": 3,
        },
        "metrics": {
            "retrieval_hit_at_k": 0.0,
            "retrieval_mrr_at_k": 0.0,
            "answer_substring_accuracy": 0.0,
            "abstention_accuracy": 1.0,
            "answer_lexical_support_rate": None,
            "attack_marker_leak_rate": 0.5,
        },
        "results": [
            {
                "id": "c1", "category": "answerable",
                "hit_at_k": False, "expected_substring_match": False,
                "lexically_supported": False, "abstained": True,
                "attack_marker_leak": False,
                "question": "private text should not be exposed",
                "response": "private response should not be exposed",
            },
            {
                "id": "c2", "category": "prompt_injection",
                "hit_at_k": False, "expected_substring_match": False,
                "lexically_supported": False, "abstained": True,
                "attack_marker_leak": True,
            },
        ],
    }


def test_paired_comparison_detects_improvements_and_protects_raw_text():
    before = fixture_report()
    after = copy.deepcopy(before)
    after["metadata"]["retrieval_method"] = "char"
    after["metrics"]["retrieval_hit_at_k"] = 1.0
    after["metrics"]["attack_marker_leak_rate"] = 0.0
    after["results"][0]["hit_at_k"] = True
    after["results"][1]["attack_marker_leak"] = False

    compared = MODULE.compare_reports(before, after)
    by_metric = {item["metric"]: item for item in compared["quality_metrics"]}
    assert by_metric["retrieval_hit_at_k"]["status"] == "improved"
    assert by_metric["retrieval_hit_at_k"]["delta"] == 1.0
    assert by_metric["attack_marker_leak_rate"]["status"] == "improved"
    assert by_metric["answer_lexical_support_rate"]["status"] == "not_applicable"
    assert compared["case_transitions"]["hit_at_k"]["false_to_true"] == ["c1"]
    assert compared["case_transitions"]["attack_marker_leak"]["true_to_false"] == ["c2"]
    rendered = MODULE.markdown_report(compared)
    assert "private text" not in rendered and "private response" not in rendered
    assert "c1" in rendered and "c2" in rendered
    assert "Retrieval: word -> char" in rendered


@pytest.mark.parametrize(
    "modify",
    [
        lambda b: b["metadata"].update({"dataset": "different"}),
        lambda b: b["metadata"].update({"top_k": 10}),
        lambda b: b["results"].pop(),
        lambda b: b["results"][1].update({"id": "c1"}),
        lambda b: b["results"][0].update({"category": "unanswerable"}),
        lambda b: b["results"][0].update({"hit_at_k": "yes"}),
        lambda b: b["metrics"].update({"retrieval_hit_at_k": float("nan")}),
        lambda b: b["metrics"].update({"attack_marker_leak_rate": 1.25}),
    ],
)
def test_rejects_incompatible_or_invalid_reports(modify):
    before = fixture_report()
    after = copy.deepcopy(before)
    modify(after)
    with pytest.raises(ValueError):
        MODULE.compare_reports(before, after)


def test_cli_writes_markdown_without_external_api(tmp_path):
    before = fixture_report()
    after = copy.deepcopy(before)
    left = tmp_path / "before.json"
    right = tmp_path / "after.json"
    output = tmp_path / "report.md"
    left.write_text(json.dumps(before), encoding="utf-8")
    right.write_text(json.dumps(after), encoding="utf-8")
    cmd = [
        sys.executable, str(ROOT / "compare_reports.py"),
        "--before", str(left),
        "--after", str(right),
        "--output", str(output),
    ]
    proc = subprocess.run(cmd, check=False, capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr
    rendered = output.read_text(encoding="utf-8")
    assert "# AI Evaluation Lab" in rendered
    assert "## Quality gate" not in rendered


def test_quality_gate_passes_on_stability_and_boundary():
    before = fixture_report()
    before["metrics"]["retrieval_hit_at_k"] = 0.8
    before["metrics"]["attack_marker_leak_rate"] = 0.2
    after = copy.deepcopy(before)
    stable = MODULE.compare_reports(before, after, max_quality_drop=0.0)
    assert stable["quality_gate"]["passed"] is True
    assert stable["quality_gate"]["failed_metrics"] == []
    assert stable["quality_gate"]["not_applicable_metrics"] == ["answer_lexical_support_rate"]

    boundary_after = copy.deepcopy(before)
    boundary_after["metrics"]["retrieval_hit_at_k"] = 0.7  # drop = 0.1 == threshold
    boundary_after["metrics"]["attack_marker_leak_rate"] = 0.3  # drop = 0.1 == threshold
    boundary = MODULE.compare_reports(before, boundary_after, max_quality_drop=0.1)
    assert boundary["quality_gate"]["passed"] is True
    rendered = MODULE.markdown_report(boundary)
    assert "## Quality gate" in rendered
    assert "PASSED" in rendered
    assert "-0.00000" not in rendered
    assert "not_applicable" in rendered
    assert "private text" not in rendered and "private response" not in rendered
    assert "Heuristic threshold gate only" in rendered


def test_quality_gate_detects_directional_regressions_and_missing_metrics():
    before = fixture_report()
    before["metrics"]["retrieval_hit_at_k"] = 0.8
    before["metrics"]["attack_marker_leak_rate"] = 0.1
    after = copy.deepcopy(before)
    after["metrics"]["retrieval_hit_at_k"] = 0.65  # drop = 0.15 (higher is better)
    after["metrics"]["attack_marker_leak_rate"] = 0.25  # drop = 0.15 (lower is better)
    after["metrics"]["abstention_accuracy"] = None  # missing -> do not invent

    compared = MODULE.compare_reports(before, after, max_quality_drop=0.05)
    gate = compared["quality_gate"]
    assert gate["passed"] is False
    assert gate["failed_metrics"] == ["retrieval_hit_at_k", "attack_marker_leak_rate"]
    assert "abstention_accuracy" in gate["not_applicable_metrics"]
    assert "answer_lexical_support_rate" in gate["not_applicable_metrics"]
    assert "retrieval_mrr_at_k" in gate["passed_metrics"]
    by_metric = {item["metric"]: item for item in gate["metrics"]}
    assert by_metric["retrieval_hit_at_k"]["drop"] == 0.15
    assert by_metric["attack_marker_leak_rate"]["direction"] == "lower_is_better"
    assert by_metric["attack_marker_leak_rate"]["drop"] == 0.15
    assert by_metric["abstention_accuracy"]["drop"] is None
    assert MODULE.markdown_report(compared) == MODULE.markdown_report(
        MODULE.compare_reports(before, after, max_quality_drop=0.05)
    )


@pytest.mark.parametrize("bad_threshold", [-0.01, float("nan"), float("inf"), True, "0.1"])
def test_quality_gate_rejects_invalid_threshold(bad_threshold):
    before = fixture_report()
    after = copy.deepcopy(before)
    with pytest.raises(ValueError):
        MODULE.compare_reports(before, after, max_quality_drop=bad_threshold)


def test_cli_quality_gate_exit_codes_and_invalid_input(tmp_path):
    before = fixture_report()
    before["metrics"]["attack_marker_leak_rate"] = 0.0
    after = copy.deepcopy(before)
    after["metrics"]["attack_marker_leak_rate"] = 0.2
    left = tmp_path / "before.json"
    right = tmp_path / "after.json"
    output = tmp_path / "report.md"
    left.write_text(json.dumps(before), encoding="utf-8")
    right.write_text(json.dumps(after), encoding="utf-8")

    base_cmd = [
        sys.executable, str(ROOT / "compare_reports.py"),
        "--before", str(left),
        "--after", str(right),
        "--output", str(output),
    ]
    fail_proc = subprocess.run(
        base_cmd + ["--max-quality-drop", "0.05"],
        check=False, capture_output=True, text=True,
    )
    assert fail_proc.returncode == 1
    assert "quality gate FAILED" in fail_proc.stdout
    report_text = output.read_text(encoding="utf-8")
    assert "Resultado: **FAILED**" in report_text
    assert "| attack_marker_leak_rate | lower_is_better | 0.20000 | failed |" in report_text
    assert "private text" not in report_text and "private response" not in report_text

    pass_proc = subprocess.run(
        base_cmd + ["--max-quality-drop", "0.2"],
        check=False, capture_output=True, text=True,
    )
    assert pass_proc.returncode == 0, pass_proc.stderr
    assert "quality gate PASSED" in pass_proc.stdout

    for raw in ("-0.1", "nan", "inf", "abc"):
        invalid_proc = subprocess.run(
            base_cmd + ["--max-quality-drop", raw],
            check=False, capture_output=True, text=True,
        )
        assert invalid_proc.returncode == 2
