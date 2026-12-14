from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import subprocess
import sys

import pytest

from lib.gap_check_selection import (
    FEASIBILITY_SETUP_JOB, FEASIBILITY_VERDICT_JOB, FeasibilityRun, WorkflowJob,
    select_feasibility_checks,
)
from lib.gap_pr_gates import _evaluate_feasibility
from lib.github_check_runs import CheckRun
from scripts.main_release_feasibility_verdict import verdict


@pytest.mark.parametrize("setup,check,matrix,passed", [
    ("success", "false", "skipped", True),
    ("success", "true", "success", True),
    ("failure", "false", "skipped", False),
    ("cancelled", "false", "skipped", False),
    ("skipped", "false", "skipped", False),
    ("success", "true", "failure", False),
    ("success", "true", "cancelled", False),
    ("success", "true", "skipped", False),
    ("success", "", "skipped", False),
    ("success", "false", "failure", False),
    ("success", "false", "success", False),
])
def test_verdict(setup, check, matrix, passed):
    assert verdict(setup, check, matrix)[0] is passed


@pytest.mark.parametrize("setup,expected_code,message", [
    ("success", 0, "Not applicable"),
    ("failure", 1, "did not succeed"),
])
def test_verdict_cli_writes_summary(tmp_path, setup, expected_code, message):
    summary = tmp_path / "summary.md"
    script = Path(__file__).resolve().parents[1] / "scripts/main_release_feasibility_verdict.py"
    result = subprocess.run([sys.executable, str(script)], env={
        **os.environ, "SETUP_RESULT": setup, "CHECK_RELEASES": "false",
        "MATRIX_RESULT": "skipped", "GITHUB_STEP_SUMMARY": str(summary),
    }, capture_output=True, text=True)
    assert result.returncode == expected_code
    assert message in summary.read_text()
    assert message in result.stdout + result.stderr


def _job(name, conclusion):
    return WorkflowJob(name, "completed", conclusion, None, None)


@pytest.mark.parametrize("verdict_result,workflow_result,expected", [
    ("success", "success", "pass"),
    ("failure", "failure", "fail"),
    ("skipped", "success", "fail"),
    ("cancelled", "cancelled", "fail"),
    ("timed_out", "failure", "fail"),
    ("success", "cancelled", "fail"),
])
@pytest.mark.parametrize("prefix", ["", "Main-to-release feasibility / "])
def test_gap_evaluates_verdict_not_intentional_matrix_skip(verdict_result, workflow_result, expected, prefix):
    now = datetime.now(timezone.utc)
    jobs = (
        _job(FEASIBILITY_SETUP_JOB, "success"),
        _job("main-release-feasibility (${{ matrix.downstream_branch }})", "skipped"),
        _job(FEASIBILITY_VERDICT_JOB, verdict_result),
    )
    run = FeasibilityRun(True, "completed", workflow_result, "abc", jobs)
    checks = [CheckRun(
        id=i, name=prefix + job.name, status=job.status, conclusion=job.conclusion,
        head_sha="abc", html_url=None, details_url=None, external_id=None,
        app_slug="github-actions", app_id=None, started_at=None,
    ) for i, job in enumerate(jobs)]
    assert [item.key for item in select_feasibility_checks(run)] == [FEASIBILITY_VERDICT_JOB]
    result = _evaluate_feasibility(run, check_runs=checks, check_query_error=None,
                                  now=now, deadline=now + timedelta(hours=1))
    assert result.outcome == expected


@pytest.mark.parametrize("missing", [True, False])
@pytest.mark.parametrize("expired", [True, False])
def test_missing_or_running_verdict_remains_blocked(missing, expired):
    now = datetime.now(timezone.utc)
    job = WorkflowJob(FEASIBILITY_VERDICT_JOB, "in_progress", None, None, None)
    run = FeasibilityRun(True, "in_progress", None, "abc", (job,))
    checks = [] if missing else [CheckRun(
        id=1, name=job.name, status=job.status, conclusion=None,
        head_sha="abc", html_url=None, details_url=None, external_id=None,
        app_slug="github-actions", app_id=None, started_at=None,
    )]
    result = _evaluate_feasibility(
        run, check_runs=checks, check_query_error=None, now=now,
        deadline=now + timedelta(hours=-1 if expired else 1),
    )
    assert result.outcome == ("fail" if expired else "pending")


def test_old_workflow_still_requires_setup_and_every_matrix_job():
    jobs = (_job(FEASIBILITY_SETUP_JOB, "success"),
            _job("main-release-feasibility (rhoai-3.6)", "skipped"))
    run = FeasibilityRun(True, "completed", "success", "abc", jobs)
    assert [item.key for item in select_feasibility_checks(run)] == [job.name for job in jobs]
