"""Unit tests for GAP Leader failure summary reporter."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

from scripts import gap_failure_reporter as fr


# Report the explicit stable-branch restriction as the reason for closure.
def test_extract_close_reason_stable_restriction() -> None:
    comments = [
        {"body": "unrelated"},
        {
            "body": (
                "🚫 **PRs targeting `stable` are not allowed in this repo.**\n\n"
                "Please retarget your PR to `dev`.\n"
            )
        },
    ]
    reason = fr.extract_close_reason_from_comments(comments)
    assert reason is not None
    assert "stable" in reason.lower()
    assert "not allowed" in reason.lower()


# A generated summary marker alone must not be mistaken for a closure reason.
def test_extract_close_reason_ignores_summary_marker() -> None:
    comments = [
        {
            "body": fr.SUMMARY_MARKER
            + "\nPRs targeting `stable` are not allowed in this repo."
        }
    ]
    assert fr.extract_close_reason_from_comments(comments) is None


# Closed children remain reportable even when their stored status says success.
def test_should_report_closed_even_if_success_status() -> None:
    assert fr.should_report_child(state_status="success", pr_state="closed") is True
    assert fr.should_report_child(state_status="success", pr_state="open") is False
    assert fr.should_report_child(state_status="build-failure", pr_state="open") is True
    assert fr.should_report_child(state_status="build-pending", pr_state="open") is True


# Only completed failing pull-request builds should contribute diagnostic links.
def test_fetch_failed_links_checks_only_on_pull_request(monkeypatch) -> None:
    """Link completed failures with on-pull-request; drop on-push and success."""
    from lib.github_check_runs import CheckRun

    runs = [
        CheckRun(
            id=2,
            name="Konflux / odh-foo-on-pull-request-9",
            status="completed",
            conclusion="failure",
            head_sha="abc",
            html_url="https://github.com/acme/r/runs/2",
            details_url=(
                "https://konflux-ui.example/ns/t/pipelinerun/odh-foo-on-pull-request-9-abc"
            ),
            external_id=None,
            app_slug="konflux-internal-p02",
            app_id=None,
            started_at=None,
        ),
        CheckRun(
            id=3,
            name="Konflux / odh-foo-on-push",
            status="completed",
            conclusion="failure",
            head_sha="abc",
            html_url="https://github.com/acme/r/runs/3",
            details_url="https://konflux-ui.example",
            external_id=None,
            app_slug="konflux-internal-p02",
            app_id=None,
            started_at=None,
        ),
        CheckRun(
            id=4,
            name="Konflux / odh-bar-on-pull-request-9",
            status="completed",
            conclusion="success",
            head_sha="abc",
            html_url="https://github.com/acme/r/runs/4",
            details_url=(
                "https://konflux-ui.example/ns/t/pipelinerun/odh-bar-on-pull-request-9-abc"
            ),
            external_id=None,
            app_slug="konflux-internal-p02",
            app_id=None,
            started_at=None,
        ),
        CheckRun(
            id=5,
            name="Konflux / odh-baz-on-pull-request-9",
            status="in_progress",
            conclusion=None,
            head_sha="abc",
            html_url="https://github.com/acme/r/runs/5",
            details_url=(
                "https://konflux-ui.example/ns/t/pipelinerun/odh-baz-on-pull-request-9-abc"
            ),
            external_id=None,
            app_slug="konflux-internal-p02",
            app_id=None,
            started_at=None,
        ),
    ]

    monkeypatch.setattr(fr, "list_check_runs", lambda *a, **k: runs)

    links = fr.fetch_failed_build_check_links(
        "acme",
        "r",
        "abc",
        pr={"number": 9, "headRefOid": "abc"},
        gh_runner=lambda _args: "",
    )
    assert len(links) == 1
    assert links[0].name == "Konflux / odh-foo-on-pull-request-9"
    assert "pipelinerun" in links[0].url


# Ignore push builds and successful checks when selecting failed-build links.
def test_select_failed_build_checks_on_pull_request_only() -> None:
    runs = [
        {
            "name": "Red Hat Konflux / conforma-registry-rhoai-prod / odh-foo",
            "status": "completed",
            "conclusion": "failure",
            "details_url": "https://konflux.example/application-pipeline",
            "html_url": "https://github.com/acme/r/runs/1",
            "app": {"slug": "konflux-internal-p02"},
        },
        {
            "name": "Konflux Production Internal / odh-foo-on-push",
            "status": "completed",
            "conclusion": "failure",
            "details_url": "https://konflux-ui.example",
            "html_url": "https://github.com/acme/r/runs/9",
            "app": {"slug": "konflux-internal-p02"},
        },
        {
            "name": "Konflux Production Internal / odh-foo-on-pull-request-1",
            "status": "completed",
            "conclusion": "failure",
            "details_url": (
                "https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-on-pull-request-1-abc"
            ),
            "html_url": "https://github.com/acme/r/runs/2",
            "app": {"slug": "konflux-internal-p02"},
        },
        {
            "name": "Konflux Production Internal / odh-bar-on-pull-request-1",
            "status": "completed",
            "conclusion": "cancelled",
            "details_url": (
                "https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-bar-on-pull-request-1-abc"
            ),
            "html_url": "https://github.com/acme/r/runs/3",
            "app": {"slug": "konflux-internal-p02"},
        },
        {
            "name": "github-actions / something",
            "status": "completed",
            "conclusion": "failure",
            "details_url": "https://github.com/acme/r/actions/1",
            "app": {"slug": "github-actions"},
        },
    ]
    links = fr.select_failed_build_checks(runs, limit=5)
    assert len(links) == 1
    assert links[0].conclusion == "failure"
    assert "pipelinerun" in links[0].url
    assert "on-pull-request" in links[0].name


# List each failing component with bold name; no repo#PR prefix (shown in separate columns).
def test_format_build_failure_reason_matches_links() -> None:
    links = (
        fr.BuildCheckLink(
            name="Konflux / odh-foo-on-pull-request-9",
            conclusion="failure",
            url="https://example/pipelinerun/a",
        ),
        fr.BuildCheckLink(
            name="Konflux / odh-bar-on-pull-request-9",
            conclusion="failure",
            url="https://example/pipelinerun/b",
        ),
    )
    reason = fr.format_build_failure_reason("acme/r", 9, links)
    assert reason == (
        "**odh-foo-on-pull-request-9**: failure<br>**odh-bar-on-pull-request-9**: failure"
    )
    # Empty links → empty string; Status column already shows "build-failure".
    assert fr.format_build_failure_reason("acme/r", 9, ()) == ""


# Replace unexpanded feasibility expressions with readable explanations, preserving other
# reasons.
def test_humanize_merge_failure_reason_rewrites_unexpanded_feasibility_skip() -> None:
    raw = (
        "merge-failure: main-release-feasibility "
        "(${{ matrix.downstream_branch }}) concluded skipped"
    )
    out = fr.humanize_merge_failure_reason(raw)
    assert out.startswith("merge-failure:")
    assert "main-to-release feasibility failed" in out
    assert "automerge disabled" in out
    assert "${{" not in out
    # Non-feasibility / already-clear reasons stay untouched.
    assert fr.humanize_merge_failure_reason("merge-failure: conflict") == (
        "merge-failure: conflict"
    )
    assert fr.humanize_merge_failure_reason(
        "merge-failure: main-release-feasibility (rhoai-2.25) concluded failure"
    ).endswith("concluded failure")


# Fall back to the GitHub run page when no more specific build link is available.
def test_check_run_link_falls_back_to_github_html_url() -> None:
    url = fr._check_run_link(
        {
            "details_url": "https://konflux-ui.apps.example.com",
            "html_url": "https://github.com/acme/r/runs/123",
        }
    )
    assert url == "https://github.com/acme/r/runs/123"


# Display the build name as the link label rather than repeating its long URL.
def test_format_build_links_cell_is_name_only() -> None:
    cell = fr.format_build_links_cell(
        [
            fr.BuildCheckLink(
                name="Konflux Production Internal / odh-foo-on-pull-request-9",
                conclusion="failure",
                url="https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-9-abc",
            )
        ]
    )
    assert cell == (
        "[odh-foo-on-pull-request-9]"
        "(https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-9-abc)"
    )


# Render the summary marker and table with navigable child-PR and build links.
def test_render_summary_markdown_table() -> None:
    rows = [
        fr.ChildFailureRow(
            repo="kuberay",
            pr_url="https://github.com/acme/kuberay/pull/1",
            pr_number=1,
            state_status="build-failure",
            pr_state="closed",
            merged=False,
            reason="CLOSED (not merged) — PRs targeting stable are not allowed",
            build_links=(
                fr.BuildCheckLink(
                    name="Konflux Production Internal / odh-kuberay-on-pull-request-1",
                    conclusion="cancelled",
                    url="https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-kuberay-1",
                ),
            ),
        ),
        fr.ChildFailureRow(
            repo="ml-metadata",
            pr_url="https://github.com/acme/ml-metadata/pull/2",
            pr_number=2,
            state_status="build-failure",
            pr_state="open",
            merged=False,
            reason="ml-metadata#2 build-failure: odh-mlmd concluded failure",
            build_links=(),
        ),
    ]
    body = fr.render_summary_markdown(
        rows,
        leader_pr_url="https://github.com/acme/gap/pull/9",
        generated_at="2026-11-04 10:00:00 UTC",
    )
    assert fr.SUMMARY_MARKER in body
    assert "| Repo | PR | State status | PR state | Reason | Build links |" in body
    assert "[#1](https://github.com/acme/kuberay/pull/1)" in body
    assert (
        "[odh-kuberay-on-pull-request-1](https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-kuberay-1)"
        in body
    )


# Tracking links must be current; standalone refreshes must not reuse stale incident links.
def test_tracking_column_standalone_and_creator_only_refresh(monkeypatch, tmp_path):
    row = fr.ChildFailureRow("repo", "https://github.com/acme/repo/pull/1", 1,
                             "build-failure", "open", False, "failed")
    tracking = {"status": "checked", "channel": "C0883L8FARE", "rows": {row.pr_url: [
        {"component": "cpu", "status": "slack_pending", "jira_key": "RHAI-1"},
        {"component": "gpu", "status": "confirmed", "jira_key": "RHAI-2",
         "slack_url": "https://redhat-internal.slack.com/archives/C0883L8FARE/p123000001"}]}}
    leader = "https://github.com/acme/gap/pull/9"
    body = fr.render_summary_markdown([row], leader_pr_url=leader, tracking=tracking)
    assert "| Jira / Slack |" in body and "cpu: [RHAI-1]" in body
    assert "gpu: [RHAI-2]" in body and "<br>" in body
    captured = []
    monkeypatch.setattr(fr, "list_issue_comments", lambda *a, **kw: [{"id": 1, "body": body}])
    monkeypatch.setattr(fr, "upsert_leader_summary_comment", lambda url, content, **kw: captured.append(content) or (1, False, True))
    fr.publish_creator_outcomes(leader, [], gh_runner=lambda a: "")
    assert body.rstrip() in captured[-1]  # Existing build table/links unchanged.
    monkeypatch.setattr(fr, "load_state", lambda path: {"pull-requests": []})
    monkeypatch.setattr(fr, "resolve_state_file", lambda **kw: tmp_path / "state.json")
    monkeypatch.setattr(fr, "collect_rows_from_state", lambda *a, **kw: [row])
    result = fr.report_for_leader(leader_pr_url=leader, repo_root=tmp_path,
                                  gh_runner=lambda a: "")
    assert "Not checked" in result.body and "RHAI-1" not in result.body
    unavailable = fr.report_for_leader(leader_pr_url=leader, repo_root=tmp_path,
                                       gh_runner=lambda a: "", tracking={"status": "unavailable"})
    assert "Unavailable" in unavailable.body and "No confirmed registry match" not in unavailable.body


# Healthy/unknown sibling observations must not produce registry-match warnings.
def test_tracking_summary_omits_expected_empty_matches(tmp_path):
    from gap_notification_fakes import Jira, Slack, observation
    from lib.gap_notifications.dispatch_incidents import Dispatcher, Ledger
    from lib.gap_notifications.lookup_tools import project_tracking

    pr = "https://github.com/acme/repo/pull/1"
    observations = [observation(status=status, component=name, oid=name, evidence={"pr_url": pr})
                    for name, status in [("failed", "failure"), ("healthy", "success"),
                                         ("unresolved", "unknown")]]
    jira = Jira()
    Dispatcher(Ledger(tmp_path / "journal"), jira, Slack(), trial_id="trial").run(observations)
    tracking = project_tracking(observations, jira, trial_id="trial")
    row = fr.ChildFailureRow("repo", pr, 1, "build-failure", "open", False, "failed")
    body = fr.render_summary_markdown([row], leader_pr_url="https://github.com/acme/gap/pull/9",
                                      tracking=tracking)
    assert "failed: [RHAI-1]" in body and "[Slack thread]" in body
    assert "No confirmed registry match" not in body
    assert "healthy:" not in body and "unresolved:" not in body


# Locate the existing managed summary by its marker rather than unrelated comments.
def test_find_summary_comment() -> None:
    comments = [
        {"id": 1, "body": "hello"},
        {"id": 2, "body": f"{fr.SUMMARY_MARKER}\nold table"},
    ]
    found = fr.find_summary_comment(comments)
    assert found is not None
    assert found["id"] == 2


# Refresh the managed summary in place instead of creating another comment.
def test_upsert_updates_existing_comment() -> None:
    def gh(args: list[str]) -> str:
        joined = " ".join(args)
        if "--paginate" in args and "comments" in joined and "-X" not in args:
            return json.dumps([{"id": 55, "body": f"{fr.SUMMARY_MARKER}\nold"}])
        if "PATCH" in args:
            assert "--input" in args
            path = args[args.index("--input") + 1]
            payload = json.loads(Path(path).read_text(encoding="utf-8"))
            assert fr.SUMMARY_MARKER in payload["body"]
            assert "new table" in payload["body"]
            return json.dumps({"id": 55})
        raise AssertionError(f"unexpected gh args: {args}")

    comment_id, created, updated = fr.upsert_leader_summary_comment(
        "https://github.com/acme/gap/pull/9",
        f"{fr.SUMMARY_MARKER}\nnew table",
        dry_run=False,
        gh_runner=gh,
    )
    assert comment_id == 55
    assert created is False
    assert updated is True


# Create a managed summary only when no existing summary can be found.
def test_upsert_creates_when_missing() -> None:
    def gh(args: list[str]) -> str:
        if "--paginate" in args:
            return "[]"
        if "POST" in args:
            return json.dumps({"id": 99})
        raise AssertionError(args)

    comment_id, created, updated = fr.upsert_leader_summary_comment(
        "https://github.com/acme/gap/pull/9",
        f"{fr.SUMMARY_MARKER}\ntable",
        dry_run=False,
        gh_runner=gh,
    )
    assert comment_id == 99
    assert created is True
    assert updated is False


# A dry run may describe a prospective summary but must not mutate comments.
def test_upsert_dry_run_no_mutate() -> None:
    def gh(args: list[str]) -> str:
        if "--paginate" in args:
            return "[]"
        raise AssertionError("dry-run must not mutate")

    comment_id, created, updated = fr.upsert_leader_summary_comment(
        "https://github.com/acme/gap/pull/9",
        f"{fr.SUMMARY_MARKER}\ntable",
        dry_run=True,
        gh_runner=gh,
    )
    assert comment_id is None
    assert created is True
    assert updated is False


# --- Change 1: build retries are decoupled from merge feasibility ---


# Change 2: pending build duration is reported in the summary reason.
def test_pending_build_duration_in_reason(monkeypatch) -> None:
    """Pending builds show how long they have been queued."""
    from datetime import timedelta
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    created_at = (datetime.now(timezone.utc) - timedelta(hours=3, minutes=45)).isoformat()
    entry = {
        "repo": "acme/my-repo",
        "pr-url": "https://github.com/acme/my-repo/pull/42",
        "pr-status": "build-pending",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/my-repo",
            "pr": 42,
            "head-sha": "a" * 40,
            "pr-state": "OPEN",
            "runs": [
                {
                    "component": "odh-widget",
                    "status": "pending",
                    "head_sha": "a" * 40,
                    "created_at": created_at,
                    "url": "",
                    "name": "odh-widget-on-pull-request",
                    "uid": "uid1",
                    "namespace": "rhoai-tenant",
                    "pipeline_name": "odh-widget-on-pull-request",
                    "reason": "",
                    "completed_at": "",
                    "message": "",
                },
            ],
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 42, "headRefOid": "a" * 40, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    # The reason should include the duration string.
    assert "3h" in row.reason
    assert "pending" in row.reason


# Change 2: short pending duration shows minutes only.
def test_pending_build_duration_minutes_only(monkeypatch) -> None:
    from datetime import timedelta
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    created_at = (datetime.now(timezone.utc) - timedelta(minutes=12)).isoformat()
    entry = {
        "repo": "acme/my-repo",
        "pr-url": "https://github.com/acme/my-repo/pull/42",
        "pr-status": "build-pending",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/my-repo",
            "pr": 42,
            "head-sha": "a" * 40,
            "pr-state": "OPEN",
            "runs": [
                {
                    "component": "odh-widget",
                    "status": "queued",
                    "head_sha": "a" * 40,
                    "created_at": created_at,
                    "url": "",
                    "name": "odh-widget-on-pull-request",
                    "uid": "uid1",
                    "namespace": "rhoai-tenant",
                    "pipeline_name": "odh-widget-on-pull-request",
                    "reason": "",
                    "completed_at": "",
                    "message": "",
                },
            ],
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 42, "headRefOid": "a" * 40, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    assert "12m pending" in row.reason


# Change 2: _format_pending_duration unit tests.
def test_format_pending_duration_hours() -> None:
    from datetime import timedelta
    created = (datetime.now(timezone.utc) - timedelta(hours=5, minutes=30)).isoformat()
    result = fr._format_pending_duration(created)
    assert result == "5h 30m pending"


def test_format_pending_duration_minutes() -> None:
    from datetime import timedelta
    created = (datetime.now(timezone.utc) - timedelta(minutes=7)).isoformat()
    result = fr._format_pending_duration(created)
    assert result == "7m pending"


def test_format_pending_duration_missing() -> None:
    assert fr._format_pending_duration("") == "pending"
    assert fr._format_pending_duration(None) == "pending"


# Change 3a: build_links populated with failing Konflux run URLs for build-failure.
def test_build_links_populated_for_build_failure_with_konflux_evidence(monkeypatch) -> None:
    """build-failure rows with Konflux evidence include failing PipelineRun links."""
    import os
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    monkeypatch.setenv("KONFLUX_UI_URL", "https://konflux-ui.example")
    head = "b" * 40
    entry = {
        "repo": "acme/repo",
        "pr-url": "https://github.com/acme/repo/pull/5",
        "pr-status": "build-failure",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/repo",
            "pr": 5,
            "head-sha": head,
            "pr-state": "OPEN",
            "runs": [
                {
                    "component": "odh-foo",
                    "status": "failure",
                    "head_sha": head,
                    "url": "https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-pr5-abc",
                    "name": "odh-foo-on-pull-request",
                    "uid": "uid1",
                    "namespace": "rhoai-tenant",
                    "pipeline_name": "odh-foo-on-pull-request",
                    "reason": "PipelineRunTimeout",
                    "completed_at": "",
                    "message": "",
                    "created_at": "",
                },
            ],
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 5, "headRefOid": head, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    assert len(row.build_links) == 1
    assert "pipelinerun" in row.build_links[0].url
    assert row.build_links[0].conclusion == "failure"


# Change 3b: merge-failure rows include the feasibility workflow URL.
def test_build_links_populated_for_merge_failure_with_feasibility_url(monkeypatch) -> None:
    """merge-failure rows include the failing feasibility check URL in build_links."""
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    head = "c" * 40
    entry = {
        "repo": "acme/repo",
        "pr-url": "https://github.com/acme/repo/pull/7",
        "pr-status": "merge-failure",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/repo",
            "pr": 7,
            "head-sha": head,
            "pr-state": "OPEN",
            "gate-reason": "merge-failure: main-release-feasibility (rhoai-3.0) concluded failure",
            "runs": [],
        },
        "merge-observations": {
            "schema": 1,
            "feasibility": {
                "status": "failure",
                "url": "https://github.com/acme/repo/actions/runs/12345",
                "conclusion": "failure",
            },
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 7, "headRefOid": head, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    assert len(row.build_links) >= 1
    feas = row.build_links[0]
    assert feas.name == "Main-to-release feasibility"
    assert "actions/runs" in feas.url


# Change 3b: merge-failure without Konflux also gets feasibility link.
def test_build_links_merge_failure_non_konflux_feasibility(monkeypatch) -> None:
    """Non-Konflux merge-failure rows also get the feasibility URL."""
    monkeypatch.setattr(fr, "build_status_source", lambda: "github")
    head = "d" * 40
    entry = {
        "repo": "acme/repo",
        "pr-url": "https://github.com/acme/repo/pull/8",
        "pr-status": "merge-failure",
        "merge-observations": {
            "schema": 1,
            "feasibility": {
                "status": "failure",
                "url": "https://github.com/acme/repo/actions/runs/99999",
                "conclusion": "failure",
            },
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 8, "headRefOid": head, "mergedAt": None,
    })
    monkeypatch.setattr(fr, "fetch_gap_status_description", lambda *a, **kw: "merge-failure: feasibility failed")
    row = fr.build_child_row(entry, gh_runner=lambda _: "")
    assert row is not None
    assert len(row.build_links) == 1
    assert row.build_links[0].name == "Main-to-release feasibility"
    assert "actions/runs/99999" in row.build_links[0].url


# _feasibility_check_link returns None when no merge-observations are present.
def test_feasibility_check_link_missing_observations() -> None:
    assert fr._feasibility_check_link({}) is None
    assert fr._feasibility_check_link({"merge-observations": {}}) is None
    assert fr._feasibility_check_link({
        "merge-observations": {"feasibility": {"status": "unknown"}},
    }) is None


def test_feasibility_check_link_present() -> None:
    link = fr._feasibility_check_link({
        "merge-observations": {
            "feasibility": {
                "status": "failure",
                "url": "https://github.com/acme/r/actions/runs/555",
                "conclusion": "failure",
            },
        },
    })
    assert link is not None
    assert link.name == "Main-to-release feasibility"
    assert link.url == "https://github.com/acme/r/actions/runs/555"


# --- Multi-cluster URL acceptance tests ---

_P02_HOST = "konflux-ui.apps.stone-prod-p02.hjvn.p1.openshiftapps.com"
_P01_HOST = "konflux-ui.apps.stone-prod-p01.wcfb.p1.openshiftapps.com"


def _make_evidence(host: str, head: str) -> dict:
    """Build minimal Konflux evidence with one failing run on the given host."""
    return {
        "runs": [
            {
                "component": "odh-comp",
                "status": "failure",
                "head_sha": head,
                "url": f"https://{host}/ns/rhoai-tenant/pipelinerun/odh-comp-abc",
                "name": "odh-comp-on-pull-request",
            },
        ],
    }


def test_verified_konflux_run_links_accepts_p02_url(monkeypatch) -> None:
    """P02 URLs are accepted without any KONFLUX_UI_URL env var."""
    monkeypatch.delenv("KONFLUX_UI_URL", raising=False)
    head = "a" * 40
    evidence = _make_evidence(_P02_HOST, head)
    links = fr._verified_konflux_run_links(evidence, head)
    assert len(links) == 1
    assert _P02_HOST in links[0].url


def test_verified_konflux_run_links_accepts_p01_url(monkeypatch) -> None:
    """P01 URLs are accepted without any KONFLUX_UI_URL env var."""
    monkeypatch.delenv("KONFLUX_UI_URL", raising=False)
    head = "b" * 40
    evidence = _make_evidence(_P01_HOST, head)
    links = fr._verified_konflux_run_links(evidence, head)
    assert len(links) == 1
    assert _P01_HOST in links[0].url


def test_verified_konflux_run_links_rejects_untrusted_host(monkeypatch) -> None:
    """URLs from an untrusted host are rejected even with valid paths."""
    monkeypatch.delenv("KONFLUX_UI_URL", raising=False)
    head = "c" * 40
    evidence = _make_evidence("evil.example.com", head)
    links = fr._verified_konflux_run_links(evidence, head)
    assert len(links) == 0


def test_verified_konflux_run_links_env_var_adds_to_trusted_set(monkeypatch) -> None:
    """KONFLUX_UI_URL adds to the trusted set; P01 and P02 remain accepted."""
    monkeypatch.setenv("KONFLUX_UI_URL", "https://konflux-ui.custom.example")
    head = "d" * 40
    # Custom host accepted
    evidence_custom = _make_evidence("konflux-ui.custom.example", head)
    links_custom = fr._verified_konflux_run_links(evidence_custom, head)
    assert len(links_custom) == 1
    assert "konflux-ui.custom.example" in links_custom[0].url
    # P02 still accepted alongside custom
    evidence_p02 = _make_evidence(_P02_HOST, head)
    links_p02 = fr._verified_konflux_run_links(evidence_p02, head)
    assert len(links_p02) == 1
    assert _P02_HOST in links_p02[0].url
    # P01 still accepted alongside custom
    evidence_p01 = _make_evidence(_P01_HOST, head)
    links_p01 = fr._verified_konflux_run_links(evidence_p01, head)
    assert len(links_p01) == 1
    assert _P01_HOST in links_p01[0].url


# --- Build links fallback for missing / non-verified builds ---


def test_build_failure_fallback_missing_builds_show_descriptive_text(monkeypatch) -> None:
    """build-failure rows with only 'missing' status show 'no builds triggered' text."""
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    monkeypatch.setenv("KONFLUX_UI_URL", "https://konflux-ui.example")
    head = "e" * 40
    entry = {
        "repo": "acme/ai-gateway",
        "pr-url": "https://github.com/acme/ai-gateway/pull/10",
        "pr-status": "build-failure",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/ai-gateway",
            "pr": 10,
            "head-sha": head,
            "pr-state": "OPEN",
            "runs": [
                {
                    "component": "odh-ai-gateway",
                    "status": "missing",
                    "head_sha": head,
                    "url": "",
                    "name": "",
                    "uid": "",
                    "namespace": "",
                    "pipeline_name": "",
                    "reason": "No matching current-head Konflux PipelineRun found",
                    "completed_at": "",
                    "message": "",
                    "created_at": "",
                    "retry": {
                        "status": "retry-exhausted",
                        "retrigger_count": 3,
                        "reason": "Three automatic retries already used for this component and SHA",
                    },
                },
            ],
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 10, "headRefOid": head, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    assert len(row.build_links) == 1
    assert "no builds triggered" in row.build_links[0].name
    assert row.build_links[0].url == ""
    # The cell renders as plain text, not "—".
    cell = fr.format_build_links_cell(row.build_links)
    assert cell != "—"
    assert "no builds triggered" in cell


def test_build_failure_fallback_failed_with_unverified_url(monkeypatch) -> None:
    """Failed builds whose URL doesn't pass strict validation show text-only entries."""
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    monkeypatch.setenv("KONFLUX_UI_URL", "https://konflux-ui.example")
    head = "f" * 40
    entry = {
        "repo": "acme/modelexpress",
        "pr-url": "https://github.com/acme/modelexpress/pull/3",
        "pr-status": "build-failure",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/modelexpress",
            "pr": 3,
            "head-sha": head,
            "pr-state": "OPEN",
            "runs": [
                {
                    "component": "odh-modelexpress",
                    "status": "failure",
                    "head_sha": head,
                    # Different host — strict validation rejects this.
                    "url": "https://other-konflux.example/ns/rhoai-tenant/pipelinerun/odh-modelexpress-pr3-abc",
                    "name": "odh-modelexpress-on-pull-request",
                    "uid": "uid-m1",
                    "namespace": "rhoai-tenant",
                    "pipeline_name": "odh-modelexpress-on-pull-request",
                    "reason": "PipelineRunTimeout",
                    "completed_at": "",
                    "message": "",
                    "created_at": "",
                },
            ],
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 3, "headRefOid": head, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    # Fallback shows text-only entry (no URL) — untrusted hosts must not become links.
    assert len(row.build_links) == 1
    assert row.build_links[0].url == ""
    assert "failure" in row.build_links[0].name
    cell = fr.format_build_links_cell(row.build_links)
    assert cell != "—"
    assert "odh-modelexpress" in cell


def test_format_build_links_cell_handles_empty_url() -> None:
    """BuildCheckLink with empty URL renders as plain text, not a markdown link."""
    links = [
        fr.BuildCheckLink(
            name="odh-widget: no builds triggered",
            conclusion="missing",
            url="",
        ),
    ]
    cell = fr.format_build_links_cell(links)
    assert cell == "odh-widget: no builds triggered"
    assert "[" not in cell  # No markdown link syntax.


def test_format_build_links_cell_mixed_url_and_text() -> None:
    """Mix of URL-bearing and URL-less entries renders correctly."""
    links = [
        fr.BuildCheckLink(
            name="Konflux / odh-foo-on-pull-request",
            conclusion="failure",
            url="https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-abc",
        ),
        fr.BuildCheckLink(
            name="odh-bar: no builds triggered",
            conclusion="missing",
            url="",
        ),
    ]
    cell = fr.format_build_links_cell(links)
    assert "[odh-foo-on-pull-request]" in cell
    assert "odh-bar: no builds triggered" in cell
    assert "<br><br>" in cell


def test_build_failure_fallback_links_missing_component() -> None:
    """_build_failure_fallback_links returns text entries for missing builds."""
    head = "a" * 40
    evidence = {
        "runs": [
            {
                "component": "odh-widget",
                "status": "missing",
                "head_sha": head,
                "url": "",
                "name": "",
            },
        ],
    }
    links = fr._build_failure_fallback_links(evidence, head)
    assert len(links) == 1
    assert "no builds triggered" in links[0].name
    assert links[0].url == ""
    assert links[0].conclusion == "missing"


def test_build_failure_fallback_links_failed_no_url() -> None:
    """Failed builds with no URL get a text-only entry with status."""
    head = "a" * 40
    evidence = {
        "runs": [
            {
                "component": "odh-widget",
                "status": "failure",
                "head_sha": head,
                "url": "",
            },
        ],
    }
    links = fr._build_failure_fallback_links(evidence, head)
    assert len(links) == 1
    assert "failure" in links[0].name
    assert links[0].url == ""


def test_build_failure_fallback_links_failed_text_only() -> None:
    """Failed builds in fallback produce text-only entries (no URL for safety)."""
    head = "a" * 40
    evidence = {
        "runs": [
            {
                "component": "odh-widget",
                "status": "failure",
                "head_sha": head,
                "url": "https://other.example/ns/tenant/pipelinerun/widget-abc",
                "name": "odh-widget-on-pull-request",
            },
        ],
    }
    links = fr._build_failure_fallback_links(evidence, head)
    assert len(links) == 1
    # No URL in fallback — only _verified_konflux_run_links may produce links.
    assert links[0].url == ""
    assert "odh-widget-on-pull-request" in links[0].name
    assert "failure" in links[0].name


def test_build_failure_fallback_skips_wrong_head_sha() -> None:
    """Fallback ignores runs whose head_sha doesn't match."""
    evidence = {
        "runs": [
            {
                "component": "odh-widget",
                "status": "missing",
                "head_sha": "b" * 40,
                "url": "",
            },
        ],
    }
    links = fr._build_failure_fallback_links(evidence, "a" * 40)
    assert len(links) == 0


def test_build_failure_verified_links_still_preferred(monkeypatch) -> None:
    """When verified links exist, the fallback is not used."""
    monkeypatch.setattr(fr, "build_status_source", lambda: "konflux")
    monkeypatch.setenv("KONFLUX_UI_URL", "https://konflux-ui.example")
    head = "d" * 40
    entry = {
        "repo": "acme/repo",
        "pr-url": "https://github.com/acme/repo/pull/5",
        "pr-status": "build-failure",
        "build-observations": {
            "source": "konflux",
            "repository": "acme/repo",
            "pr": 5,
            "head-sha": head,
            "pr-state": "OPEN",
            "runs": [
                {
                    "component": "odh-foo",
                    "status": "failure",
                    "head_sha": head,
                    "url": "https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-pr5-abc",
                    "name": "odh-foo-on-pull-request",
                    "uid": "uid1",
                    "namespace": "rhoai-tenant",
                    "pipeline_name": "odh-foo-on-pull-request",
                    "reason": "PipelineRunTimeout",
                    "completed_at": "",
                    "message": "",
                    "created_at": "",
                },
            ],
        },
    }
    monkeypatch.setattr(fr, "fetch_pull_request", lambda *a, **kw: {
        "state": "OPEN", "number": 5, "headRefOid": head, "mergedAt": None,
    })
    row = fr.build_child_row(entry, gh_runner=lambda _: "", reuse_monitor_evidence=True)
    assert row is not None
    # Verified link is used (has proper Konflux URL), not fallback.
    assert len(row.build_links) == 1
    assert row.build_links[0].url == "https://konflux-ui.example/ns/rhoai-tenant/pipelinerun/odh-foo-pr5-abc"
