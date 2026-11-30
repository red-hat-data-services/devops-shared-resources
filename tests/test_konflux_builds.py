"""Real-shape identity, latest-attempt and API regression tests for Konflux."""
import base64
import copy
import json
from urllib.parse import parse_qs, urlsplit

import pytest

from lib.konflux_builds import (
    KonfluxClient, KonfluxQueryError, select_latest, build_status_source,
)
from lib.konflux_gate import evaluate_konflux_gate
from lib.github_check_runs import ExpectedCheck
from lib.state_file import StatePullRequest

SHA = "a" * 40
REPO = "acme/foo"
COMPONENT = "odh-foo-v3-7-ea-1"


def run(*, name="foo-pull-request-r1", created="2026-11-05T10:00:00Z",
        status="True", reason="Succeeded", component=COMPONENT):
    return {
        "apiVersion": "tekton.dev/v1", "kind": "PipelineRun",
        "metadata": {
            "name": name, "uid": "uid-" + name, "namespace": "rhoai-tenant",
            "creationTimestamp": created,
            "labels": {
                "appstudio.openshift.io/component": component,
                "pipelines.appstudio.openshift.io/type": "build",
                "pipelinesascode.tekton.dev/url-org": "acme",
                "pipelinesascode.tekton.dev/url-repository": "foo",
                "pipelinesascode.tekton.dev/pull-request": "123",
                "pipelinesascode.tekton.dev/sha": SHA,
                "pipelinesascode.tekton.dev/event-type": "on-comment",
            },
            "annotations": {
                "pipelinesascode.tekton.dev/repo-url": "https://github.com/acme/foo",
                "build.appstudio.openshift.io/repo": "https://github.com/acme/foo?rev=" + SHA,
                "build.appstudio.redhat.com/pull_request_number": "123",
                "build.appstudio.redhat.com/commit_sha": SHA,
            },
        },
        "spec": {"params": [{"name": "revision", "value": SHA},
                            {"name": "git-url", "value": "https://github.com/contributor/foo"}]},
        "status": {"conditions": [{"type": "Succeeded", "status": status, "reason": reason}],
                   **({"completionTime": "2026-11-05T10:01:00Z"} if status != "Unknown" else {})},
    }


def observe(runs, **kwargs):
    return select_latest(runs, repo=REPO, number=123, sha=SHA,
                         components={COMPONENT}, namespace="rhoai-tenant", **kwargs)


@pytest.mark.parametrize("value,reason,expected", [
    ("True", "Succeeded", "success"),
    ("False", "Failed", "failure"),
    ("False", "PipelineRunTimeout", "timed_out"),
    ("False", "PipelineRunCancelled", "cancelled"),
    ("Unknown", "PipelineRunPending", "pending"),
    ("Unknown", "Running", "pending"),
    ("???", "Unknown", "unknown"),
])
def test_status_comes_from_tekton_condition(value, reason, expected):
    actual = observe([run(status=value, reason=reason)])
    assert actual.status == expected
    assert actual.url.endswith("/pipelinerun/foo-pull-request-r1")
    assert actual.uid == "uid-foo-pull-request-r1"


@pytest.mark.parametrize("status,reason,expected", [
    ("False", "Failed", "failure"),
    ("Unknown", "PipelineRunPending", "pending"),
    ("False", "Cancelled", "cancelled"),
])
def test_newer_retry_supersedes_older_success(status, reason, expected):
    newer = run(name="foo-on-pull-request-r2", created="2026-11-05T11:00:00Z",
                status=status, reason=reason)
    assert observe([newer, run()]).status == expected


@pytest.mark.parametrize("field,value", [
    ("pipelinesascode.tekton.dev/url-repository", "other"),
    ("pipelinesascode.tekton.dev/pull-request", "999"),
    ("pipelinesascode.tekton.dev/sha", "b" * 40),
])
def test_conflicting_identity_never_falls_back_to_old_success(field, value):
    newer = run(name="r2", created="2026-11-05T11:00:00Z")
    newer["metadata"]["labels"][field] = value
    with pytest.raises(KonfluxQueryError, match="Conflicting"):
        observe([run(), newer])


@pytest.mark.parametrize("kind", ["push", "other_component", "other_pr", "other_sha", "other_repo"])
def test_unrelated_attempts_do_not_count(kind):
    item = run()
    labels, annotations = item["metadata"]["labels"], item["metadata"]["annotations"]
    if kind == "push":
        labels["pipelinesascode.tekton.dev/event-type"] = "push"
    elif kind == "other_component":
        labels["appstudio.openshift.io/component"] = "different"
    elif kind == "other_pr":
        labels["pipelinesascode.tekton.dev/pull-request"] = "999"
        annotations["build.appstudio.redhat.com/pull_request_number"] = "999"
    elif kind == "other_sha":
        labels["pipelinesascode.tekton.dev/sha"] = "b" * 40
        annotations["build.appstudio.redhat.com/commit_sha"] = "b" * 40
        item["spec"]["params"][0]["value"] = "b" * 40
    else:
        labels["pipelinesascode.tekton.dev/url-repository"] = "other"
        annotations["pipelinesascode.tekton.dev/repo-url"] = "https://github.com/acme/other"
        annotations["build.appstudio.openshift.io/repo"] = "https://github.com/acme/other"
    assert observe([item]).status == "missing"


@pytest.mark.parametrize(
    "event",
    [
        "retest-all-comment",
        "test-all-comment",
        "retest-comment",
        "test-comment",
        "on-comment",
        "pull_request",
    ],
)
def test_pac_pr_associated_events_are_accepted(event):
    """GitOps /retest (retest-all-comment) must count — Leader #101 regression."""
    # PipelineRun names are DNS-1123; map event labels to legal names.
    safe = event.replace("_", "-")
    item = run(name=f"run-{safe}")
    item["metadata"]["labels"]["pipelinesascode.tekton.dev/event-type"] = event
    assert observe([item]).status == "success"


def test_retest_all_comment_success_supersedes_older_pull_request_failure():
    older = run(name="older-pr", created="2026-11-05T10:00:00Z", status="False", reason="Failed")
    older["metadata"]["labels"]["pipelinesascode.tekton.dev/event-type"] = "pull_request"
    newer = run(name="newer-retest", created="2026-11-05T11:00:00Z")
    newer["metadata"]["labels"]["pipelinesascode.tekton.dev/event-type"] = "retest-all-comment"
    observed = observe([older, newer])
    assert observed.status == "success"
    assert observed.name == "newer-retest"


def test_unknown_trigger_event_names_pipelinerun_and_event():
    item = run(name="bad-event-run")
    item["metadata"]["labels"]["pipelinesascode.tekton.dev/event-type"] = "not-a-real-event"
    with pytest.raises(KonfluxQueryError, match="bad-event-run") as exc:
        observe([item])
    assert "not-a-real-event" in str(exc.value)


def test_cancel_comment_is_skipped_not_selected():
    item = run(name="cancel-run")
    item["metadata"]["labels"]["pipelinesascode.tekton.dev/event-type"] = "cancel-all-comment"
    assert observe([item]).status == "missing"


def test_tied_attempt_creation_is_unknown_not_arbitrary_uid_order():
    with pytest.raises(KonfluxQueryError, match="ambiguous"):
        observe([run(), run(name="second")])


@pytest.mark.parametrize("field,value", [("uid", None), ("creationTimestamp", "bad"),
                                        ("namespace", "other"), ("name", "../evil")])
def test_incomplete_matching_run_blocks_old_success(field, value):
    item = run(name="second", created="2026-11-05T11:00:00Z")
    item["metadata"][field] = value
    with pytest.raises(KonfluxQueryError):
        observe([run(), item])


def test_terminal_without_completion_time_cannot_pass():
    item = run()
    del item["status"]["completionTime"]
    assert observe([item]).status == "unknown"


def test_snapshot_key_resolves_unique_physical_component_only():
    # EG snapshot release keys do not determine which actual PR Component exists.
    actual = select_latest([run(component="odh-foo-v3-6")], repo=REPO, number=123, sha=SHA,
                           components={"odh-foo"}, namespace="rhoai-tenant", base_names=True)
    assert actual.component == "odh-foo-v3-6"
    with pytest.raises(KonfluxQueryError, match="version-specific"):
        select_latest([run(), run(name="r2", component="odh-foo-v3-6")],
                      repo=REPO, number=123, sha=SHA, components={"odh-foo"},
                      namespace="rhoai-tenant", base_names=True)
    assert observe([run(component="odh-foo-v3-6")]).status == "missing"


@pytest.mark.parametrize("completion,expected", [
    ("2026-11-05T13:01:00+01:00", "2026-11-05T12:01:00+00:00"),
    ("2026-11-05T11:59:00Z", ""),
    ("invalid", ""),
])
def test_retry_helper_preserves_pipeline_identity_and_validates_selected_completion(completion, expected):
    """The retry helper has no select_latest locals and must use its own run timestamp."""
    from lib.konflux_builds import _observation, DEFAULT_UI
    item = run(name="retry-run", created="2026-11-05T12:00:00Z",
               status="False", reason="Failed")
    item["metadata"]["annotations"]["pipelinesascode.tekton.dev/original-prname"] = "foo-pull-request"
    item["status"]["completionTime"] = completion
    item["status"]["conditions"][0]["message"] = "infra detail " * 500
    actual = _observation(item, SHA, "rhoai-tenant", DEFAULT_UI)
    assert actual.pipeline_name == "foo-pull-request"
    assert actual.completed_at == expected
    assert actual.message == ("infra detail " * 500)[:4000]
    assert actual.status == "failure"
    old = run()
    old["metadata"]["annotations"]["pipelinesascode.tekton.dev/original-prname"] = "foo-pull-request"
    selected = observe([old, item], pipeline_names={"foo-pull-request"})
    assert selected == actual


# Completion metadata is retained from the selected attempt without changing the verdict.
@pytest.mark.parametrize('status,reason', [('True', 'Succeeded'), ('False', 'Failed'),
    ('False', 'PipelineRunTimeout'), ('False', 'PipelineRunCancelled')])
def test_completion_time_is_serialized_in_utc(status, reason):
    item = run(status=status, reason=reason)
    item['status']['completionTime'] = '2026-11-05T11:01:31+01:00'
    actual = observe([item])
    assert actual.to_dict()['completed_at'] == '2026-11-05T10:01:31+00:00'
    assert actual.created_at == '2026-11-05T10:00:00Z'
    assert actual.status == observe([run(status=status, reason=reason)]).status


# Malformed/naive/impossible display timestamps must not invent a time or alter existing gate policy.
@pytest.mark.parametrize('value', [None, {}, [], True, 'bad', '2026-11-05T10:01:00',
    '0001-01-01T00:00:00+23:00', '2026-11-05T09:00:00Z'])
def test_invalid_completion_is_unavailable_without_changing_verdict(value):
    item = run(status='False', reason='Failed')
    item['status']['completionTime'] = value
    actual = observe([item])
    assert actual.completed_at == ''
    assert actual.status == ('failure' if value else 'unknown')


# A retry must never inherit the previous attempt's completion time, even if it is still pending.
def test_latest_attempt_does_not_reuse_old_completion():
    old = run(status='False', reason='Failed')
    newer = run(name='new-run', created='2026-11-05T12:00:00Z', status='Unknown', reason='Running')
    newer['status']['completionTime'] = '2026-11-05T12:01:00Z'
    actual = observe([old, newer])
    assert actual.name == 'new-run' and actual.status == 'pending' and actual.completed_at == ''


# Completion time must survive receipt serialization and collection into the human Slack message.
def test_completion_and_commit_flow_from_reader_to_slack():
    from gap_notification_fakes import state
    from lib.gap_notifications.analyze_leader_state import collect_build_observations
    from lib.gap_notifications.dispatch_incidents import LEGACY_ENVIRONMENT as ENVIRONMENT
    from lib.gap_notifications.notify_tools import slack_message
    selected = observe([run(status='False', reason='Failed')]).to_dict()
    payload = state(repo=REPO, pr_url='https://github.com/acme/foo/pull/123', head_sha=SHA,
                    expected_components=[COMPONENT], runs=[selected])
    payload['pull-requests'][0]['build-observations']['pr'] = 123
    payload = json.loads(json.dumps(payload))
    observations = collect_build_observations(payload, environment=ENVIRONMENT,
        leader_url='https://github.com/acme/promoter/pull/84', state_url='https://github.com/acme/promoter/blob/head/state.json')
    assert len(observations) == 1 and observations[0]['status'] == 'failure'
    text = slack_message(observations[0], jira_url='https://stage-redhat.atlassian.net/browse/RHAI-1')
    assert '*Build failed at:* 2026-11-05 10:01:00 UTC' in text
    assert f'<https://github.com/acme/foo/commit/{SHA}|Commit aaaaaaa>' in text
    assert '2026-11-06' not in text


def record(item):
    return item


def client(fetch):
    return KonfluxClient("https://cluster.example:6443", "https://results.example/api",
                         "private-token", request_json=fetch)


def test_live_archive_merge_pagination_and_cache():
    calls = []
    old = run(status="False", reason="Failed")
    recent = run(name="r2", created="2026-11-05T11:00:00Z", status="Unknown", reason="Running")
    def fetch(url):
        calls.append(url)
        query = parse_qs(urlsplit(url).query)
        if "cluster.example" in url:
            if "continue" in query:
                return {"metadata": {"resourceVersion": "10"}, "items": [recent]}
            return {"metadata": {"resourceVersion": "10", "continue": "live-next"}, "items": []}
        if "continue" in query:
            return {"metadata": {}, "items": [record(old)]}
        return {"metadata": {"continue": "archive-next"}, "items": []}
    api = client(fetch)
    kwargs = dict(repo=REPO, number=123, sha=SHA, components={COMPONENT})
    assert api.observe(**kwargs).status == "pending"
    assert api.observe(**kwargs).status == "pending"
    assert len(calls) == 4
    assert "continue" in calls[-1]
    for url in calls:
        selector = parse_qs(urlsplit(url).query)["labelSelector"][0]
        assert "pipelinesascode.tekton.dev/sha=" + SHA in selector
        assert "pipelinesascode.tekton.dev/pull-request=123" in selector


def test_archive_contains_newer_attempt_than_retained_live_success():
    failed = run(name="r2", created="2026-11-05T11:00:00Z", status="False", reason="Failed")
    api = client(lambda url: ({"metadata": {"resourceVersion": "1"}, "items": [run()]}
                             if "cluster.example" in url else {"metadata": {}, "items": [record(failed)]}))
    assert api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT}).status == "failure"


def test_live_copy_wins_over_lagging_archive_for_same_uid():
    archived = run(status="Unknown", reason="Running")
    api = client(lambda url: ({"metadata": {"resourceVersion": "1"}, "items": [run()]}
                             if "cluster.example" in url else {"metadata": {}, "items": [record(archived)]}))
    assert api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT}).status == "success"


@pytest.mark.parametrize("broken", ["archive_denied", "archive_malformed", "live_malformed", "archive_repeat", "live_repeat", "live_version"])
def test_incomplete_query_never_authorizes_a_live_success(broken):
    count = 0
    def fetch(url):
        nonlocal count
        count += 1
        if "cluster.example" in url:
            if broken == "live_malformed":
                return {"items": [run()]}
            if broken == "live_repeat":
                return {"metadata": {"resourceVersion": "1", "continue": "same"}, "items": [run()]}
            if broken == "live_version":
                return {"metadata": {"resourceVersion": str(count), "continue": "next" + str(count)}, "items": [run()]}
            return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
        if broken == "archive_denied":
            raise KonfluxQueryError("Konflux lookup failed (HTTP 403)")
        if broken == "archive_malformed":
            return {"items": "invalid"}
        return {"metadata": {"continue": "same"}, "items": []}
    with pytest.raises(KonfluxQueryError):
        client(fetch).observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})


def test_gate_error_is_pending_not_success_or_build_failure():
    class Missing:
        def observe(self, **kwargs):
            raise KonfluxQueryError("Archive unavailable")
    gate, evidence = evaluate_konflux_gate(repo=REPO, number=123, sha=SHA,
                                          expected=[ExpectedCheck(key=COMPONENT)], client=Missing())
    assert gate.outcome == "pending"
    assert evidence["query-error"] == "Archive unavailable"


def test_no_expected_build_needs_no_cluster_access():
    gate, evidence = evaluate_konflux_gate(repo=REPO, number=123, sha=SHA, expected=[])
    assert gate.outcome == "pass"
    assert evidence["runs"] == []
    assert evidence["cel-evaluated"] is True


def test_no_expected_build_with_failed_cel_evaluation_is_not_authoritative():
    gate, evidence = evaluate_konflux_gate(
        repo=REPO, number=123, sha=SHA, expected=[],
        query_error="could not read PipelineRun configuration",
        cel_evaluated=False,
        cel_error="could not read PipelineRun configuration",
    )
    assert gate.outcome == "pending"
    assert evidence["cel-evaluated"] is False
    assert evidence["cel-error"] == "could not read PipelineRun configuration"


def test_explicit_rollout_source_has_no_silent_fallback(monkeypatch):
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    assert build_status_source() == "konflux"
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "typo")
    with pytest.raises(KonfluxQueryError):
        build_status_source()


def test_missing_credentials_are_an_error(monkeypatch):
    monkeypatch.delenv("KONFLUX_TOKEN", raising=False)
    monkeypatch.delenv("KONFLUX_TOKEN_FILE", raising=False)
    monkeypatch.delenv("KONFLUX_P02_TOKEN", raising=False)
    monkeypatch.delenv("KONFLUX_P01_TOKEN", raising=False)
    with pytest.raises(KonfluxQueryError):
        KonfluxClient.from_environment()
    with pytest.raises(KonfluxQueryError):
        KonfluxClient.for_cluster("p01")


def test_retry_succeeds_after_transient_503():
    """First attempt returns 503, second succeeds → returns data."""
    from urllib.error import HTTPError
    from io import BytesIO
    import time as _time
    attempts = []
    sleeps = []
    def fetch(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise HTTPError(url, 503, "Service Unavailable", {}, BytesIO())
        return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
    import lib.konflux_builds as kb
    real_sleep = kb.time.sleep
    kb.time.sleep = lambda s: sleeps.append(s)
    try:
        api = client(fetch)
        result = api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
        assert result.status == "success"
        assert len(attempts) >= 2
        assert sleeps[0] == 1.0
    finally:
        kb.time.sleep = real_sleep


def test_retry_exhausted_raises_after_all_attempts():
    """All 3 attempts fail with 503 → KonfluxQueryError."""
    from urllib.error import HTTPError
    from io import BytesIO
    attempts = []
    sleeps = []
    def fetch(url):
        attempts.append(url)
        raise HTTPError(url, 503, "Service Unavailable", {}, BytesIO())
    import lib.konflux_builds as kb
    real_sleep = kb.time.sleep
    kb.time.sleep = lambda s: sleeps.append(s)
    try:
        with pytest.raises(KonfluxQueryError, match="HTTP 503"):
            client(fetch).observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
        assert len(attempts) == 3
        assert sleeps == [1.0, 3.0]
    finally:
        kb.time.sleep = real_sleep


def test_non_retryable_error_raises_immediately():
    """HTTP 404 raises immediately without retry."""
    from urllib.error import HTTPError
    from io import BytesIO
    attempts = []
    def fetch(url):
        attempts.append(url)
        raise HTTPError(url, 404, "Not Found", {}, BytesIO())
    with pytest.raises(KonfluxQueryError, match="HTTP 404"):
        client(fetch).observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
    assert len(attempts) == 1


def test_429_rate_limit_is_retried():
    """HTTP 429 triggers retry."""
    from urllib.error import HTTPError
    from io import BytesIO
    attempts = []
    def fetch(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise HTTPError(url, 429, "Too Many Requests", {}, BytesIO())
        return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
    import lib.konflux_builds as kb
    real_sleep = kb.time.sleep
    kb.time.sleep = lambda s: None
    try:
        api = client(fetch)
        result = api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
        assert result.status == "success"
        assert len(attempts) >= 2
    finally:
        kb.time.sleep = real_sleep


def test_connection_error_is_retried():
    """URLError (connection refused) triggers retry."""
    from urllib.error import URLError
    attempts = []
    def fetch(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise URLError("Connection refused")
        return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
    import lib.konflux_builds as kb
    real_sleep = kb.time.sleep
    kb.time.sleep = lambda s: None
    try:
        api = client(fetch)
        result = api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
        assert result.status == "success"
        assert len(attempts) >= 2
    finally:
        kb.time.sleep = real_sleep


def test_socket_timeout_is_retried():
    """socket.timeout triggers retry."""
    import socket
    attempts = []
    def fetch(url):
        attempts.append(url)
        if len(attempts) == 1:
            raise socket.timeout("timed out")
        return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
    import lib.konflux_builds as kb
    real_sleep = kb.time.sleep
    kb.time.sleep = lambda s: None
    try:
        api = client(fetch)
        result = api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
        assert result.status == "success"
        assert len(attempts) >= 2
    finally:
        kb.time.sleep = real_sleep


def test_cluster_id_for_app_slug_p02_and_placeholder_p01(monkeypatch):
    from lib.konflux_builds import cluster_id_for_app_slug, cluster_id_from_check_runs
    monkeypatch.delenv("KONFLUX_APP_SLUG_CLUSTER_MAP", raising=False)
    monkeypatch.delenv("KONFLUX_DEFAULT_CLUSTER", raising=False)
    assert cluster_id_for_app_slug("konflux-internal-p02") == "p02"
    assert cluster_id_for_app_slug("konflux-internal") == "p01"
    assert cluster_id_for_app_slug(None) == "p02"
    runs = [type("R", (), {"app_slug": "konflux-internal"})()]
    assert cluster_id_from_check_runs(runs) == "p01"
    mixed = [
        type("R", (), {"app_slug": "konflux-internal"})(),
        type("R", (), {"app_slug": "konflux-internal-p02"})(),
    ]
    assert cluster_id_from_check_runs(mixed) == "p02"


def test_for_cluster_uses_prefixed_p01_endpoints(monkeypatch):
    monkeypatch.setenv("KONFLUX_P01_TOKEN", "p01-token")
    monkeypatch.setenv("KONFLUX_P01_API_URL", "https://api.p01.example:6443")
    monkeypatch.setenv("KONFLUX_P01_KUBEARCHIVE_URL", "https://archive.p01.example")
    monkeypatch.setenv("KONFLUX_P01_UI_URL", "https://ui.p01.example")
    monkeypatch.setenv("KONFLUX_P01_NAMESPACE", "rhoai-tenant")
    client = KonfluxClient.for_cluster("p01")
    assert client.api_url.startswith("https://api.p01.example")
    assert client.ui_url.startswith("https://ui.p01.example")
    assert client.archive_url.startswith("https://archive.p01.example")


def test_evaluate_konflux_gate_records_cluster_from_check_runs(monkeypatch):
    monkeypatch.setenv("KONFLUX_P01_TOKEN", "p01-token")
    monkeypatch.setenv("KONFLUX_P01_API_URL", "https://api.p01.example:6443")
    monkeypatch.setenv("KONFLUX_P01_KUBEARCHIVE_URL", "https://archive.p01.example")
    monkeypatch.setenv("KONFLUX_P01_UI_URL", "https://ui.p01.example")

    class _Client:
        def observe(self, **kwargs):
            raise KonfluxQueryError("stop after client construction")

    def fake_for_cluster(cluster_id, **kwargs):
        assert cluster_id == "p01"
        return _Client()

    monkeypatch.setattr(KonfluxClient, "for_cluster", fake_for_cluster)
    from lib.github_check_runs import ExpectedCheck
    expected = [ExpectedCheck(key="odh-eval-hub-v3-6", name_suffix="odh-eval-hub-on-pull-request",
                              app_slug="konflux-internal")]
    runs = [type("R", (), {"app_slug": "konflux-internal"})()]
    gate, evidence = evaluate_konflux_gate(
        repo=REPO, number=123, sha=SHA, expected=expected, check_runs=runs,
    )
    assert evidence["konflux-cluster"] == "p01"
    assert gate.outcome == "pending"


def test_creator_roundtrip_preserves_build_evidence():
    evidence = {"source": "konflux", "head-sha": SHA, "runs": [observe([run()]).to_dict()]}
    original = {"repo": "foo", "pr-url": "https://github.com/acme/foo/pull/123",
                "pr-status": "build-failure", "builds": [], "build-observations": evidence,
                "ignore": False}
    assert StatePullRequest.from_mapping(original, index=0).to_dict() == original

@pytest.mark.parametrize("konflux_status,mirror_status,expected_status", [
    ("success", "in_progress", "success"),
    ("failure", "success", "build-failure"),
    ("pending", "success", "build-pending"),
    ("error", "success", "build-pending"),
])
def test_monitor_uses_konflux_not_mirrored_build_conclusion(tmp_path, monkeypatch, konflux_status, mirror_status, expected_status):
    from lib.konflux_builds import BuildObservation, KonfluxClient, KonfluxQueryError
    from tests.test_gap_repository_gates import (
        _GitHub, _state, _run, _saved, _passing_check_runs, SHA as HEAD, URL,
    )
    github = _GitHub()
    github.check_runs = _passing_check_runs()
    build = github.check_runs[0]
    if mirror_status == "in_progress":
        build.update(status="in_progress", conclusion=None)
    else:
        build.update(status="completed", conclusion=mirror_status)
    class Direct:
        def observe(self, **query):
            assert query["repo"] == "red-hat-data-services/eval-hub"
            assert query["components"] == {"odh-eval-hub-v3-6"}
            assert query["sha"] == HEAD
            if konflux_status == "error":
                raise KonfluxQueryError("KubeArchive unavailable")
            return BuildObservation(
                "odh-eval-hub-v3-6", konflux_status, "Observed directly", HEAD,
                "eval-hub-pr-r1", "verified-uid", "rhoai-tenant",
                "2026-11-05T11:00:00Z",
                "https://konflux-ui.apps.stone-prod-p02.hjvn.p1.openshiftapps.com/ns/rhoai-tenant/pipelinerun/eval-hub-pr-r1",
            )
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setattr(KonfluxClient, "from_environment", lambda **kwargs: Direct())
    path = _state(tmp_path)
    result, _ = _run(path, github)
    child = _saved(path)["pull-requests"][0]
    assert child["pr-status"] == expected_status
    assert child["build-observations"]["source"] == "konflux"
    assert child["build-observations"]["head-sha"] == HEAD
    if konflux_status == "error":
        assert child["build-observations"]["query-error"] == "KubeArchive unavailable"
    else:
        assert child["build-observations"]["runs"][0]["uid"] == "verified-uid"

def test_runtime_pac_identity_survives_stale_static_repository_name():
    item = run()
    item["metadata"]["annotations"]["build.appstudio.openshift.io/repo"] = "https://github.com/acme/old-name"
    assert observe([item]).status == "success"


@pytest.mark.parametrize("missing", ["sha", "pr", "event"])
def test_incomplete_new_attempt_cannot_authorize_old_success(missing):
    item = run(name="r2", created="2026-11-05T11:00:00Z")
    labels, annotations = item["metadata"]["labels"], item["metadata"]["annotations"]
    if missing == "sha":
        labels.pop("pipelinesascode.tekton.dev/sha")
        annotations.pop("build.appstudio.redhat.com/commit_sha")
        item["spec"]["params"] = []
    elif missing == "pr":
        labels.pop("pipelinesascode.tekton.dev/pull-request")
        annotations.pop("build.appstudio.redhat.com/pull_request_number")
    else:
        labels.pop("pipelinesascode.tekton.dev/event-type")
    with pytest.raises(KonfluxQueryError):
        observe([run(), item])

def test_distinct_expected_pipelines_for_one_component_are_not_collapsed():
    from lib.konflux_builds import BuildObservation
    seen = []
    class Direct:
        def observe(self, **query):
            origin = next(iter(query["pipeline_names"]))
            seen.append(origin)
            return BuildObservation(COMPONENT, "failure" if origin == "second" else "success",
                                    "Observed", SHA, origin)
    gate, evidence = evaluate_konflux_gate(
        repo=REPO, number=123, sha=SHA,
        expected=[ExpectedCheck(COMPONENT, name_suffix="first"), ExpectedCheck(COMPONENT, name_suffix="second")],
        client=Direct())
    assert seen == ["first", "second"]
    assert gate.outcome == "fail"
    assert len(evidence["runs"]) == 2


def test_template_identity_selects_its_latest_attempt_not_another_pipeline():
    first = run()
    first["metadata"]["labels"]["pipelinesascode.tekton.dev/original-prname"] = "expected"
    other = run(name="other", created="2026-11-05T11:00:00Z", status="False", reason="Failed")
    other["metadata"]["labels"]["pipelinesascode.tekton.dev/original-prname"] = "different"
    assert observe([first, other], pipeline_names={"expected"}).status == "success"
    with pytest.raises(KonfluxQueryError, match="pipeline identities"):
        observe([first, other])

def test_same_head_retry_is_refreshed_before_status_publication(tmp_path, monkeypatch):
    from lib.konflux_builds import BuildObservation, KonfluxClient
    from tests.test_gap_repository_gates import (
        _GitHub, _state, _run, _saved, _passing_check_runs, SHA as HEAD,
    )
    github = _GitHub()
    github.check_runs = _passing_check_runs()
    calls = []
    class Direct:
        def observe(self, **query):
            calls.append(query)
            state = "success" if len(calls) == 1 else "pending"
            return BuildObservation("odh-eval-hub-v3-6", state, "new retry", HEAD,
                                    "latest", "latest-uid")
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setattr(KonfluxClient, "from_environment", lambda **kwargs: Direct())
    path = _state(tmp_path)
    _, updater = _run(path, github)
    assert len(calls) == 2
    child = _saved(path)["pull-requests"][0]
    assert child["pr-status"] == "build-pending"
    assert child["build-observations"]["runs"][0]["status"] == "pending"
    assert updater.posts[0][1] == "pending"

def test_prefetch_parallelism_deduplicates_pr_heads_and_reuses_cache():
    from threading import Barrier, Lock
    barrier, lock, calls = Barrier(2), Lock(), []
    def fetch(url):
        query = parse_qs(urlsplit(url).query)
        number = query["labelSelector"][0].split("pull-request=", 1)[1].split(",", 1)[0]
        with lock:
            calls.append(url)
        if "cluster.example" in url:
            # A serial implementation cannot satisfy this barrier.
            barrier.wait(timeout=5)
            item = run(name="pr-" + number)
            item["metadata"]["labels"]["pipelinesascode.tekton.dev/pull-request"] = number
            item["metadata"]["annotations"]["build.appstudio.redhat.com/pull_request_number"] = number
            return {"metadata": {"resourceVersion": "1"}, "items": [item]}
        return {"metadata": {}, "items": []}
    api = client(fetch)
    api.prefetch_prs([(REPO, 123, SHA), (REPO, 124, SHA), (REPO, 123, SHA)], max_workers=2)
    assert len(calls) == 4  # One live + archive read per unique PR/head.
    for number in (123, 124):
        assert api.observe(repo=REPO, number=number, sha=SHA, components={COMPONENT}).status == "success"
    assert len(calls) == 4


def test_prefetch_query_failure_is_cached_for_the_poll_and_reset_explicitly():
    calls = []
    def unavailable(url):
        calls.append(url)
        raise KonfluxQueryError("Konflux lookup failed (HTTP 403)")
    api = client(unavailable)
    api.prefetch_prs([(REPO, 123, SHA)])
    for _ in range(2):
        with pytest.raises(KonfluxQueryError, match="403"):
            api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
    assert len(calls) == 1
    api.clear_cache()
    with pytest.raises(KonfluxQueryError):
        api.observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})
    assert len(calls) == 2


@pytest.mark.parametrize("workers", [0, 9, "unbounded"])
def test_prefetch_has_a_hard_concurrency_limit(workers):
    with pytest.raises(KonfluxQueryError):
        client(lambda url: {}).prefetch_prs([], max_workers=workers)


def test_prefetch_prs_chunked_splits_queries_and_delays():
    """prefetch_prs_chunked delegates to prefetch_prs in chunk_size groups."""
    import time as _time
    fetched_queries = []
    sleeps = []
    original_sleep = _time.sleep

    def tracking_fetch(url):
        if "cluster.example" in url:
            return {"metadata": {"resourceVersion": "1"}, "items": []}
        return {"metadata": {}, "items": []}

    api = client(tracking_fetch)
    # Monkey-patch time.sleep to track delays
    real_sleep = _time.sleep
    def mock_sleep(seconds):
        sleeps.append(seconds)
    _time.sleep = mock_sleep
    try:
        # 5 unique queries, chunk_size=2 → 3 chunks, 2 delays
        queries = [(REPO, i, SHA) for i in range(100, 105)]
        api.prefetch_prs_chunked(queries, max_workers=2, chunk_size=2, chunk_delay=0.1)
    finally:
        _time.sleep = real_sleep
    # 3 chunks → 2 inter-chunk delays
    assert len(sleeps) == 2
    assert all(s == 0.1 for s in sleeps)


def test_prefetch_prs_chunked_no_delay_for_single_chunk():
    """A single chunk should not sleep at all."""
    import time as _time
    sleeps = []
    def tracking_fetch(url):
        if "cluster.example" in url:
            return {"metadata": {"resourceVersion": "1"}, "items": []}
        return {"metadata": {}, "items": []}
    api = client(tracking_fetch)
    real_sleep = _time.sleep
    _time.sleep = lambda s: sleeps.append(s)
    try:
        api.prefetch_prs_chunked([(REPO, 100, SHA)], chunk_size=15)
    finally:
        _time.sleep = real_sleep
    assert sleeps == []


def test_prefetch_prs_chunked_error_in_chunk_does_not_abort_later_chunks():
    """Errors in one chunk should not prevent later chunks from running."""
    import time as _time
    call_count = [0]
    def fetch(url):
        call_count[0] += 1
        # Fail for the first unique PR, succeed for others
        query = parse_qs(urlsplit(url).query)
        selector = query.get("labelSelector", [""])[0]
        if "pull-request=100" in selector:
            raise KonfluxQueryError("temporary failure")
        if "cluster.example" in url:
            return {"metadata": {"resourceVersion": "1"}, "items": []}
        return {"metadata": {}, "items": []}
    api = client(fetch)
    _time.sleep = lambda s: None
    try:
        queries = [(REPO, 100, SHA), (REPO, 101, SHA), (REPO, 102, SHA)]
        api.prefetch_prs_chunked(queries, chunk_size=1, chunk_delay=0)
    finally:
        import importlib
        importlib.reload(_time)
    # PR 100 errored but PR 101 and 102 should have been queried
    assert call_count[0] > 1


def test_prefetch_konflux_builds_groups_by_cluster(monkeypatch):
    """_prefetch_konflux_builds extracts PRs from state and groups by cluster."""
    from scripts.gap_pr_monitor import _prefetch_konflux_builds
    created_clients = {}
    class _TrackingClient:
        def __init__(self, cluster):
            self.cluster = cluster
            self.queries = []
            created_clients[cluster] = self
        def prefetch_prs_chunked(self, queries, **kwargs):
            self.queries.extend(queries)
    monkeypatch.setattr(KonfluxClient, "for_cluster",
                        classmethod(lambda cls, cid, **kw: _TrackingClient(cid)))
    monkeypatch.delenv("KONFLUX_DEFAULT_CLUSTER", raising=False)
    payload = {"pull-requests": [
        {"repo": "foo", "pr-url": "https://github.com/acme/foo/pull/1",
         "head-sha": "a" * 40, "pr-status": "new",
         "build-observations": {"source": "konflux", "runs": [],
                                "konflux-cluster": "p01"}},
        {"repo": "bar", "pr-url": "https://github.com/acme/bar/pull/2",
         "head-sha": "b" * 40, "pr-status": "new",
         "build-observations": {"source": "konflux", "runs": [],
                                "konflux-cluster": "p02"}},
        {"repo": "baz", "pr-url": "https://github.com/acme/baz/pull/3",
         "head-sha": "c" * 40, "pr-status": "new"},
    ]}
    result = _prefetch_konflux_builds(payload)
    assert "p01" in result
    assert "p02" in result
    assert len(created_clients["p01"].queries) == 1
    assert created_clients["p01"].queries[0] == ("acme/foo", 1, "a" * 40)
    # bar goes to p02, baz goes to default (p02)
    p02_repos = {q[0] for q in created_clients["p02"].queries}
    assert "acme/bar" in p02_repos
    assert "acme/baz" in p02_repos


def test_prefetch_konflux_builds_skips_entries_without_head_sha():
    """Entries missing head-sha should be skipped during prefetch."""
    from scripts.gap_pr_monitor import _prefetch_konflux_builds
    payload = {"pull-requests": [
        {"repo": "foo", "pr-url": "https://github.com/acme/foo/pull/1",
         "pr-status": "new"},
        {"repo": "bar", "pr-url": "https://github.com/acme/bar/pull/2",
         "head-sha": "", "pr-status": "new"},
    ]}
    assert _prefetch_konflux_builds(payload) == {}


def test_prefetch_konflux_builds_ignores_client_errors(monkeypatch):
    """Client construction failures are non-fatal."""
    from scripts.gap_pr_monitor import _prefetch_konflux_builds
    monkeypatch.setattr(KonfluxClient, "for_cluster",
                        classmethod(lambda cls, cid, **kw: (_ for _ in ()).throw(
                            KonfluxQueryError("no credentials"))))
    payload = {"pull-requests": [
        {"repo": "foo", "pr-url": "https://github.com/acme/foo/pull/1",
         "head-sha": "a" * 40, "pr-status": "new"},
    ]}
    result = _prefetch_konflux_builds(payload)
    assert result == {}


def test_evaluate_konflux_gate_uses_prefetched_clients(monkeypatch):
    """When prefetched_clients is provided, reuse those clients."""
    from lib.konflux_builds import BuildObservation
    observed = []
    class _Prefetched:
        def observe(self, **kwargs):
            observed.append(kwargs)
            return BuildObservation(COMPONENT, "success", "Prefetched", SHA,
                                    "prefetched-run", "prefetched-uid")
    prefetched = {"p02": _Prefetched()}
    monkeypatch.delenv("KONFLUX_DEFAULT_CLUSTER", raising=False)
    gate, evidence = evaluate_konflux_gate(
        repo=REPO, number=123, sha=SHA,
        expected=[ExpectedCheck(key=COMPONENT)],
        prefetched_clients=prefetched,
    )
    assert gate.outcome == "pass"
    assert len(observed) == 1
    assert evidence["runs"][0]["uid"] == "prefetched-uid"


@pytest.mark.parametrize("initial,fresh,expected_overall", [
    (("success", "build-failure"), ("build-pending", "success"), None),
    (("build-failure", "build-failure"), ("success", "success"), "early-gate-triggered"),
])
def test_retry_refresh_recomputes_batch_hold_before_posting_child_greens(
        tmp_path, monkeypatch, initial, fresh, expected_overall):
    """Retry changes must not release a good child before its siblings or EG."""
    from scripts import gap_pr_monitor as monitor
    from tests.test_gap_pr_monitor import FakeUpdater, _gate
    urls = ["https://github.com/acme/one/pull/1", "https://github.com/acme/two/pull/2"]
    path = tmp_path / "state.json"
    path.write_text(json.dumps({
        "promotion-gates": [
            {"id": "component-builds", "required": True, "status": "pending"},
            {"id": "early-gate-build", "required": True, "status": "pending"},
            {"id": "early-gate-test", "required": True, "status": "pending"},
        ],
        "pull-requests": [
            {"repo": repo, "pr-url": url, "pr-status": "new", "builds": []}
            for repo, url in zip(("one", "two"), urls)
        ],
    }))
    calls = {url: 0 for url in urls}
    def decide(url, **kwargs):
        index = urls.index(url)
        status = initial[index] if calls[url] == 0 else fresh[index]
        calls[url] += 1
        cli = {"success": "success", "build-failure": "failure", "build-pending": "pending"}[status]
        return _gate(url, status, cli)
    updater = FakeUpdater(check_name='gated artifacts promoter')
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setattr(monitor, "fetch_component_repo_map", lambda runner: {})
    monkeypatch.setattr(monitor, "_decide_url", decide)
    result = monitor.run_monitor(path, gh_runner=lambda *_: "",
                                 updater_factory=lambda **kwargs: updater)
    assert result.overall_status == expected_overall
    assert all(status == "pending" for _, status, _ in updater.posts)
    assert all(count == 2 for count in calls.values())

def test_refresh_partial_failure_keeps_first_pass_decision(tmp_path, monkeypatch):
    """When one PR refresh fails, keep its first-pass decision; don't fail the batch."""
    from scripts import gap_pr_monitor as monitor
    from tests.test_gap_pr_monitor import FakeUpdater, _gate
    urls = ["https://github.com/acme/one/pull/1", "https://github.com/acme/two/pull/2"]
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"pull-requests": [
        {"repo": repo, "pr-url": url, "pr-status": "new", "builds": []}
        for repo, url in zip(("one", "two"), urls)
    ]}))
    call_count = {url: 0 for url in urls}
    def decide(url, **kwargs):
        call_count[url] += 1
        # First pass succeeds for both; refresh fails for url[1]
        if call_count[url] == 2 and url == urls[1]:
            raise RuntimeError("GitHub PR metadata unavailable during refresh")
        return _gate(url, "success", "success")
    updater = FakeUpdater(check_name="gated artifacts promoter")
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setattr(monitor, "fetch_component_repo_map", lambda runner: {})
    monkeypatch.setattr(monitor, "_decide_url", decide)
    result = monitor.run_monitor(path, gh_runner=lambda *_: "",
                                 updater_factory=lambda **kwargs: updater)
    # Both PRs should have been evaluated; the failed refresh uses first-pass
    assert call_count[urls[0]] == 2
    assert call_count[urls[1]] == 2


def test_refresh_all_failures_raises(tmp_path, monkeypatch):
    """When ALL refresh evaluations fail, raise GapPrMonitorError."""
    from scripts import gap_pr_monitor as monitor
    from tests.test_gap_pr_monitor import FakeUpdater, _gate
    urls = ["https://github.com/acme/one/pull/1", "https://github.com/acme/two/pull/2"]
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"pull-requests": [
        {"repo": repo, "pr-url": url, "pr-status": "new", "builds": []}
        for repo, url in zip(("one", "two"), urls)
    ]}))
    call_count = {url: 0 for url in urls}
    def decide(url, **kwargs):
        call_count[url] += 1
        if call_count[url] == 2:
            raise RuntimeError("unavailable during refresh")
        return _gate(url, "success", "success")
    updater = FakeUpdater(check_name="gated artifacts promoter")
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setattr(monitor, "fetch_component_repo_map", lambda runner: {})
    monkeypatch.setattr(monitor, "_decide_url", decide)
    with pytest.raises(monitor.GapPrMonitorError, match="all.*refreshes failed"):
        monitor.run_monitor(path, gh_runner=lambda *_: "",
                            updater_factory=lambda **kwargs: updater)


def test_refresh_skip_status_post_preserved(tmp_path, monkeypatch):
    """Decisions with skip_status_post are kept without re-evaluation."""
    from scripts import gap_pr_monitor as monitor
    from tests.test_gap_pr_monitor import FakeUpdater, _gate
    from dataclasses import replace as dreplace
    urls = ["https://github.com/acme/one/pull/1", "https://github.com/acme/two/pull/2"]
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"pull-requests": [
        {"repo": repo, "pr-url": url, "pr-status": "new", "builds": []}
        for repo, url in zip(("one", "two"), urls)
    ]}))
    call_count = {url: 0 for url in urls}
    def decide(url, **kwargs):
        call_count[url] += 1
        d = _gate(url, "success", "success")
        # First PR should be skipped (e.g. already ignored)
        if url == urls[0] and call_count[url] == 1:
            return dreplace(d, skip_status_post=True)
        return d
    updater = FakeUpdater(check_name="gated artifacts promoter")
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setattr(monitor, "fetch_component_repo_map", lambda runner: {})
    monkeypatch.setattr(monitor, "_decide_url", decide)
    monitor.run_monitor(path, gh_runner=lambda *_: "",
                        updater_factory=lambda **kwargs: updater)
    # skip_status_post decision should NOT be refreshed (only 1 call)
    assert call_count[urls[0]] == 1
    # Normal decision IS refreshed (2 calls)
    assert call_count[urls[1]] == 2


def test_refresh_passes_retry_manager(tmp_path, monkeypatch):
    """The retry_manager parameter is passed through to _decide_url during refresh."""
    from scripts import gap_pr_monitor as monitor
    from tests.test_gap_pr_monitor import FakeUpdater, _gate
    urls = ["https://github.com/acme/one/pull/1"]
    path = tmp_path / "state.json"
    path.write_text(json.dumps({"pull-requests": [
        {"repo": "one", "pr-url": urls[0], "pr-status": "new", "builds": []}
    ]}))
    retry_managers_seen = []
    def decide(url, **kwargs):
        retry_managers_seen.append(kwargs.get("retry_manager"))
        return _gate(url, "success", "success")
    updater = FakeUpdater(check_name="gated artifacts promoter")
    monkeypatch.setenv("GAP_BUILD_STATUS_SOURCE", "konflux")
    monkeypatch.setenv("GAP_AUTO_RETRY_BUILDS", "true")
    monkeypatch.setattr(monitor, "fetch_component_repo_map", lambda runner: {})
    monkeypatch.setattr(monitor, "_decide_url", decide)
    monitor.run_monitor(path, gh_runner=lambda *_: "",
                        updater_factory=lambda **kwargs: updater)
    # Both first-pass and refresh should receive a retry_manager
    assert len(retry_managers_seen) == 2
    assert retry_managers_seen[1] is not None

def test_newer_matching_run_without_build_type_cannot_authorize_old_success():
    newer = run(name="r2", created="2026-11-05T11:00:00Z", status="Unknown", reason="Running")
    del newer["metadata"]["labels"]["pipelines.appstudio.openshift.io/type"]
    with pytest.raises(KonfluxQueryError, match="build type"):
        observe([run(), newer])


def test_nonbuild_run_with_explicit_type_does_not_replace_build_success():
    other = run(name="integration", created="2026-11-05T11:00:00Z", status="False")
    other["metadata"]["labels"]["pipelines.appstudio.openshift.io/type"] = "test"
    assert observe([run(), other]).status == "success"


def test_successful_explicit_refresh_clears_a_cached_query_error():
    denied = True
    def fetch(url):
        if denied:
            raise KonfluxQueryError("Temporary archive failure")
        return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
    api = client(fetch)
    api.prefetch_prs([(REPO, 123, SHA)])
    denied = False
    query = dict(repo=REPO, number=123, sha=SHA, components={COMPONENT})
    assert api.observe(**query, refresh=True).status == "success"
    assert api.observe(**query).status == "success"

def test_archived_run_missing_type_is_not_hidden_by_server_side_filtering():
    newer = run(name="r2", created="2026-11-05T11:00:00Z", status="Unknown", reason="Running")
    del newer["metadata"]["labels"]["pipelines.appstudio.openshift.io/type"]
    def fetch(url):
        if "cluster.example" in url:
            return {"metadata": {"resourceVersion": "1"}, "items": [run()]}
        selector = parse_qs(urlsplit(url).query)["labelSelector"][0]
        # Model Kubernetes label filtering: a type selector would omit this run.
        return {"metadata": {}, "items": [] if "type=build" in selector else [newer]}
    with pytest.raises(KonfluxQueryError, match="build type"):
        client(fetch).observe(repo=REPO, number=123, sha=SHA, components={COMPONENT})


@pytest.mark.parametrize("status,expected", [("True", "success"), ("False", "failure"), ("Unknown", "pending")])
def test_full_pac_annotation_matches_template_when_label_is_shortened(status, expected):
    item = run(status=status)
    full = "odh-data-science-pipelines-operator-controller-on-pull-request-54976"
    key = "pipelinesascode.tekton.dev/original-prname"
    item["metadata"]["annotations"][key] = full
    item["metadata"]["labels"][key] = "ata-science-pipelines-operator-controller-on-pull-request-54976"
    assert observe([item], pipeline_names={full}).status == expected


def test_label_cannot_override_a_different_full_pipeline_annotation():
    item = run()
    key = "pipelinesascode.tekton.dev/original-prname"
    item["metadata"]["labels"][key] = "expected"
    item["metadata"]["annotations"][key] = "different-template"
    assert observe([item], pipeline_names={"expected"}).status == "missing"


def test_same_shortened_label_does_not_hide_distinct_pipeline_origins():
    first = run()
    second = run(name="r2", created="2026-11-05T11:00:00Z")
    key = "pipelinesascode.tekton.dev/original-prname"
    for item, prefix in [(first, "first"), (second, "second")]:
        item["metadata"]["annotations"][key] = prefix + "-" + "x" * 65
        item["metadata"]["labels"][key] = "x" * 60
    with pytest.raises(KonfluxQueryError, match="pipeline identities"):
        observe([first, second])
