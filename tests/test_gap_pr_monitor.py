from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from lib.gap_pr_gates import RepositoryGateDecision
from lib.pr_status_updater import (
    GhCommandError,
    PullHeadInfo,
    PullRequestRef,
    StatusUpdateResult,
)
from scripts.gap_pr_monitor import (
    DEFERRED_CHILD_GREEN_DESCRIPTION,
    EARLY_GATE_BUILD_IN_PROGRESS_LABEL,
    EARLY_GATE_BUILD_LINK_MARKER,
    EARLY_GATE_COMMENT_BODY,
    EARLY_GATE_TRIGGERED_BATCH_KEY,
    EARLY_GATE_TRIGGERED_COMMIT_KEY,
    EARLY_GATE_TRIGGER_PENDING_BATCH_KEY,
    EARLY_GATE_RETRY_COUNT_KEY,
    LATEST_LEADER_PR_SENTINEL,
    GapPrMonitorError,
    MonitorResult,
    OpenLeaderPr,
    PrDecision,
    PrMergeInfo,
    PublishResult,
    append_github_output,
    apply_overall_status,
    apply_pr_statuses,
    apply_success_statuses,
    child_batch_identity,
    children_batch_concluded,
    classify_pr,
    compute_overall_status,
    early_gate_comment_already_present,
    early_gate_retry_identity,
    extract_pr_urls,
    extract_trigger_id_from_labels,
    fetch_pr_merge_info,
    list_open_leader_prs,
    load_state,
    main,
    post_early_gate_trigger_comment,
    set_early_gate_build_in_progress_label,
    upsert_early_gate_build_link_comment,
    post_leader_conclusion,
    publish_state,
    record_child_head_shas,
    render_leader_body_omit_ignored,
    resolve_inputs_for_cli,
    resolve_leader_pr_url_input,
    resolve_leader_repo,
    resolve_state_file,
    run_monitor,
    run_monitor_publish_and_signal,
    run_scheduled_monitors,
    run_stage1_monitor,
    save_state,
    should_defer_child_success_status,
    should_run_schedule_mode,
    split_labels_csv,
    sync_leader_body_omit_ignored,
    state_path_for_output,
    state_path_for_trigger,
    status_decision_for_post,
    verify_leader_head,
)


@pytest.fixture(autouse=True)
def history_merge_boundary(monkeypatch):
    # Coordinator tests already fake GitHub statuses and publication. Keep the
    # new GitHub mutation behind the same boundary; test_leader_history covers
    # its real command contract, SHA checks, and publication ordering offline.
    from unittest.mock import Mock
    operation = Mock()
    monkeypatch.setattr("scripts.gap_pr_monitor.prepare_leader_history_merge", operation)
    return operation


@pytest.fixture(autouse=True)
def component_mapping(monkeypatch):
    # These tests stub repository decisions; mapping behavior is tested separately.
    monkeypatch.setattr("scripts.gap_pr_monitor.fetch_component_repo_map", lambda runner: {})


def _fake_child_monitor(
    monkeypatch: pytest.MonkeyPatch,
    *,
    statuses: dict[str, str],
    overall: str | None,
    child_head_changed: bool = False,
) -> None:
    """Stand in for gate evaluation so coordinator tests cover publish ordering."""

    def fake_run(state_path, **kwargs):
        import scripts.gap_pr_monitor as mod
        from lib.gap_promotion_gates import (
            apply_component_builds_from_children,
            derive_legacy_overall_status,
        )

        path = Path(state_path)
        payload = json.loads(path.read_text(encoding="utf-8"))
        mod.apply_pr_statuses(payload, statuses)
        if overall is not None:
            mod.apply_overall_status(payload, overall)
        else:
            apply_component_builds_from_children(payload)
        derived = derive_legacy_overall_status(payload)
        if not kwargs.get("dry_run"):
            mod.save_state(path, payload)
        return MonitorResult(
            state_path=path,
            updated_urls=list(statuses),
            skipped_urls=[],
            merge_failure_urls=[
                url for url, status in statuses.items() if status == "merge-failure"
            ],
            success_urls=[url for url, status in statuses.items() if status == "success"],
            dry_run=bool(kwargs.get("dry_run")),
            overall_status=derived if derived is not None else overall,
            child_head_changed=child_head_changed,
        )

    monkeypatch.setattr("scripts.gap_pr_monitor.run_monitor", fake_run)
    # Coordinator always syncs Leader body after publish; stub network for unit tests.
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.sync_leader_body_omit_ignored",
        lambda *a, **k: False,
    )


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------


def _sample_state() -> dict[str, Any]:
    return {
        "pull-requests": [
            {
                "repo": "kserve-branch",
                "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                "pr-status": "new",
                "builds": [],
            },
            {
                "repo": "kubeflow",
                "pr-url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
                "pr-status": "new",
                "builds": [],
            },
        ]
    }


def _info(
    *,
    url: str = "https://github.com/rhoai-rhtap/kserve-branch/pull/99",
    state: str = "OPEN",
    mergeable: str | None = "MERGEABLE",
    merge_state_status: str | None = "CLEAN",
) -> PrMergeInfo:
    pr = PullRequestRef("rhoai-rhtap", "kserve-branch", 99)
    return PrMergeInfo(
        url=url,
        pr=pr,
        state=state,
        mergeable=mergeable,
        merge_state_status=merge_state_status,
    )


class FakeUpdater:
    """Records post_status_for_pr calls for assertions."""

    def __init__(self, *, check_name: str, dry_run: bool = False) -> None:
        self.check_name = check_name
        self.dry_run = dry_run
        self.posts: list[tuple[str, str, dict]] = []
        self.fail_urls: set[str] = set()
        self.head_sha: str = "published-sha-abc"

    def get_pull_head(self, pr: PullRequestRef) -> PullHeadInfo:
        return PullHeadInfo(
            sha=self.head_sha,
            status_owner=pr.owner,
            status_repo=pr.repo,
            pr_state="OPEN",
        )

    def post_status_for_pr(self, pr_url: str, status: str, **kwargs):
        if pr_url in self.fail_urls:
            raise RuntimeError(f"boom posting {pr_url}")
        self.posts.append((pr_url, status, kwargs))
        slug, number_s = pr_url.split("github.com/")[1].split("/pull/")
        owner, repo = slug.split("/")
        return StatusUpdateResult(
            pr=PullRequestRef(owner, repo, int(number_s.rstrip("/"))),
            head_sha=str(kwargs.get("head_sha") or self.head_sha),
            state="failure" if status == "failure" else "success",
            context=self.check_name,
            dry_run=self.dry_run,
            skipped=False,
        )


def _gh_payloads_by_number(mapping: dict[str, dict]) -> Any:
    def fake_gh(args: list[str]) -> str:
        # Expected: pr view <n> -R owner/repo --json ...
        assert args[0] == "pr"
        assert args[1] == "view"
        number = args[2]
        assert args[3] == "-R"
        assert "--json" in args
        if number not in mapping:
            raise GhCommandError(["gh", *args], 1, f"PR {number} not found")
        return json.dumps(mapping[number])

    return fake_gh


# ---------------------------------------------------------------------------
# state.json load / save / extract
# ---------------------------------------------------------------------------


# Loading valid state must preserve the ordered child-PR URLs.
def test_load_and_extract_pr_urls(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())
    payload = load_state(path)
    assert extract_pr_urls(payload) == [
        "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
        "https://github.com/rhoai-rhtap/kubeflow/pull/85",
    ]


# Saving state must create its missing parent directories.
def test_save_state_creates_parent_dirs(tmp_path: Path) -> None:
    path = tmp_path / "GAP Leaders" / "2026-09-25_gap-abc" / "state.json"
    save_state(path, _sample_state())
    assert path.is_file()


# A missing state file must produce a clear monitor error.
def test_load_state_missing_file(tmp_path: Path) -> None:
    with pytest.raises(GapPrMonitorError, match="not found"):
        load_state(tmp_path / "missing.json")


# Malformed JSON must not be accepted as Leader state.
def test_load_state_rejects_invalid_json(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("{not-json", encoding="utf-8")
    with pytest.raises(GapPrMonitorError, match="Invalid JSON"):
        load_state(path)


# Leader state must be an object rather than another JSON value.
def test_load_state_rejects_non_object(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text("[]\n", encoding="utf-8")
    with pytest.raises(GapPrMonitorError, match="object"):
        load_state(path)


# Leader state must contain the required child-PR array.
def test_load_state_requires_pull_requests_array(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    path.write_text('{"pull-requests": {}}\n', encoding="utf-8")
    with pytest.raises(GapPrMonitorError, match="pull-requests"):
        load_state(path)


# Every child entry must supply its PR URL.
def test_extract_pr_urls_requires_pr_url() -> None:
    with pytest.raises(GapPrMonitorError, match="pr-url"):
        extract_pr_urls({"pull-requests": [{"repo": "x", "pr-status": "new"}]})


# Non-object child entries must be rejected before URL extraction.
def test_extract_pr_urls_rejects_non_object_entry() -> None:
    with pytest.raises(GapPrMonitorError, match="must be an object"):
        extract_pr_urls({"pull-requests": ["not-an-object"]})


# Blank PR URLs must not be accepted as usable child references.
def test_extract_pr_urls_rejects_blank_pr_url() -> None:
    with pytest.raises(GapPrMonitorError, match="pr-url"):
        extract_pr_urls({"pull-requests": [{"repo": "x", "pr-url": "  "}]})


# Applying successful URLs must update only their matching children.
def test_apply_success_statuses() -> None:
    payload = _sample_state()
    apply_success_statuses(
        payload, ["https://github.com/rhoai-rhtap/kserve-branch/pull/15"]
    )
    assert payload["pull-requests"][0]["pr-status"] == "success"
    assert payload["pull-requests"][1]["pr-status"] == "new"


# Mixed decisions must preserve each child's distinct failure or success outcome.
def test_apply_pr_statuses_mixed() -> None:
    payload = _sample_state()
    apply_pr_statuses(
        payload,
        {
            "https://github.com/rhoai-rhtap/kserve-branch/pull/15": "merge-failure",
            "https://github.com/rhoai-rhtap/kubeflow/pull/85": "success",
        },
    )
    assert payload["pull-requests"][0]["pr-status"] == "merge-failure"
    assert payload["pull-requests"][1]["pr-status"] == "success"


# Decisions for unknown URLs must not alter existing child entries.
def test_apply_pr_statuses_ignores_unknown_urls() -> None:
    payload = _sample_state()
    apply_pr_statuses(payload, {"https://example.com/pull/1": "success"})
    assert all(e["pr-status"] == "new" for e in payload["pull-requests"])


# ---------------------------------------------------------------------------
# trigger id / state path resolution (RHOAIENG-93564)
# ---------------------------------------------------------------------------


# A valid trigger must resolve its own dated Leader state file.
def test_state_path_for_trigger(tmp_path: Path) -> None:
    tid = "gap-4e997b5f8c224668b51d2fc8b4677495"
    expected = tmp_path / "GAP Leaders" / f"2026-09-25_{tid}" / "state.json"
    expected.parent.mkdir(parents=True)
    expected.write_text("{}\n", encoding="utf-8")
    path = state_path_for_trigger(tid, root=tmp_path)
    assert path == expected.resolve()


# Multiple dated folders for one trigger must resolve to the latest matching folder.
def test_state_path_for_trigger_picks_latest_dated_folder(tmp_path: Path) -> None:
    tid = "gap-abc123"
    older = tmp_path / "GAP Leaders" / f"2026-09-20_{tid}" / "state.json"
    newer = tmp_path / "GAP Leaders" / f"2026-09-25_{tid}" / "state.json"
    for p in (older, newer):
        p.parent.mkdir(parents=True)
        p.write_text("{}\n", encoding="utf-8")
    assert state_path_for_trigger(tid, root=tmp_path) == newer.resolve()


# Malformed trigger identifiers must fail rather than become filesystem paths.
@pytest.mark.parametrize(
    "bad_id",
    ["", "   ", "not-a-gap-id", "GAP-abc", "gap", "gap-", "foo-gap-1"],
)
def test_state_path_for_trigger_rejects_bad_id(bad_id: str) -> None:
    with pytest.raises(GapPrMonitorError, match="Invalid trigger id"):
        state_path_for_trigger(bad_id)


# An explicit state-file path must take precedence over discovery inputs.
def test_resolve_state_file_prefers_explicit(tmp_path: Path) -> None:
    explicit = tmp_path / "custom" / "state.json"
    explicit.parent.mkdir()
    explicit.write_text("{}\n", encoding="utf-8")
    resolved = resolve_state_file(state_file=str(explicit), trigger_id="gap-abc")
    assert resolved == explicit.resolve()


# A trigger identifier must resolve to its matching Leader state.
def test_resolve_state_file_from_trigger(tmp_path: Path) -> None:
    expected = tmp_path / "GAP Leaders" / "2026-09-25_gap-abc123" / "state.json"
    expected.parent.mkdir(parents=True)
    expected.write_text("{}\n", encoding="utf-8")
    resolved = resolve_state_file(trigger_id="gap-abc123", root=tmp_path)
    assert resolved == expected.resolve()


# A GAP label may identify the corresponding Leader state when no stronger input is supplied.
def test_resolve_state_file_from_gap_label(tmp_path: Path) -> None:
    expected = (
        tmp_path / "GAP Leaders" / "2026-09-25_gap-e2e20260923133000" / "state.json"
    )
    expected.parent.mkdir(parents=True)
    expected.write_text("{}\n", encoding="utf-8")
    resolved = resolve_state_file(
        labels=["gated-artifacts-promoter", "gap-e2e20260923133000", "other"],
        root=tmp_path,
    )
    assert resolved == expected.resolve()


# An explicit trigger identifier must take precedence over a conflicting label.
def test_resolve_state_file_trigger_id_wins_over_labels(tmp_path: Path) -> None:
    expected = tmp_path / "GAP Leaders" / "2026-09-25_gap-from-flag" / "state.json"
    expected.parent.mkdir(parents=True)
    expected.write_text("{}\n", encoding="utf-8")
    # distractor for the label path
    other = tmp_path / "GAP Leaders" / "2026-09-25_gap-from-label" / "state.json"
    other.parent.mkdir(parents=True)
    other.write_text("{}\n", encoding="utf-8")
    resolved = resolve_state_file(
        trigger_id="gap-from-flag",
        labels=["gap-from-label"],
        root=tmp_path,
    )
    assert resolved == expected.resolve()


# Extract a GAP trigger label when present, otherwise report no trigger.
def test_extract_trigger_id_from_labels() -> None:
    assert (
        extract_trigger_id_from_labels(
            ["gated-artifacts-promoter", "gap-abc", "x"]
        )
        == "gap-abc"
    )
    assert extract_trigger_id_from_labels(["gated-artifacts-promoter"]) is None
    assert extract_trigger_id_from_labels([]) is None


# Normalize comma-separated labels and tolerate absent or empty input.
def test_split_labels_csv() -> None:
    assert split_labels_csv("gated-artifacts-promoter, gap-abc ,x") == [
        "gated-artifacts-promoter",
        "gap-abc",
        "x",
    ]
    assert split_labels_csv("") == []
    assert split_labels_csv(None) == []


# Explicit CLI inputs must override environment-provided defaults.
def test_resolve_inputs_for_cli_prefers_cli_over_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GAP_STATE_FILE", "from-env.json")
    monkeypatch.setenv("GAP_TRIGGER_ID", "gap-from-env")
    monkeypatch.setenv("GAP_PR_LABELS", "gap-from-env-label")
    monkeypatch.setenv("GAP_LEADER_PR_URL", "https://github.com/org/leader/pull/1")
    state, trigger, labels, leader = resolve_inputs_for_cli(
        state_file="cli-state.json",
        trigger_id="gap-from-cli",
        labels=["gap-cli-label"],
        leader_pr_url="https://github.com/org/leader/pull/9",
    )
    assert state == "cli-state.json"
    assert trigger == "gap-from-cli"
    assert labels == ["gap-cli-label"]
    assert leader == "https://github.com/org/leader/pull/9"


# Missing CLI inputs may use the configured environment defaults.
def test_resolve_inputs_for_cli_reads_env_when_cli_empty(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GAP_STATE_FILE", "")
    monkeypatch.setenv("GAP_TRIGGER_ID", "gap-from-env")
    monkeypatch.setenv(
        "GAP_PR_LABELS", "gated-artifacts-promoter,gap-from-env-label"
    )
    monkeypatch.setenv("GAP_LEADER_PR_URL", "https://github.com/org/leader/pull/2")
    state, trigger, labels, leader = resolve_inputs_for_cli(
        state_file=None,
        trigger_id=None,
        labels=None,
        leader_pr_url=None,
    )
    assert state is None
    assert trigger == "gap-from-env"
    assert labels == ["gated-artifacts-promoter", "gap-from-env-label"]
    assert leader == "https://github.com/org/leader/pull/2"


# GitHub output must use the expected repository-relative state path.
def test_append_github_output_and_relative_path(tmp_path: Path) -> None:
    out = tmp_path / "github_output"
    root = tmp_path / "repo"
    state = root / "GAP Leaders" / "2026-09-25_gap-x" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text("{}\n", encoding="utf-8")
    append_github_output(
        "state_path",
        state_path_for_output(state, repo_root=root),
        output_file=str(out),
    )
    assert out.read_text(encoding="utf-8") == "state_path=GAP Leaders/2026-09-25_gap-x/state.json\n"


# CI environment inputs must resolve state and emit its path through GitHub output.
def test_main_writes_github_output_from_ci_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "leader"
    state = root / "GAP Leaders" / "2026-09-25_gap-cienv" / "state.json"
    state.parent.mkdir(parents=True)
    state.write_text(json.dumps(_sample_state()), encoding="utf-8")
    out = tmp_path / "out"
    monkeypatch.setenv("GAP_TRIGGER_ID", "gap-cienv")
    monkeypatch.setenv("GITHUB_OUTPUT", str(out))
    monkeypatch.chdir(root)

    def fake_run(path: Path, **kwargs: Any) -> MonitorResult:
        return MonitorResult(
            state_path=path,
            updated_urls=[],
            skipped_urls=[],
            merge_failure_urls=[],
            success_urls=[],
            dry_run=True,
        )

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.run_monitor", fake_run
    )
    assert main(["--repo-root", str(root), "--dry-run"]) == 0
    assert "state_path=GAP Leaders/2026-09-25_gap-cienv/state.json" in out.read_text(
        encoding="utf-8"
    )


# Directory fallback is safe only when exactly one Leader state is available.
def test_resolve_state_file_gap_dir_fallback_exactly_one(tmp_path: Path) -> None:
    only = tmp_path / "GAP Leaders" / "2026-09-25_gap-onlyone" / "state.json"
    only.parent.mkdir(parents=True)
    only.write_text("{}\n", encoding="utf-8")
    # distractor at repo root must NOT be picked
    other = tmp_path / "gap-distractor" / "state.json"
    other.parent.mkdir()
    other.write_text("{}\n", encoding="utf-8")

    resolved = resolve_state_file(root=tmp_path, allow_gap_dir_fallback=True)
    assert resolved == only.resolve()


# Ambiguous directory fallback must fail instead of choosing an arbitrary Leader.
def test_resolve_state_file_gap_dir_fallback_rejects_many(tmp_path: Path) -> None:
    for name in ("gap-one", "gap-two"):
        p = tmp_path / "GAP Leaders" / f"2026-09-25_{name}" / "state.json"
        p.parent.mkdir(parents=True)
        p.write_text("{}\n", encoding="utf-8")
    with pytest.raises(GapPrMonitorError, match="Multiple GAP Leaders"):
        resolve_state_file(root=tmp_path, allow_gap_dir_fallback=True)


# Missing concrete state-selection inputs must produce an explicit error.
def test_resolve_state_file_requires_concrete_source() -> None:
    with pytest.raises(GapPrMonitorError, match="Cannot locate state.json"):
        resolve_state_file()


# Unrelated state files must never be discovered through an unrestricted fallback search.
def test_resolve_state_file_no_loose_find_without_fallback(tmp_path: Path) -> None:
    """Without gap-* label/trigger, random state.json must NOT be used."""
    loose = tmp_path / "random" / "state.json"
    loose.parent.mkdir()
    loose.write_text("{}\n", encoding="utf-8")
    with pytest.raises(GapPrMonitorError, match="Cannot locate state.json"):
        resolve_state_file(root=tmp_path, allow_gap_dir_fallback=False)


# ---------------------------------------------------------------------------
# fetch_pr_merge_info — uses gh pr view --json (mocked)
# ---------------------------------------------------------------------------


# PR inspection must request the expected GitHub fields and parse merge metadata correctly.
def test_fetch_pr_merge_info_builds_gh_command_and_parses() -> None:
    seen: list[list[str]] = []

    def fake_gh(args: list[str]) -> str:
        seen.append(list(args))
        return json.dumps(
            {
                "state": "OPEN",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/20",
            }
        )

    info = fetch_pr_merge_info(
        "https://github.com/rhoai-rhtap/kserve-branch/pull/20",
        gh_runner=fake_gh,
    )
    assert seen[0] == [
        "pr",
        "view",
        "20",
        "-R",
        "rhoai-rhtap/kserve-branch",
        "--json",
        "state,mergeable,mergeStateStatus,url",
    ]
    assert info.mergeable == "CONFLICTING"
    assert info.merge_state_status == "DIRTY"
    assert info.state == "OPEN"
    assert info.pr.number == 20


# Null mergeability fields must remain unknown rather than become conflicts.
def test_fetch_pr_merge_info_handles_null_mergeable() -> None:
    def fake_gh(args: list[str]) -> str:
        return json.dumps(
            {
                "state": "open",
                "mergeable": None,
                "mergeStateStatus": None,
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/20",
            }
        )

    info = fetch_pr_merge_info(
        "https://github.com/rhoai-rhtap/kserve-branch/pull/20",
        gh_runner=fake_gh,
    )
    assert info.mergeable is None
    assert info.merge_state_status is None
    assert info.state == "OPEN"


# Malformed GitHub JSON must raise a monitor error.
def test_fetch_pr_merge_info_invalid_json() -> None:
    def fake_gh(args: list[str]) -> str:
        return "not-json{"

    with pytest.raises(GapPrMonitorError, match="Invalid JSON"):
        fetch_pr_merge_info(
            "https://github.com/rhoai-rhtap/kserve-branch/pull/20",
            gh_runner=fake_gh,
        )


# Invalid PR URLs must be rejected before constructing an inspection request.
def test_fetch_pr_merge_info_invalid_url() -> None:
    with pytest.raises(ValueError):
        fetch_pr_merge_info("not-a-url", gh_runner=lambda a: "{}")


# ---------------------------------------------------------------------------
# classify_pr — conflict vs success vs merged
# ---------------------------------------------------------------------------


# Explicit conflicting mergeability must produce a merge-failure decision.
def test_classify_conflicting_mergeable() -> None:
    decision = classify_pr(
        _info(mergeable="CONFLICTING", merge_state_status="DIRTY"),
        retry_unknown=False,
    )
    assert decision.pr_status == "merge-failure"
    assert decision.cli_status == "failure"
    assert "merge conflict" in decision.description


# A dirty merge state is sufficient conflict evidence even without a matching mergeable value.
def test_classify_dirty_merge_state_alone() -> None:
    """DIRTY in mergeStateStatus is enough even if mergeable is odd."""
    decision = classify_pr(
        _info(mergeable="MERGEABLE", merge_state_status="DIRTY"),
        retry_unknown=False,
    )
    assert decision.pr_status == "merge-failure"


# A mergeable PR may pass the mergeability stage without skipping status publication.
def test_classify_mergeable_success() -> None:
    decision = classify_pr(
        _info(mergeable="MERGEABLE", merge_state_status="CLEAN"),
        retry_unknown=False,
    )
    assert decision.pr_status == "success"
    assert decision.cli_status == "completed"
    assert decision.skip_status_post is False


# Non-conflict merge states must not be mislabeled as merge failures.
@pytest.mark.parametrize("merge_state", ["CLEAN", "UNSTABLE", "BEHIND", "BLOCKED", "HAS_HOOKS"])
def test_classify_non_conflict_merge_states_are_success(merge_state: str) -> None:
    decision = classify_pr(
        _info(mergeable="MERGEABLE", merge_state_status=merge_state),
        retry_unknown=False,
    )
    assert decision.pr_status == "success"


# Already merged PRs must skip further child-status publication.
def test_classify_already_merged_skips_post() -> None:
    decision = classify_pr(
        _info(state="MERGED", mergeable=None, merge_state_status=None),
        retry_unknown=False,
    )
    assert decision.pr_status == "success"
    assert decision.skip_status_post is True


# Unknown mergeability may resolve after the bounded retry delay without a false conflict.
def test_classify_unknown_retries_then_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.time.sleep", lambda s: sleeps.append(s)
    )
    calls = {"n": 0}

    def fake_gh(args: list[str]) -> str:
        calls["n"] += 1
        return json.dumps(
            {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/99",
            }
        )

    decision = classify_pr(
        _info(mergeable="UNKNOWN", merge_state_status=None),
        gh_runner=fake_gh,
        retry_unknown=True,
    )
    assert sleeps == [1.5]
    assert calls["n"] == 1
    assert decision.pr_status == "success"


# A retry that establishes a conflict must return a failure decision.
def test_classify_unknown_retries_then_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("scripts.gap_pr_monitor.time.sleep", lambda s: None)

    def fake_gh(args: list[str]) -> str:
        return json.dumps(
            {
                "state": "OPEN",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/99",
            }
        )

    decision = classify_pr(
        _info(mergeable=None, merge_state_status=None),
        gh_runner=fake_gh,
        retry_unknown=True,
    )
    assert decision.pr_status == "merge-failure"


# ---------------------------------------------------------------------------
# run_stage1_monitor end-to-end (mocked gh + updater)
# ---------------------------------------------------------------------------


# Stage-one monitoring must persist distinct child decisions without directly concluding the
# Leader.
def test_run_stage1_monitor_posts_success_and_merge_failure(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())
    updater_holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        updater_holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return updater_holder["u"]

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "OPEN",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            },
            "85": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
            },
        }
    )

    result = run_stage1_monitor(path, updater_factory=factory, gh_runner=fake_gh)
    posts = updater_holder["u"].posts
    assert set(result.merge_failure_urls) == {
        "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    }
    assert set(result.success_urls) == {
        "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    }
    assert ("https://github.com/rhoai-rhtap/kserve-branch/pull/15", "failure") in [
        (u, s) for u, s, _ in posts
    ]
    assert ("https://github.com/rhoai-rhtap/kubeflow/pull/85", "pending") in [
        (u, s) for u, s, _ in posts
    ]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["pull-requests"][0]["pr-status"] == "merge-failure"
    assert saved["pull-requests"][1]["pr-status"] == "success"
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "failure"
    assert result.overall_status == "failure"
    assert result.leader_status_posted is False


# Merged children remain successful in state but receive no redundant status post.
def test_run_stage1_monitor_skips_status_for_merged(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "MERGED",
                "mergeable": None,
                "mergeStateStatus": None,
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            }
        }
    )
    result = run_stage1_monitor(path, updater_factory=factory, gh_runner=fake_gh)
    assert holder["u"].posts == []
    assert result.skipped_urls == [
        "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    ]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved["pull-requests"][0]["pr-status"] == "success"
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "success"
    assert result.overall_status == "early-gate-triggered"


# Pending children keep the batch open; all-success waits for early gates and terminal failure
# concludes it.
def test_compute_overall_status_in_progress_and_terminal() -> None:
    assert (
        compute_overall_status(
            {
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "new",
                        "builds": [],
                    }
                ]
            }
        )
        is None
    )
    assert (
        compute_overall_status(
            {
                "promotion-gates": [
                    {"id": "component-builds", "required": True, "status": "pending"},
                    {"id": "early-gate-build", "required": True, "status": "pending"},
                    {"id": "early-gate-test", "required": True, "status": "pending"},
                ],
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "success",
                        "builds": [],
                    },
                ]
            }
        )
        == "early-gate-triggered"
    )
    assert (
        compute_overall_status(
            {
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "merge-failure",
                        "builds": [],
                    },
                ]
            }
        )
        == "failure"
    )


# An empty child batch must not be treated as a completed promotion.
def test_compute_overall_status_empty_prs() -> None:
    assert compute_overall_status({"pull-requests": []}) is None


# An all-conflict batch must conclude with failure.
def test_compute_overall_status_all_merge_failure() -> None:
    assert (
        compute_overall_status(
            {
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "merge-failure",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "merge-failure",
                        "builds": [],
                    },
                ]
            }
        )
        == "failure"
    )


# One failed child is sufficient for failure once all children have concluded.
def test_compute_overall_status_two_success_one_failure() -> None:
    assert (
        compute_overall_status(
            {
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "c",
                        "pr-url": "https://github.com/o/c/pull/3",
                        "pr-status": "merge-failure",
                        "builds": [],
                    },
                ]
            }
        )
        == "failure"
    )


# New children must keep a mixed batch in progress.
def test_compute_overall_status_mixed_with_new_stays_in_progress() -> None:
    assert (
        compute_overall_status(
            {
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "new",
                        "builds": [],
                    },
                ]
            }
        )
        is None
    )


# Pending builds must not be treated as terminal stage-one outcomes.
def test_compute_overall_status_build_pending_not_stage1_final() -> None:
    assert (
        compute_overall_status(
            {
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "build-pending",
                        "builds": [],
                    },
                ]
            }
        )
        is None
    )


# Overall outcomes must be projected into structured gates while clearing the legacy status
# field.
def test_apply_overall_status_set_and_clear() -> None:
    from lib.gap_promotion_gates import get_gate_status

    payload: dict[str, Any] = {"pull-requests": []}
    apply_overall_status(payload, "success")
    assert "overall-status" not in payload
    assert get_gate_status(payload, "component-builds") == "success"
    assert get_gate_status(payload, "early-gate-build") == "success"
    apply_overall_status(payload, "failure")
    assert "overall-status" not in payload
    assert get_gate_status(payload, "component-builds") == "failure"
    apply_overall_status(payload, None)
    assert "overall-status" not in payload


# Invalid overall-status values must fail validation.
def test_apply_overall_status_rejects_invalid() -> None:
    with pytest.raises(GapPrMonitorError, match="Invalid overall-status"):
        apply_overall_status({"pull-requests": []}, "pending")


# After publication, an all-success batch must trigger early gates instead of concluding the
# Leader.
def test_run_stage1_monitor_posts_leader_conclusion_status(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ],
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    _fake_child_monitor(
        monkeypatch, statuses={child: "success"}, overall="early-gate-triggered"
    )
    leader = "https://github.com/red-hat-data-services/gated-artifacts-promoter/pull/12"
    publish_calls: list[str] = []
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.post_early_gate_trigger_comment",
        lambda *a, **k: True,
    )

    def fake_publish(repo_root, state_path, head_ref, **kwargs):
        publish_calls.append(head_ref)
        saved_before = json.loads(Path(state_path).read_text(encoding="utf-8"))
        assert "overall-status" not in saved_before
        gates = {g["id"]: g["status"] for g in saved_before["promotion-gates"]}
        assert gates["component-builds"] == "success"
        return PublishResult(sha="a" * 40, committed=True)

    import scripts.gap_pr_monitor as mod
    # Restore the real publisher after this test; rollover tests exercise real Git.
    monkeypatch.setattr(mod, "publish_state", fake_publish)
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
    )
    assert result.overall_status == "early-gate-triggered"
    assert result.leader_status_posted is False
    assert result.early_gate_comment_posted is True
    assert result.published_sha == "a" * 40
    assert publish_calls == ["leader-branch", "leader-branch"]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "success"


# Stage-one failure may update component gates but must not directly green the Leader.
def test_run_stage1_monitor_writes_failure_without_leader_automerge(
    tmp_path: Path,
) -> None:
    """Stage-1 path alone does not post Leader green (coordinator owns that)."""
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ],
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "OPEN",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            }
        }
    )
    leader = "https://github.com/red-hat-data-services/gated-artifacts-promoter/pull/12"
    result = run_stage1_monitor(
        path,
        updater_factory=factory,
        gh_runner=fake_gh,
    )
    assert result.overall_status == "failure"
    assert result.leader_status_posted is False
    assert all(u != leader for u, _s, _k in holder["u"].posts)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "failure"


# Three successful children must still wait for early gates rather than conclude the Leader.
def test_run_stage1_monitor_three_children_all_success_posts_leader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "modelmesh-serving",
                    "pr-url": "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67",
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    _fake_child_monitor(
        monkeypatch,
        statuses={
            "https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success",
            "https://github.com/rhoai-rhtap/kubeflow/pull/85": "success",
            "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67": "success",
        },
        overall="early-gate-triggered",
    )
    leader = "https://github.com/red-hat-data-services/gated-artifacts-promoter/pull/99"
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.post_early_gate_trigger_comment",
        lambda *a, **k: True,
    )

    def fake_publish(repo_root, state_path, head_ref, **kwargs):
        return PublishResult(sha="a" * 40, committed=True)

    import scripts.gap_pr_monitor as mod
    # Restore the real publisher after this test; rollover tests exercise real Git.
    monkeypatch.setattr(mod, "publish_state", fake_publish)
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
    )
    assert result.overall_status == "early-gate-triggered"
    assert result.leader_status_posted is False
    assert result.early_gate_comment_posted is True
    assert len(result.success_urls) == 3
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "success"
    assert all(e["pr-status"] == "success" for e in saved["pull-requests"])
    assert saved[EARLY_GATE_TRIGGERED_BATCH_KEY] == child_batch_identity(saved)
    assert saved[EARLY_GATE_TRIGGERED_COMMIT_KEY] == "a" * 40
    assert EARLY_GATE_TRIGGER_PENDING_BATCH_KEY not in saved


# A stage-one mixed failure must not bypass the coordinator's Leader-publication boundary.
def test_run_stage1_monitor_two_success_one_failure_no_leader_signal(
    tmp_path: Path,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "modelmesh-serving",
                    "pr-url": "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67",
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            },
            "85": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
            },
            "67": {
                "state": "OPEN",
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
                "url": "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67",
            },
        }
    )
    leader = "https://github.com/red-hat-data-services/gated-artifacts-promoter/pull/99"
    result = run_stage1_monitor(
        path,
        updater_factory=factory,
        gh_runner=fake_gh,
    )
    assert result.overall_status == "failure"
    assert result.leader_status_posted is False
    assert all(u != leader for u, _s, _k in holder["u"].posts)
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "failure"


# Without a Leader URL, persist component success and warn rather than post a Leader status.
def test_run_stage1_monitor_all_success_without_leader_url_writes_overall(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={"https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success"},
        overall="early-gate-triggered",
    )

    def fake_publish(repo_root, state_path, head_ref, **kwargs):
        return PublishResult(sha="published-sha-abc", committed=True)

    import scripts.gap_pr_monitor as mod
    # Restore the real publisher after this test; rollover tests exercise real Git.
    monkeypatch.setattr(mod, "publish_state", fake_publish)
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=None,
        publish=True,
        updater_factory=FakeUpdater,
    )
    assert result.overall_status == "early-gate-triggered"
    assert result.leader_status_posted is False
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "success"
    err = capsys.readouterr().err
    assert "no Leader PR URL" in err


# Dry-run monitoring must leave stored child statuses unchanged.
def test_run_stage1_monitor_dry_run_does_not_write(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            },
            "85": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
            },
        }
    )
    run_stage1_monitor(
        path, dry_run=True, updater_factory=FakeUpdater, gh_runner=fake_gh
    )
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert all(e["pr-status"] == "new" for e in saved["pull-requests"])
    assert "overall-status" not in saved


# A monitor run with no child PRs must fail explicitly.
def test_run_stage1_monitor_empty_prs_raises(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(path, {"pull-requests": []})
    with pytest.raises(GapPrMonitorError, match="No pull requests"):
        run_stage1_monitor(
            path,
            updater_factory=FakeUpdater,
            gh_runner=lambda a: "{}",
        )


# Inspection errors must abort when continue-on-error is disabled.
def test_run_stage1_monitor_inspect_error_without_continue(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())

    def fake_gh(args: list[str]) -> str:
        raise GhCommandError(["gh", *args], 1, "api fail")

    with pytest.raises(GapPrMonitorError, match="Failed to inspect"):
        run_stage1_monitor(
            path, updater_factory=FakeUpdater, gh_runner=fake_gh
        )


# Continue-on-error must preserve successful partial progress but still report the failed run.
def test_run_stage1_monitor_continue_on_error_partial(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    def fake_gh(args: list[str]) -> str:
        number = args[2]
        if number == "15":
            raise GhCommandError(["gh", *args], 1, "gone")
        return json.dumps(
            {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
            }
        )

    with pytest.raises(GapPrMonitorError, match="failed during monitor"):
        run_stage1_monitor(
            path,
            continue_on_error=True,
            updater_factory=factory,
            gh_runner=fake_gh,
        )
    saved = json.loads(path.read_text(encoding="utf-8"))
    # Second PR still classified/persisted when continue_on_error
    assert saved["pull-requests"][1]["pr-status"] == "success"
    # Partial run must not conclude overall-status
    assert "overall-status" not in saved


# Failed status publication must surface as a monitor error.
def test_run_stage1_monitor_post_error_hard_fail(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )

    class BoomUpdater(FakeUpdater):
        def post_status_for_pr(self, pr_url, status, **kwargs):
            raise RuntimeError("status API 403")

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            }
        }
    )
    with pytest.raises(GapPrMonitorError, match="Failed to post status"):
        run_stage1_monitor(path, updater_factory=BoomUpdater, gh_runner=fake_gh)


# A caller-supplied description must reach the child-status update.
def test_run_stage1_monitor_description_override(tmp_path: Path) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kubeflow",
                    "pr-url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    fake_gh = _gh_payloads_by_number(
        {
            "85": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
            }
        }
    )
    run_stage1_monitor(
        path,
        description="custom desc",
        updater_factory=factory,
        gh_runner=fake_gh,
    )
    assert holder["u"].posts[0][2].get("description") == "custom desc"


# ---------------------------------------------------------------------------
# CLI main()
# ---------------------------------------------------------------------------


# The CLI must fail when it cannot identify a state file or trigger.
def test_main_requires_state_or_trigger() -> None:
    assert main([]) == 1


# A successful CLI run must report its decisions and status-publication summary.
def test_main_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())

    def fake_run(state_path, **kwargs):
        return MonitorResult(
            state_path=Path(state_path),
            updated_urls=["https://github.com/rhoai-rhtap/kserve-branch/pull/15"],
            skipped_urls=[],
            merge_failure_urls=[
                "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
            ],
            success_urls=["https://github.com/rhoai-rhtap/kubeflow/pull/85"],
            dry_run=False,
        )

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.run_monitor_publish_and_signal",
        lambda state_path, **kwargs: fake_run(state_path, **kwargs),
    )
    code = main(["--state-file", str(path)])
    assert code == 0
    out = capsys.readouterr().out
    assert "merge-failure:" in out
    assert "success:" in out
    assert "Posted status" in out


# A CLI trigger identifier must select the expected Leader state path.
def test_main_with_trigger_id(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    expected = tmp_path / "GAP Leaders" / "2026-09-25_gap-abc123" / "state.json"
    expected.parent.mkdir(parents=True)
    expected.write_text(json.dumps(_sample_state()), encoding="utf-8")
    seen: dict[str, Path] = {}

    def fake_run(state_path, **kwargs):
        seen["path"] = Path(state_path)
        return MonitorResult(
            state_path=Path(state_path),
            updated_urls=[],
            skipped_urls=[],
            merge_failure_urls=[],
            success_urls=[],
            dry_run=False,
        )

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.run_monitor_publish_and_signal",
        lambda state_path, **kwargs: fake_run(state_path, **kwargs),
    )
    code = main(["--trigger-id", "gap-abc123", "--repo-root", str(tmp_path)])
    assert code == 0
    assert seen["path"] == expected.resolve()


# Monitor errors must produce a failing CLI exit and diagnostic message.
def test_main_reports_monitor_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())

    def fake_run(state_path, **kwargs):
        raise GapPrMonitorError("nope")

    monkeypatch.setattr("scripts.gap_pr_monitor.run_monitor", fake_run)
    assert main(["--state-file", str(path)]) == 1
    assert "ERROR: nope" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# Scheduled monitor (RHOAIENG-97050)
# ---------------------------------------------------------------------------


# Open-Leader discovery must use the requested label and parse branch and label metadata.
def test_list_open_leader_prs_parses_gh_json() -> None:
    payload = [
        {
            "number": 28,
            "url": "https://github.com/org/gap/pull/28",
            "headRefName": "gap-leader/gap-abc",
            "labels": [
                {"name": "gated-artifacts-promoter"},
                {"name": "gap-abc"},
            ],
        }
    ]

    def fake_gh(args: list[str]) -> str:
        assert args[:2] == ["pr", "list"]
        assert "--label" in args
        return json.dumps(payload)

    leaders = list_open_leader_prs("org/gap", gh_runner=fake_gh)
    assert len(leaders) == 1
    assert leaders[0] == OpenLeaderPr(
        number=28,
        url="https://github.com/org/gap/pull/28",
        head_ref="gap-leader/gap-abc",
        labels=("gated-artifacts-promoter", "gap-abc"),
    )


# An explicit Leader URL must pass through without being replaced by discovery.
def test_resolve_leader_pr_url_input_passes_through_url() -> None:
    url = "https://github.com/org/gap/pull/99"
    assert (
        resolve_leader_pr_url_input(
            url,
            leader_repo="org/gap",
            gh_runner=lambda args: "[]",
        )
        == url
    )


# Latest-Leader selection must choose the highest open PR number.
def test_resolve_leader_pr_url_input_latest_picks_highest_number() -> None:
    payload = [
        {
            "number": 12,
            "url": "https://github.com/org/gap/pull/12",
            "headRefName": "leader-old",
            "labels": [{"name": "gated-artifacts-promoter"}],
        },
        {
            "number": 40,
            "url": "https://github.com/org/gap/pull/40",
            "headRefName": "leader-new",
            "labels": [{"name": "gated-artifacts-promoter"}],
        },
    ]

    def fake_gh(args: list[str]) -> str:
        return json.dumps(payload)

    resolved = resolve_leader_pr_url_input(
        LATEST_LEADER_PR_SENTINEL,
        leader_repo="org/gap",
        gh_runner=fake_gh,
    )
    assert resolved == "https://github.com/org/gap/pull/40"


# Latest-Leader selection must fail clearly when no open Leader exists.
def test_resolve_leader_pr_url_input_latest_errors_when_none_open() -> None:
    with pytest.raises(GapPrMonitorError, match="No open Leader PRs"):
        resolve_leader_pr_url_input(
            "latest_leader_pr",
            leader_repo="org/gap",
            gh_runner=lambda args: "[]",
        )


# Schedule mode must honor either its explicit flag or the configured event context.
def test_should_run_schedule_mode_from_flag_and_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("GITHUB_EVENT_NAME", raising=False)
    assert should_run_schedule_mode(schedule_flag=True) is True
    assert should_run_schedule_mode(schedule_flag=False) is False
    monkeypatch.setenv("GITHUB_EVENT_NAME", "schedule")
    assert should_run_schedule_mode(schedule_flag=False) is True


# Leader repository selection must prefer CLI input, then configured environment fallbacks.
def test_resolve_leader_repo_prefers_cli_then_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GAP_LEADER_REPO", "from/env")
    monkeypatch.setenv("GITHUB_REPOSITORY", "from/actions")
    assert resolve_leader_repo("cli/repo") == "cli/repo"
    assert resolve_leader_repo(None) == "from/env"
    monkeypatch.delenv("GAP_LEADER_REPO", raising=False)
    assert resolve_leader_repo(None) == "from/actions"


# A scheduled run with no open Leaders must exit successfully without doing work.
def test_run_scheduled_monitors_no_open_leaders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.list_open_leader_prs",
        lambda *args, **kwargs: [],
    )
    code = run_scheduled_monitors(tmp_path, leader_repo="org/gap", dry_run=True)
    assert code == 0
    assert "No open Leader PRs" in capsys.readouterr().out


# Scheduled monitoring must check out and publish each discovered Leader branch.
def test_run_scheduled_monitors_runs_each_leader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = (
        tmp_path
        / "GAP Leaders"
        / "2026-10-07_gap-abc"
        / "state.json"
    )
    state.parent.mkdir(parents=True)
    save_state(state, _sample_state())

    leaders = [
        OpenLeaderPr(
            number=28,
            url="https://github.com/org/gap/pull/28",
            head_ref="gap-leader/gap-abc",
            labels=("gated-artifacts-promoter", "gap-abc"),
        )
    ]
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.list_open_leader_prs",
        lambda *args, **kwargs: leaders,
    )
    checkouts: list[str] = []
    commits: list[str] = []

    def fake_checkout(repo_root, head_ref, **kwargs):
        checkouts.append(head_ref)

    monkeypatch.setattr("scripts.gap_pr_monitor.checkout_leader_branch", fake_checkout)

    seen: dict[str, object] = {}

    def fake_coord(state_path, **kwargs):
        commits.append(kwargs.get("head_ref") or "")
        seen["publish"] = kwargs.get("publish")
        seen["leader_pr_url"] = kwargs.get("leader_pr_url")
        return MonitorResult(
            state_path=Path(state_path),
            updated_urls=[],
            skipped_urls=[],
            merge_failure_urls=[],
            success_urls=["https://github.com/rhoai-rhtap/kserve-branch/pull/15"],
            dry_run=True,
            published_sha="deadbeef",
            leader_status_posted=True,
        )

    monkeypatch.setattr("scripts.gap_pr_monitor.run_monitor_publish_and_signal", fake_coord)

    code = run_scheduled_monitors(tmp_path, leader_repo="org/gap", dry_run=True)
    assert code == 0
    assert checkouts == ["gap-leader/gap-abc"]
    assert commits == ["gap-leader/gap-abc"]
    assert seen["publish"] is True
    assert seen["leader_pr_url"] == "https://github.com/org/gap/pull/28"


# Schedule mode must route the CLI to the scheduled coordinator with the resolved repository.
def test_main_schedule_uses_scheduled_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    called: dict[str, object] = {}

    def fake_scheduled(repo_root, **kwargs):
        called["repo_root"] = Path(repo_root)
        called["leader_repo"] = kwargs["leader_repo"]
        return 0

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.run_scheduled_monitors", fake_scheduled
    )
    code = main(
        [
            "--schedule",
            "--leader-repo",
            "org/gap",
            "--repo-root",
            str(tmp_path),
            "--dry-run",
        ]
    )
    assert code == 0
    assert called["repo_root"] == tmp_path
    assert called["leader_repo"] == "org/gap"


# ---------------------------------------------------------------------------
# Publish-then-signal ordering (RHOAIENG-97052)
# ---------------------------------------------------------------------------


# Publishing unchanged state must return the existing SHA without an empty commit.
def test_publish_state_returns_sha_without_empty_commit(
    tmp_path: Path,
) -> None:
    state = tmp_path / "GAP Leaders" / "2026-10-09_gap-x" / "state.json"
    state.parent.mkdir(parents=True)
    save_state(state, _sample_state())
    calls: list[list[str]] = []

    def fake_git(args, cwd=None):
        calls.append(list(args))
        if args[:2] == ["diff", "--cached"]:
            return ""
        if args[:2] == ["rev-parse", "HEAD"]:
            return "existing-sha"
        return ""

    published = publish_state(
        tmp_path,
        state,
        "leader-branch",
        git_runner=fake_git,
    )
    assert published.sha == "existing-sha"
    assert published.committed is False
    assert not any(c[:1] == ["commit"] for c in calls)


# A rejected push may perform the bounded fetch/rebase retry sequence.
def test_push_head_with_rebase_retries_after_rejection(tmp_path: Path) -> None:
    from scripts.gap_pr_monitor import _push_head_with_rebase

    calls: list[list[str]] = []
    push_attempts = [0]

    def fake_git(args, cwd=None):
        calls.append(list(args))
        if args[:1] == ["push"]:
            push_attempts[0] += 1
            if push_attempts[0] == 1:
                raise GapPrMonitorError(
                    "git push failed (1): rejected; fetch first"
                )
            return ""
        return ""

    _push_head_with_rebase(
        tmp_path,
        "gap-leader/gap-abc",
        git_runner=fake_git,
    )
    assert push_attempts[0] == 2
    assert ["fetch", "origin", "gap-leader/gap-abc"] in calls
    assert ["pull", "--rebase", "origin", "gap-leader/gap-abc"] in calls


# Exhausting push retries must surface rejection rather than report publication success.
def test_push_head_with_rebase_raises_after_max_attempts(tmp_path: Path) -> None:
    from scripts.gap_pr_monitor import _push_head_with_rebase

    def fake_git(args, cwd=None):
        if args[:1] == ["push"]:
            raise GapPrMonitorError("git push failed (1): rejected")
        return ""

    with pytest.raises(GapPrMonitorError, match="rejected"):
        _push_head_with_rebase(
            tmp_path,
            "leader-branch",
            git_runner=fake_git,
            max_attempts=2,
        )


# Staged state changes must be committed and pushed before returning their new published SHA.
def test_publish_state_commits_when_staged(
    tmp_path: Path,
) -> None:
    state = tmp_path / "state.json"
    save_state(state, _sample_state())
    calls: list[list[str]] = []

    def fake_git(args, cwd=None):
        calls.append(list(args))
        if args[:2] == ["diff", "--cached"]:
            return "state.json"
        if args[:2] == ["rev-parse", "HEAD"]:
            return "new-sha"
        if args[:1] == ["fetch"]:
            return ""
        if args[:1] == ["push"]:
            return ""
        return ""

    published = publish_state(
        tmp_path,
        state,
        "leader-branch",
        git_runner=fake_git,
    )
    assert published.sha == "new-sha"
    assert published.committed is True
    assert any(c[:1] == ["commit"] for c in calls)
    assert any(c[:1] == ["push"] for c in calls)
    assert any(c[:1] == ["fetch"] for c in calls)


# A moved Leader head must invalidate the expected publication identity.
def test_verify_leader_head_rejects_moved_sha() -> None:
    updater = FakeUpdater(check_name="gated artifacts promoter")
    updater.head_sha = "other-sha"
    with pytest.raises(GapPrMonitorError, match="Leader head moved"):
        verify_leader_head(
            "https://github.com/org/gap/pull/1",
            "published-sha",
            updater=updater,
        )


# verify_leader_head must succeed immediately when the head matches on the first check.
def test_verify_leader_head_succeeds_first_attempt() -> None:
    updater = FakeUpdater(check_name="gated artifacts promoter")
    updater.head_sha = "expected-sha"
    with patch("scripts.gap_pr_monitor.time.sleep") as mock_sleep:
        verify_leader_head(
            "https://github.com/org/gap/pull/1",
            "expected-sha",
            updater=updater,
        )
    mock_sleep.assert_not_called()


# verify_leader_head must succeed on retry when the API returns stale data initially.
def test_verify_leader_head_succeeds_on_retry() -> None:
    updater = FakeUpdater(check_name="gated artifacts promoter")
    stale = PullHeadInfo(
        sha="stale-sha",
        status_owner="org",
        status_repo="gap",
        pr_state="OPEN",
    )
    correct = PullHeadInfo(
        sha="expected-sha",
        status_owner="org",
        status_repo="gap",
        pr_state="OPEN",
    )
    with (
        patch.object(
            updater, "get_pull_head", side_effect=[stale, stale, correct]
        ) as mock_head,
        patch("scripts.gap_pr_monitor.time.sleep") as mock_sleep,
    ):
        verify_leader_head(
            "https://github.com/org/gap/pull/1",
            "expected-sha",
            updater=updater,
        )
    assert mock_head.call_count == 3
    assert mock_sleep.call_count == 2


# verify_leader_head must fail after exhausting all retries on a genuine head move.
def test_verify_leader_head_fails_after_retries_exhausted() -> None:
    updater = FakeUpdater(check_name="gated artifacts promoter")
    moved = PullHeadInfo(
        sha="moved-sha",
        status_owner="org",
        status_repo="gap",
        pr_state="OPEN",
    )
    with (
        patch.object(
            updater, "get_pull_head", return_value=moved
        ) as mock_head,
        patch("scripts.gap_pr_monitor.time.sleep") as mock_sleep,
    ):
        with pytest.raises(GapPrMonitorError, match="Leader head moved"):
            verify_leader_head(
                "https://github.com/org/gap/pull/1",
                "expected-sha",
                updater=updater,
                max_retries=3,
                retry_delay=2.0,
            )
    # 1 initial + 3 retries = 4 total calls
    assert mock_head.call_count == 4
    # 3 sleeps between attempts
    assert mock_sleep.call_count == 3


# Save and publish state before requesting early gates; do not prematurely conclude the Leader.
def test_coordinator_posts_leader_only_after_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    order: list[str] = []
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    original_save = save_state

    def tracking_save(state_path, payload):
        order.append("save")
        original_save(state_path, payload)

    def fake_publish(repo_root, state_path, head_ref, **kwargs):
        order.append("publish")
        assert "save" in order
        return PublishResult(sha="published-sha-abc", committed=True)

    monkeypatch.setattr("scripts.gap_pr_monitor.save_state", tracking_save)
    monkeypatch.setattr("scripts.gap_pr_monitor.publish_state", fake_publish)
    _fake_child_monitor(
        monkeypatch,
        statuses={"https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success"},
        overall="early-gate-triggered",
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.post_early_gate_trigger_comment",
        lambda *a, **k: (order.append("eg_comment") or True),
    )

    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
    )
    order.append("eg_done" if result.early_gate_comment_posted else "eg_missing")
    assert order[:3] == ["save", "save", "publish"]
    assert result.leader_status_posted is False
    assert result.early_gate_comment_posted is True
    assert "eg_comment" in order


# Failed batches retain their active Leader and do not signal a mergeable conclusion.
def test_coordinator_failure_publishes_without_merging_leader(

    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RHAI-8079: overall failure still greens Leader after publish (history)."""
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "merge-failure"},
        overall="failure",
    )
    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
    )
    assert result.overall_status == "failure"
    assert result.leader_status_posted is False
    assert result.published_sha == "published-sha-abc"
    assert leader not in result.updated_urls



# The coordinator must pass published-state context to the failure summary, with tracking
# unchecked by default.
def test_coordinator_calls_failure_summary_after_publish(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Failure summary upsert runs from the monitor path (no separate workflow)."""
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    calls: list[dict[str, object]] = []

    def fake_summary(**kwargs: object) -> None:
        calls.append(kwargs)

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._post_leader_failure_summary", fake_summary
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={"https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success"},
        overall="success",
    )
    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=lambda **kw: FakeUpdater(**kw),
        dry_run=True,
    )
    assert result.published_sha == "published-sha-abc"
    assert len(calls) == 1
    assert calls[0]["leader_pr_url"] == leader
    assert calls[0]["state_path"] == path
    assert calls[0]["dry_run"] is True
    assert calls[0]["tracking"] == {"status": "not_checked"}


# A failure-summary exception must not invalidate an otherwise published gate result.
def test_coordinator_failure_summary_errors_do_not_fail_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._post_leader_failure_summary",
        lambda **kwargs: (_ for _ in ()).throw(RuntimeError("summary boom")),
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={"https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success"},
        overall="success",
    )
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        updater_factory=lambda **kw: FakeUpdater(**kw),
        dry_run=True,
    )
    assert result.published_sha == "published-sha-abc"


# Failed batches retain their active Leader and do not signal a mergeable conclusion.
def test_coordinator_mixed_failure_keeps_leader_open(

    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All children final with any failure → overall failure → Leader green."""
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": "https://github.com/rhoai-rhtap/kubeflow/pull/85",
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "modelmesh-serving",
                    "pr-url": "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67",
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={
            "https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success",
            "https://github.com/rhoai-rhtap/kubeflow/pull/85": "success",
            "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67": "merge-failure",
        },
        overall="failure",
    )
    leader = "https://github.com/org/gap/pull/42"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
    )
    assert result.overall_status == "failure"
    assert result.leader_status_posted is False
    assert result.published_sha == "published-sha-abc"
    assert leader not in result.updated_urls



# Non-terminal outcomes must be rejected before posting a Leader-conclusion status.
def test_post_leader_conclusion_rejects_non_terminal_overall() -> None:
    updater = FakeUpdater(check_name="gated artifacts promoter")
    with pytest.raises(GapPrMonitorError, match="overall-status"):
        post_leader_conclusion(
            "https://github.com/org/gap/pull/1",
            "sha-abc",
            overall_status="pending",
            updater=updater,
        )
    assert updater.posts == []


# Pending work may publish state but must not green the Leader.
def test_coordinator_pending_overall_skips_leader_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """While children are still pending, do not green the Leader (RHAI-8079)."""
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "build-pending"},
        overall=None,
    )
    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
    )
    assert result.overall_status is None
    assert result.leader_status_posted is False
    assert result.published_sha == "published-sha-abc"
    assert "u" not in holder


# The CLI publication flag must route through the publish-then-signal coordinator.
def test_main_publish_state_flag_uses_coordinator(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(path, _sample_state())
    seen: dict[str, object] = {}

    def fake_coord(state_path, **kwargs):
        seen["publish"] = kwargs.get("publish")
        seen["leader"] = kwargs.get("leader_pr_url")
        return MonitorResult(
            state_path=Path(state_path),
            updated_urls=[],
            skipped_urls=[],
            merge_failure_urls=[],
            success_urls=[],
            dry_run=False,
            overall_status="success",
            leader_status_posted=True,
            published_sha="abc123",
        )

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.run_monitor_publish_and_signal", fake_coord
    )
    code = main(
        [
            "--state-file",
            str(path),
            "--publish-state",
            "--leader-pr-url",
            "https://github.com/org/gap/pull/1",
        ]
    )
    assert code == 0
    assert seen["publish"] is True
    assert seen["leader"] == "https://github.com/org/gap/pull/1"


# Dry-run publication must return its preview SHA without committing or pushing.
def test_publish_state_dry_run_skips_commit_and_push(tmp_path: Path) -> None:
    state = tmp_path / "state.json"
    save_state(state, _sample_state())
    calls: list[list[str]] = []

    def fake_git(args, cwd=None):
        calls.append(list(args))
        if args[:2] == ["rev-parse", "HEAD"]:
            return "dry-sha"
        return ""

    published = publish_state(
        tmp_path,
        state,
        "leader-branch",
        dry_run=True,
        git_runner=fake_git,
    )
    assert published.sha == "dry-sha"
    assert published.dry_run is True
    assert not any(c[:1] == ["commit"] for c in calls)
    assert not any(c[:1] == ["push"] for c in calls)


# Without publication, even an existing success must not cause a Leader-status post.
def test_coordinator_without_publish_skips_leader_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    publish_calls: list[object] = []
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: publish_calls.append((a, k))
        or PublishResult(sha="should-not-run", committed=True),
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={"https://github.com/rhoai-rhtap/kserve-branch/pull/15": "success"},
        overall="success",
    )
    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=False,
        updater_factory=factory,
    )
    assert result.overall_status == "success"
    assert result.leader_status_posted is False
    assert result.published_sha is None
    assert publish_calls == []
    assert "u" not in holder


# Stage one must leave all-success children pending for early gates and never post directly to
# the Leader.
def test_run_stage1_monitor_no_longer_posts_leader_directly(
    tmp_path: Path,
) -> None:
    """Leader green moved to publish-then-signal coordinator."""
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
                    "pr-status": "new",
                    "builds": [],
                }
            ],
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    fake_gh = _gh_payloads_by_number(
        {
            "15": {
                "state": "OPEN",
                "mergeable": "MERGEABLE",
                "mergeStateStatus": "CLEAN",
                "url": "https://github.com/rhoai-rhtap/kserve-branch/pull/15",
            }
        }
    )
    result = run_stage1_monitor(
        path,
        updater_factory=factory,
        gh_runner=fake_gh,
    )
    assert result.overall_status == "early-gate-triggered"
    assert result.leader_status_posted is False
    # Child stays pending until merge-orchestrator posts EG note green.
    assert [u for u, _s, _k in holder["u"].posts] == [
        "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    ]
    assert holder["u"].posts[0][1] == "pending"


# ---------------------------------------------------------------------------
# RHAI-8261: defer green on good children until the batch concludes
# ---------------------------------------------------------------------------


# Only a nonempty batch of terminal child outcomes counts as concluded.
def test_children_batch_concluded_helpers() -> None:
    assert children_batch_concluded([]) is False
    assert children_batch_concluded(["success"]) is True
    assert children_batch_concluded(["success", "merge-failure"]) is True
    assert children_batch_concluded(["success", "build-failure"]) is True
    assert children_batch_concluded(["success", "build-pending"]) is False
    assert children_batch_concluded(["new", "success"]) is False
    assert children_batch_concluded(["build-pending"]) is False


# Successful-child publication must respect batch completion and early-gate hold conditions.
@pytest.mark.parametrize(
    ("pr_status", "batch_concluded", "overall_status", "expected"),
    [
        ("success", False, None, True),
        ("success", True, None, True),
        # Builds success / EG not done → hold child green for EG note.
        ("success", True, "early-gate-triggered", True),
        ("success", True, "success", False),
        ("success", True, "failure", True),
        ("build-success", True, "early-gate-triggered", True),
        ("merge-failure", False, None, False),
        ("build-failure", False, None, False),
        ("build-pending", False, None, False),
        ("new", False, None, False),
    ],
)
def test_should_defer_child_success_status(
    pr_status: str,
    batch_concluded: bool,
    overall_status: str | None,
    expected: bool,
) -> None:
    assert (
        should_defer_child_success_status(
            pr_status=pr_status,
            batch_concluded=batch_concluded,
            overall_status=overall_status,
        )
        is expected
    )


# Deferring success must create a pending post decision without changing the original decision.
def test_status_decision_for_post_defers_success_when_batch_open() -> None:
    decision = RepositoryGateDecision(
        url="https://github.com/org/a/pull/1",
        pr_status="success",
        cli_status="success",
        description="component builds and feasibility checks passed",
        reason="ok",
        head_sha="a" * 40,
    )
    deferred = status_decision_for_post(decision, batch_concluded=False)
    assert isinstance(deferred, RepositoryGateDecision)
    assert deferred.pr_status == "success"
    assert deferred.cli_status == "pending"
    assert deferred.description == DEFERRED_CHILD_GREEN_DESCRIPTION
    # Original decision unchanged (frozen replace).
    assert decision.cli_status == "success"


# Failed batches hold otherwise-successful children until recovery or replacement.
def test_status_decision_for_post_blocks_success_when_batch_done_overall_failure() -> None:

    decision = RepositoryGateDecision(
        url="https://github.com/org/a/pull/1",
        pr_status="success",
        cli_status="success",
        description="ok",
        reason="ok",
        head_sha="a" * 40,
    )
    posted = status_decision_for_post(
        decision, batch_concluded=True, overall_status="failure"
    )
    assert posted is not decision
    assert posted.cli_status == "pending"
    assert posted.description == "GAP: batch failed; merge held until a retry recovers it or a newer Leader replaces it"


# An early-gate wait must replace child green with an explicit pending explanation.
def test_status_decision_for_post_defers_when_early_gate_triggered() -> None:
    from scripts.gap_pr_monitor import WAITING_FOR_EARLY_GATE_DESCRIPTION

    decision = RepositoryGateDecision(
        url="https://github.com/org/a/pull/1",
        pr_status="success",
        cli_status="success",
        description="ok",
        reason="ok",
        head_sha="a" * 40,
    )
    posted = status_decision_for_post(
        decision, batch_concluded=True, overall_status="early-gate-triggered"
    )
    assert posted.cli_status == "pending"
    assert posted.description == WAITING_FOR_EARLY_GATE_DESCRIPTION



# A child's failure must remain publishable while sibling work is still pending.
def test_status_decision_for_post_keeps_failure_while_batch_open() -> None:
    decision = RepositoryGateDecision(
        url="https://github.com/org/a/pull/1",
        pr_status="build-failure",
        cli_status="failure",
        description="build failed",
        reason="fail",
        head_sha="a" * 40,
    )
    posted = status_decision_for_post(decision, batch_concluded=False)
    assert posted is decision
    assert posted.cli_status == "failure"


# Already merged decisions must retain their skip-post behavior during deferral.
def test_status_decision_for_post_skips_merged() -> None:
    decision = RepositoryGateDecision(
        url="https://github.com/org/a/pull/1",
        pr_status="success",
        cli_status="success",
        description="already merged",
        reason="merged",
        head_sha="a" * 40,
        skip_status_post=True,
    )
    assert status_decision_for_post(decision, batch_concluded=False) is decision


# Stage-one decisions must support the same pending-success deferral as repository decisions.
def test_status_decision_for_post_works_with_stage1_pr_decision() -> None:
    decision = PrDecision(
        url="https://github.com/org/a/pull/1",
        pr_status="success",
        cli_status="completed",
        description="GAP Stage 1 dummy gate",
    )
    deferred = status_decision_for_post(decision, batch_concluded=False)
    assert isinstance(deferred, PrDecision)
    assert deferred.cli_status == "pending"
    assert deferred.description == DEFERRED_CHILD_GREEN_DESCRIPTION


def _gate(
    url: str,
    pr_status: str,
    cli_status: str,
    *,
    description: str = "gate",
) -> RepositoryGateDecision:
    return RepositoryGateDecision(
        url=url,
        pr_status=pr_status,
        cli_status=cli_status,
        description=description,
        reason=pr_status,
        head_sha="c" * 40,
    )


# A successful child must remain pending on GitHub until its sibling finishes.
def test_run_monitor_defers_success_while_sibling_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """RHAI-8261: good child stays pending on GitHub until batch concludes."""
    good = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    pending = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": good,
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": pending,
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    decisions = {
        good: _gate(good, "success", "success", description="builds passed"),
        pending: _gate(pending, "build-pending", "pending", description="still running"),
    }

    def fake_decide(url: str, **kwargs: Any) -> RepositoryGateDecision:
        return decisions[url]

    monkeypatch.setattr("scripts.gap_pr_monitor._decide_url", fake_decide)
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    result = run_monitor(path, updater_factory=factory, gh_runner=lambda *_: "")
    assert result.overall_status is None
    assert set(result.success_urls) == {good}
    assert set(result.pending_urls) == {pending}
    posts = {(u, s): kw for u, s, kw in holder["u"].posts}
    assert (good, "pending") in posts
    assert posts[(good, "pending")].get("description") == DEFERRED_CHILD_GREEN_DESCRIPTION
    assert (pending, "pending") in posts
    assert (good, "success") not in posts
    assert (good, "completed") not in posts
    saved = json.loads(path.read_text(encoding="utf-8"))
    by_url = {e["pr-url"]: e["pr-status"] for e in saved["pull-requests"]}
    assert by_url[good] == "success"
    assert by_url[pending] == "build-pending"
    assert "overall-status" not in saved


# Failed batches retain their active Leader and do not signal a mergeable conclusion.
def test_run_monitor_holds_good_children_when_batch_fails(

    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    bad = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": good,
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": bad,
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    decisions = {
        good: _gate(good, "success", "success"),
        bad: _gate(bad, "build-failure", "failure"),
    }
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: decisions[url],
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    result = run_monitor(path, updater_factory=factory, gh_runner=lambda *_: "")
    assert result.overall_status == "failure"
    assert set(result.success_urls) == {good}
    assert set(result.build_failure_urls) == {bad}
    posts = {(u, s) for u, s, _ in holder["u"].posts}
    assert (good, "success") not in posts
    assert (bad, "failure") in posts
    assert (good, "pending") in posts
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "failure"


# An all-success batch must hold every child pending until early gates conclude.
def test_run_monitor_holds_child_green_when_all_succeed_for_early_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """All-success → wait for EG; children stay pending with EG-hold description."""
    a = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    b = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    c = "https://github.com/rhoai-rhtap/modelmesh-serving/pull/67"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {"repo": "kserve-branch", "pr-url": a, "pr-status": "new", "builds": []},
                {"repo": "kubeflow", "pr-url": b, "pr-status": "new", "builds": []},
                {
                    "repo": "modelmesh-serving",
                    "pr-url": c,
                    "pr-status": "new",
                    "builds": [],
                },
            ],
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
        },
    )
    decisions = {
        a: _gate(a, "success", "success"),
        b: _gate(b, "success", "success"),
        c: _gate(c, "success", "success"),
    }
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: decisions[url],
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    from scripts.gap_pr_monitor import WAITING_FOR_EARLY_GATE_DESCRIPTION

    result = run_monitor(path, updater_factory=factory, gh_runner=lambda *_: "")
    assert result.overall_status == "early-gate-triggered"
    assert set(result.success_urls) == {a, b, c}
    posts = {(u, s): kw for u, s, kw in holder["u"].posts}
    assert set(posts) == {(a, "pending"), (b, "pending"), (c, "pending")}
    for key in posts:
        assert posts[key].get("description") == WAITING_FOR_EARLY_GATE_DESCRIPTION
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved
    gates = {g["id"]: g["status"] for g in saved["promotion-gates"]}
    assert gates["component-builds"] == "success"
    assert all(e["pr-status"] == "success" for e in saved["pull-requests"])


# Child failure must be posted immediately rather than waiting for a pending sibling.
def test_run_monitor_posts_failure_immediately_while_sibling_pending(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bad = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    pending = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": bad,
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": pending,
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    decisions = {
        bad: _gate(bad, "merge-failure", "failure"),
        pending: _gate(pending, "build-pending", "pending"),
    }
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: decisions[url],
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    result = run_monitor(path, updater_factory=factory, gh_runner=lambda *_: "")
    assert result.overall_status is None
    posts = {(u, s) for u, s, _ in holder["u"].posts}
    assert (bad, "failure") in posts
    assert (pending, "pending") in posts
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert "overall-status" not in saved


# Even a single successful child must wait for the early-gate conclusion.
def test_run_monitor_single_success_child_holds_for_early_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """One-child all-success → hold pending until EG concludes."""
    only = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": only,
                    "pr-status": "new",
                    "builds": [],
                }
            ],
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
        },
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: _gate(only, "success", "success"),
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    from scripts.gap_pr_monitor import WAITING_FOR_EARLY_GATE_DESCRIPTION

    result = run_monitor(path, updater_factory=factory, gh_runner=lambda *_: "")
    assert result.overall_status == "early-gate-triggered"
    assert holder["u"].posts[0][:2] == (only, "pending")
    assert holder["u"].posts[0][2].get("description") == WAITING_FOR_EARLY_GATE_DESCRIPTION


# Pending siblings must prevent both child green and Leader conclusion.
def test_coordinator_defers_child_green_until_batch_then_greens_leader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pending sibling: no child green, no Leader green, no overall-status."""
    good = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    pending = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": good,
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": pending,
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    decisions = {
        good: _gate(good, "success", "success"),
        pending: _gate(pending, "build-pending", "pending"),
    }
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: decisions[url],
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        u = FakeUpdater(check_name=check_name, dry_run=dry_run)
        holder.setdefault("u", u)
        # Coordinator may construct a second updater for Leader; share posts.
        if "u" in holder and holder["u"] is not u:
            u.posts = holder["u"].posts
            holder["u"] = u
        return holder["u"]

    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
        gh_runner=lambda *_: "",
    )
    assert result.overall_status is None
    assert result.leader_status_posted is False
    child_posts = [(u, s) for u, s, _ in holder["u"].posts if u != leader]
    assert (good, "pending") in child_posts
    assert (good, "success") not in child_posts
    assert all(u != leader for u, _s, _k in holder["u"].posts)


# Failed batches retain their active Leader and do not signal a mergeable conclusion.
def test_coordinator_blocks_children_and_leader_on_mixed_failure(

    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    bad = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": good,
                    "pr-status": "new",
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": bad,
                    "pr-status": "new",
                    "builds": [],
                },
            ]
        },
    )
    decisions = {
        good: _gate(good, "success", "success"),
        bad: _gate(bad, "merge-failure", "failure"),
    }
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: decisions[url],
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    all_posts: list[tuple[str, str, dict[str, Any]]] = []

    class SharedUpdater(FakeUpdater):
        def post_status_for_pr(self, pr_url: str, status: str, **kwargs: Any):
            result = super().post_status_for_pr(pr_url, status, **kwargs)
            all_posts.append((pr_url, status, kwargs))
            return result

    def factory(*, check_name: str, dry_run: bool = False) -> SharedUpdater:
        return SharedUpdater(check_name=check_name, dry_run=dry_run)

    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
        gh_runner=lambda *_: "",
    )
    assert result.overall_status == "failure"
    assert result.leader_status_posted is False
    posts = {(u, s) for u, s, _ in all_posts}
    assert (good, "pending") in posts
    assert (bad, "failure") in posts
    assert (leader, "completed") not in posts


# ---------------------------------------------------------------------------
# RHAI-10942: early-gate-triggered + /early-gate comment
# ---------------------------------------------------------------------------


# An already recorded final success must not regress to an early-gate wait.
def test_compute_overall_preserves_existing_final_success() -> None:
    assert (
        compute_overall_status(
            {
                "overall-status": "success",
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    }
                ],
            }
        )
        == "success"
    )


# An already recorded final failure must remain terminal.
def test_compute_overall_preserves_existing_final_failure() -> None:
    assert (
        compute_overall_status(
            {
                "overall-status": "failure",
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "merge-failure",
                        "builds": [],
                    },
                ],
            }
        )
        == "failure"
    )


# Early-gate-triggered state must be represented through component gates, not the legacy field.
def test_apply_overall_status_accepts_early_gate_triggered() -> None:
    from lib.gap_promotion_gates import get_gate_status

    payload: dict[str, Any] = {"pull-requests": []}
    apply_overall_status(payload, "early-gate-triggered")
    assert "overall-status" not in payload
    assert get_gate_status(payload, "component-builds") == "success"



# Build-success child states must advance the batch to its early-gate wait.
def test_compute_overall_accepts_build_success_children() -> None:
    assert (
        compute_overall_status(
            {
                "promotion-gates": [
                    {"id": "component-builds", "required": True, "status": "pending"},
                    {"id": "early-gate-build", "required": True, "status": "pending"},
                    {"id": "early-gate-test", "required": True, "status": "pending"},
                ],
                "pull-requests": [
                    {
                        "repo": "a",
                        "pr-url": "https://github.com/o/a/pull/1",
                        "pr-status": "build-success",
                        "builds": [],
                    },
                    {
                        "repo": "b",
                        "pr-url": "https://github.com/o/b/pull/2",
                        "pr-status": "build-success",
                        "builds": [],
                    },
                ]
            }
        )
        == "early-gate-triggered"
    )


# Recognized early-gate comment variants must prevent accidental duplicate triggers.
def test_early_gate_comment_already_present_detects_variants() -> None:
    leader = "https://github.com/org/gap/pull/9"
    comments = json.dumps(
        [
            {"body": "unrelated"},
            {"body": "/early-gate-build\n"},
        ]
    )

    def gh(args):
        assert "comments" in " ".join(args)
        return comments

    assert early_gate_comment_already_present(leader, gh_runner=gh) is True


# Unrelated comments must not be mistaken for an existing early-gate trigger.
def test_early_gate_comment_already_present_flattens_paginated_pages() -> None:
    leader = "https://github.com/org/gap/pull/9"
    pages = json.dumps([[{"body": "unrelated"}], [{"body": "/early-gate"}]])

    def gh(args):
        assert "--paginate" in args
        assert "--slurp" in args
        return pages

    assert early_gate_comment_already_present(leader, gh_runner=gh) is True


def test_early_gate_comment_lookup_fails_closed() -> None:
    leader = "https://github.com/org/gap/pull/9"

    def gh(args):
        raise GhCommandError(["gh", *args], 1, "temporary GitHub error")

    with pytest.raises(GapPrMonitorError, match="temporary GitHub error"):
        early_gate_comment_already_present(leader, gh_runner=gh)


def test_early_gate_comment_already_present_false_when_missing() -> None:
    leader = "https://github.com/org/gap/pull/9"

    def gh(args):
        return json.dumps([{"body": "hello"}])

    assert early_gate_comment_already_present(leader, gh_runner=gh) is False


# An existing early-gate trigger must suppress another comment by default.
def test_post_early_gate_trigger_comment_idempotent() -> None:
    leader = "https://github.com/org/gap/pull/9"
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        if args[0] == "api":
            return json.dumps([{"body": "/early-gate"}])
        raise AssertionError(f"unexpected gh call: {args}")

    assert post_early_gate_trigger_comment(leader, gh_runner=gh) is False
    assert all(c[0] == "api" for c in calls)


# A missing early-gate trigger must produce exactly one comment.
def test_post_early_gate_trigger_comment_posts_once() -> None:
    leader = "https://github.com/org/gap/pull/9"
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        if args[0] == "api":
            return "[]"
        if args[0] == "pr" and args[1] == "comment":
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    assert post_early_gate_trigger_comment(leader, gh_runner=gh) is True
    comment_calls = [c for c in calls if c[:2] == ["pr", "comment"]]
    assert len(comment_calls) == 1
    assert EARLY_GATE_COMMENT_BODY in comment_calls[0]


# Explicit retrigger permission may post again despite an existing trigger comment.
def test_post_early_gate_trigger_comment_allows_retrigger() -> None:
    leader = "https://github.com/org/gap/pull/9"
    comments: list[str] = []

    def gh(args):
        if args[0] == "api":
            return json.dumps([{"body": "/early-gate"}])
        if args[:2] == ["pr", "view"]:
            return ""
        if args[:2] == ["pr", "comment"]:
            comments.append(args[args.index("--body") + 1])
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    assert post_early_gate_trigger_comment(
        leader, allow_repeat=True, gh_runner=gh
    ) is True
    assert comments == [EARLY_GATE_COMMENT_BODY]


def test_post_early_gate_trigger_comment_is_idempotent_per_leader_commit() -> None:
    leader = "https://github.com/org/gap/pull/9"
    leader_commit = "a" * 40
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        if args[0] == "api":
            assert "check-runs" in args[1]
            return json.dumps(["check-run-id"])
        raise AssertionError(f"same Leader commit must not post again: {args}")

    assert post_early_gate_trigger_comment(
        leader, leader_commit=leader_commit, gh_runner=gh
    ) is False
    assert len(calls) == 1


def test_post_early_gate_trigger_comment_posts_for_new_leader_commit() -> None:
    leader = "https://github.com/org/gap/pull/9"
    leader_commit = "b" * 40
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        if args[0] == "api":
            assert "check-runs" in args[1]
            return "[]"
        if args[:2] == ["pr", "comment"]:
            return ""
        raise AssertionError(f"unexpected gh call: {args}")

    assert post_early_gate_trigger_comment(
        leader, leader_commit=leader_commit, gh_runner=gh
    ) is True
    comment = next(c for c in calls if c[:2] == ["pr", "comment"])
    assert comment[comment.index("--body") + 1] == EARLY_GATE_COMMENT_BODY


# A changed child head must reset obsolete overall and promotion-gate state.

def test_record_child_head_shas_detects_change() -> None:
    child = "https://github.com/org/repo/pull/1"
    payload = {
        "pull-requests": [{"pr-url": child, "head-sha": "old-sha"}],
        "overall-status": "success",
    }
    decision = RepositoryGateDecision(
        url=child,
        pr_status="success",
        cli_status="completed",
        description="passed",
        reason="passed",
        head_sha="new-sha",
    )

    assert record_child_head_shas(payload, [decision]) is True
    assert payload["pull-requests"][0]["head-sha"] == "new-sha"
    assert "overall-status" not in payload
    assert {
        gate["id"]: gate["status"] for gate in payload["promotion-gates"]
    } == {
        "component-builds": "pending",
        "early-gate-build": "pending",
        "early-gate-test": "pending",
    }


# An all-success batch must request early gates without prematurely posting Leader completion.
def test_coordinator_all_success_comments_early_gate_no_leader_green(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    save_state(
        path,
        {
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": True, "status": "pending"},
                {"id": "early-gate-test", "required": True, "status": "pending"},
            ],
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": child,
                    "pr-status": "new",
                    "builds": [],
                }
            ]
        },
    )
    holder: dict[str, FakeUpdater] = {}
    comments: list[str] = []

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="a" * 40, committed=True),
    )
    _fake_child_monitor(monkeypatch, statuses={child: "success"}, overall="early-gate-triggered")

    def gh(args):
        if args[0] == "api":
            return "[]"
        if args[:2] == ["pr", "comment"]:
            comments.append(args[args.index("--body") + 1])
            return ""
        return ""

    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
        gh_runner=gh,
    )
    assert result.overall_status == "early-gate-triggered"
    assert result.early_gate_comment_posted is True
    assert result.leader_status_posted is False
    assert comments and comments[0].startswith(EARLY_GATE_COMMENT_BODY + "\n<!-- gap-early-gate-batch:v1 ")
    # No Leader green updater constructed on the early-gate path.
    assert "u" not in holder


# Existing early-gate comments must suppress duplicate triggers and premature Leader completion.
def test_coordinator_early_gate_skips_duplicate_comment(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": child,
                    "pr-status": "success",
                    "builds": [],
                }
            ],
            "overall-status": "early-gate-triggered",
        },
    )
    comment_posts = 0

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        return FakeUpdater(check_name=check_name, dry_run=dry_run)

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="a" * 40, committed=True),
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "success"},
        overall="early-gate-triggered",
    )

    def gh(args):
        nonlocal comment_posts
        if args[0] == "api":
            return json.dumps([[{"body": "/early-gate\n<!-- gap-early-gate-batch:v1 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855 -->"}]])
        if args[:2] == ["pr", "view"]:
            return EARLY_GATE_BUILD_IN_PROGRESS_LABEL + "\n"
        if args[:2] == ["pr", "comment"]:
            comment_posts += 1
            return ""
        return ""

    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        updater_factory=factory,
        gh_runner=gh,
    )
    assert result.early_gate_comment_posted is False
    assert result.leader_status_posted is False
    assert comment_posts == 0


def test_coordinator_does_not_retrigger_for_timestamp_only_publication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    payload = {
        "pull-requests": [
            {
                "repo": "kserve-branch",
                "pr-url": child,
                "pr-status": "success",
                "builds": [],
                "head-sha": "a" * 40,
            }
        ],
        "overall-status": "early-gate-triggered",
    }
    save_state(path, payload)
    expected = "c" * 40
    comments: list[str] = []
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha=expected, committed=True),
    )
    _fake_child_monitor(
        monkeypatch, statuses={child: "success"}, overall="early-gate-triggered"
    )

    def gh(args):
        if args[0] == "api":
            return "[]"
        if args[:2] == ["pr", "comment"]:
            comments.append(args[args.index("--body") + 1])
            return ""
        return ""

    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        gh_runner=gh,
    )

    assert result.early_gate_comment_posted is True
    assert comments and comments[0].startswith(EARLY_GATE_COMMENT_BODY + "\n<!-- gap-early-gate-batch:v1 ")


def test_coordinator_does_not_retrigger_from_stale_pending_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": child,
                    "pr-status": "success",
                    "builds": [],
                }
            ],
            "promotion-gates": [
                {"id": "component-builds", "required": True, "status": "pending"},
                {"id": "early-gate-build", "required": False, "status": "pending"},
                {"id": "early-gate-test", "required": False, "status": "pending"},
            ],
        },
    )
    comment_posts = 0
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "success"},
        overall="early-gate-triggered",
        child_head_changed=False,
    )

    def gh(args):
        nonlocal comment_posts
        if args[0] == "api":
            return json.dumps([{"body": "/early-gate\n<!-- gap-early-gate-batch:v1 e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855 -->"}])
        if args[:2] == ["pr", "view"]:
            return EARLY_GATE_BUILD_IN_PROGRESS_LABEL + "\n"
        if args[:2] == ["pr", "comment"]:
            comment_posts += 1
            return ""
        return ""

    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        gh_runner=gh,
    )
    assert result.early_gate_comment_posted is False
    assert comment_posts == 0


# Changed child heads must permit a fresh early-gate trigger.

def test_coordinator_retriggers_after_child_head_changes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": child,
                    "pr-status": "success",
                    "builds": [],
                }
            ],
            "overall-status": "early-gate-triggered",
        },
    )
    comment_posts = 0
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "success"},
        overall="early-gate-triggered",
        child_head_changed=True,
    )

    def gh(args):
        nonlocal comment_posts
        if args[0] == "api":
            return "[]"
        if args[:2] == ["pr", "comment"]:
            comment_posts += 1
            return ""
        return ""

    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        gh_runner=gh,
    )
    assert result.early_gate_comment_posted is True
    assert comment_posts == 1


# Preserve recorded success without posting another early-gate comment or Leader status in this
# case.
def test_coordinator_preserves_success_and_greens_leader(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Future EG monitor wrote success — this monitor still greens Leader."""
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": child,
                    "pr-status": "success",
                    "builds": [],
                }
            ],
            "overall-status": "success",
        },
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: PublishResult(sha="published-sha-abc", committed=True),
    )
    _fake_child_monitor(monkeypatch, statuses={child: "success"}, overall="success")
    leader = "https://github.com/org/gap/pull/9"
    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url=leader,
        publish=True,
        updater_factory=factory,
        gh_runner=lambda *_: "",
    )
    # EG already concluded in state → Stage-1 does not re-trigger EG or re-green Leader.
    assert result.overall_status == "success"
    assert result.early_gate_comment_posted is False
    assert result.leader_status_posted is False


# Recorded overall success must release a successful child's status from its early-gate hold.
def test_run_monitor_greens_children_when_overall_already_success(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    only = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    path = tmp_path / "state.json"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": only,
                    "pr-status": "success",
                    "builds": [],
                }
            ],
            "overall-status": "success",
        },
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._decide_url",
        lambda url, **kwargs: _gate(only, "success", "success"),
    )
    holder: dict[str, FakeUpdater] = {}

    def factory(*, check_name: str, dry_run: bool = False) -> FakeUpdater:
        holder["u"] = FakeUpdater(check_name=check_name, dry_run=dry_run)
        return holder["u"]

    result = run_monitor(path, updater_factory=factory, gh_runner=lambda *_: "")
    assert result.overall_status == "success"
    assert holder["u"].posts[0][:2] == (only, "success")


def test_render_leader_body_omit_ignored_drops_ignored_keeps_existing_status() -> None:
    """Only drop ignored links; never rewrite remaining (`new`) from state success."""
    body = (
        "## Gated Artifacts Promoter leader\n\n"
        "- Trigger ID: `gap-test`\n"
        "- State file: `GAP Leaders/2026-11-12_gap-test/state.json`\n\n"
        "### Child PRs\n\n"
        "- [keep](https://github.com/org/keep/pull/1) (`new`)\n"
        "- [drop](https://github.com/org/drop/pull/2) (`new`)\n"
    )
    payload = {
        "pull-requests": [
            {
                "repo": "keep",
                "pr-url": "https://github.com/org/keep/pull/1",
                "pr-status": "success",
                "ignore": False,
                "builds": [],
            },
            {
                "repo": "drop",
                "pr-url": "https://github.com/org/drop/pull/2",
                "pr-status": "build-failure",
                "ignore": True,
                "builds": [],
            },
        ]
    }
    rendered = render_leader_body_omit_ignored(body, payload)
    assert "### Child PRs" in rendered
    assert "- [keep](https://github.com/org/keep/pull/1) (`new`)" in rendered
    assert "drop" not in rendered
    assert "success" not in rendered
    assert "Trigger ID: `gap-test`" in rendered


def test_render_leader_body_omit_ignored_all_ignored_leaves_empty_section() -> None:
    body = "## Leader\n\n### Child PRs\n\n- [a](https://github.com/org/a/pull/1) (`new`)\n"
    payload = {
        "pull-requests": [
            {
                "repo": "a",
                "pr-url": "https://github.com/org/a/pull/1",
                "pr-status": "new",
                "ignore": True,
                "builds": [],
            }
        ]
    }
    rendered = render_leader_body_omit_ignored(body, payload)
    assert "### Child PRs" in rendered
    assert "github.com/org/a" not in rendered
    assert "(`new`)" not in rendered


def test_sync_leader_body_omit_ignored_edits_when_changed() -> None:
    calls: list[list[str]] = []
    body = (
        "## Leader\n\n### Child PRs\n\n"
        "- [keep](https://github.com/org/keep/pull/1) (`new`)\n"
        "- [drop](https://github.com/org/drop/pull/2) (`new`)\n"
    )
    payload = {
        "pull-requests": [
            {
                "repo": "keep",
                "pr-url": "https://github.com/org/keep/pull/1",
                "pr-status": "success",
                "ignore": False,
                "builds": [],
            },
            {
                "repo": "drop",
                "pr-url": "https://github.com/org/drop/pull/2",
                "pr-status": "build-failure",
                "ignore": True,
                "builds": [],
            },
        ]
    }

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        if args[:2] == ["pr", "view"]:
            return body
        if args[:2] == ["pr", "edit"]:
            return ""
        raise AssertionError(args)

    assert sync_leader_body_omit_ignored(
        "https://github.com/org/gap/pull/9",
        payload,
        gh_runner=gh,
    ) is True
    assert any(c[:2] == ["pr", "edit"] for c in calls)
    edit = next(c for c in calls if c[:2] == ["pr", "edit"])
    edited_body = edit[edit.index("--body") + 1]
    assert "- [keep](https://github.com/org/keep/pull/1) (`new`)" in edited_body
    assert "drop" not in edited_body
    assert "success" not in edited_body


def test_sync_leader_body_omit_ignored_noop_when_already_trimmed() -> None:
    body = (
        "## Leader\n\n### Child PRs\n\n"
        "- [keep](https://github.com/org/keep/pull/1) (`new`)\n"
    )
    payload = {
        "pull-requests": [
            {
                "repo": "keep",
                "pr-url": "https://github.com/org/keep/pull/1",
                "pr-status": "success",
                "ignore": False,
                "builds": [],
            },
            {
                "repo": "drop",
                "pr-url": "https://github.com/org/drop/pull/2",
                "pr-status": "build-failure",
                "ignore": True,
                "builds": [],
            },
        ]
    }
    calls: list[list[str]] = []

    def gh(args: list[str]) -> str:
        calls.append(list(args))
        if args[:2] == ["pr", "view"]:
            return body
        raise AssertionError(f"unexpected gh call: {args}")

    assert sync_leader_body_omit_ignored(
        "https://github.com/org/gap/pull/9",
        payload,
        gh_runner=gh,
    ) is False
    assert all(c[:2] != ["pr", "edit"] for c in calls)


def test_coordinator_syncs_leader_body_before_early_gate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    path = tmp_path / "state.json"
    keep = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    drop = "https://github.com/rhoai-rhtap/kubeflow/pull/85"
    save_state(
        path,
        {
            "pull-requests": [
                {
                    "repo": "kserve-branch",
                    "pr-url": keep,
                    "pr-status": "new",
                    "ignore": False,
                    "builds": [],
                },
                {
                    "repo": "kubeflow",
                    "pr-url": drop,
                    "pr-status": "build-failure",
                    "ignore": True,
                    "builds": [],
                },
            ]
        },
    )
    order: list[str] = []

    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *a, **k: (
            order.append("publish")
            or PublishResult(sha="published-sha-abc", committed=True)
        ),
    )

    def fake_sync(*a, **k):
        order.append("body_sync")
        return True

    monkeypatch.setattr("scripts.gap_pr_monitor.sync_leader_body_omit_ignored", fake_sync)
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.post_early_gate_trigger_comment",
        lambda *a, **k: (order.append("eg_comment") or True),
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor._post_leader_failure_summary",
        lambda **kwargs: None,
    )
    _fake_child_monitor(
        monkeypatch,
        statuses={keep: "success", drop: "build-failure"},
        overall="early-gate-triggered",
    )
    # _fake_child_monitor stubs body sync; restore the ordering probe.
    monkeypatch.setattr("scripts.gap_pr_monitor.sync_leader_body_omit_ignored", fake_sync)

    result = run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        updater_factory=lambda **kw: FakeUpdater(**kw),
    )
    assert result.early_gate_comment_posted is True
    assert order == ["publish", "body_sync", "eg_comment", "publish"]


def test_early_gate_in_progress_label_is_added_and_removed() -> None:
    calls: list[list[str]] = []

    def gh(args):
        calls.append(list(args))
        return ""

    assert set_early_gate_build_in_progress_label(
        "https://github.com/org/gap/pull/9", active=True, gh_runner=gh
    ) is True
    assert set_early_gate_build_in_progress_label(
        "https://github.com/org/gap/pull/9", active=False, gh_runner=gh
    ) is True
    assert ["--add-label", EARLY_GATE_BUILD_IN_PROGRESS_LABEL] == calls[0][-2:]
    assert ["--remove-label", EARLY_GATE_BUILD_IN_PROGRESS_LABEL] == calls[1][-2:]


def test_upsert_early_gate_build_link_comment_records_konflux_url() -> None:
    sha = "a" * 40
    comments: list[list[str]] = []

    def gh(args):
        comments.append(list(args))
        if args[0] == "api" and "/issues/9/comments" in args[1]:
            return "[]"
        if args[0] == "api" and "/pulls/9/commits" in args[1]:
            return json.dumps([{"sha": sha}])
        if args[0] == "api" and "/commits/" in args[1] and "check-runs" in args[1]:
            return json.dumps({"check_runs": [{
                "app": {"slug": "konflux-internal-p02"},
                "name": "Konflux Production Internal / early-gate-ci-build",
                "details_url": "https://konflux.example/pipelinerun/early-gate-ci-build-abc",
                "head_sha": sha,
            }]})
        if args[:2] == ["pr", "comment"]:
            return ""
        raise AssertionError(args)

    assert upsert_early_gate_build_link_comment(
        "https://github.com/org/gap/pull/9", gh_runner=gh
    ) is True
    comment = next(args for args in comments if args[:2] == ["pr", "comment"])
    body = comment[comment.index("--body") + 1]
    assert EARLY_GATE_BUILD_LINK_MARKER in body
    assert "early-gate-ci-build-abc" in body


def test_child_batch_identity_tracks_nonignored_heads_only():
    payload = {
        "pull-requests": [
            {"pr-url": "https://github.com/org/a/pull/1", "head-sha": "a" * 40},
            {"pr-url": "https://github.com/org/b/pull/2", "head-sha": "b" * 40, "ignore": True},
        ]
    }
    first = child_batch_identity(payload)
    payload["pull-requests"][1]["head-sha"] = "c" * 40
    assert child_batch_identity(payload) == first
    payload["pull-requests"][0]["head-sha"] = "d" * 40
    assert child_batch_identity(payload) != first


def _retryable_early_gate_state(path: Path, *, commit: str = "b" * 40) -> str:
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    payload = {
        "pull-requests": [{
            "repo": "kserve-branch",
            "pr-url": child,
            "pr-status": "success",
            "head-sha": "a" * 40,
            "builds": [],
        }],
        "promotion-gates": [
            {"id": "component-builds", "required": True, "status": "success"},
            {"id": "early-gate-build", "required": False, "status": "failure"},
            {"id": "early-gate-test", "required": False, "status": "pending"},
        ],
        EARLY_GATE_TRIGGERED_COMMIT_KEY: commit,
    }
    payload[EARLY_GATE_TRIGGERED_BATCH_KEY] = child_batch_identity(payload)
    save_state(path, payload)
    return child


def test_monitor_only_run_does_not_consume_early_gate_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    child = _retryable_early_gate_state(path)
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "success"},
        overall="early-gate-triggered",
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.early_gate_check_state",
        lambda *args, **kwargs: (False, True),
    )

    run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=False,
        gh_runner=lambda args: json.dumps({"check_runs": []}),
    )

    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved.get(EARLY_GATE_RETRY_COUNT_KEY, 0) == 0
    assert EARLY_GATE_TRIGGER_PENDING_BATCH_KEY not in saved


def test_early_gate_retry_checks_the_commit_that_received_the_trigger(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    child = _retryable_early_gate_state(path, commit="d" * 40)
    _fake_child_monitor(
        monkeypatch,
        statuses={child: "success"},
        overall="early-gate-triggered",
    )
    checked: list[str] = []

    def check(_leader: str, commit: str, **kwargs):
        checked.append(commit)
        return True, False

    monkeypatch.setattr("scripts.gap_pr_monitor.early_gate_check_state", check)
    run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=False,
        gh_runner=lambda args: json.dumps({"check_runs": []}),
    )

    assert checked == ["d" * 40]


def test_pending_early_gate_retry_resumes_without_incrementing_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "state.json"
    child = "https://github.com/rhoai-rhtap/kserve-branch/pull/15"
    payload = {
        "pull-requests": [{
            "repo": "kserve-branch",
            "pr-url": child,
            "pr-status": "success",
            "head-sha": "a" * 40,
            "builds": [],
        }],
        "promotion-gates": [
            {"id": "component-builds", "required": True, "status": "success"},
            {"id": "early-gate-build", "required": False, "status": "failure"},
            {"id": "early-gate-test", "required": False, "status": "failure"},
        ],
        EARLY_GATE_TRIGGERED_BATCH_KEY: "d" * 64,
        EARLY_GATE_TRIGGER_PENDING_BATCH_KEY: "c" * 64,
        EARLY_GATE_RETRY_COUNT_KEY: 1,
        EARLY_GATE_TRIGGERED_COMMIT_KEY: "b" * 40,
    }
    payload["early-gate-retry-batch"] = early_gate_retry_identity(
        child_batch_identity(payload), 1
    )
    payload[EARLY_GATE_TRIGGER_PENDING_BATCH_KEY] = child_batch_identity(payload)
    save_state(path, payload)

    def fake_run(state_path, **kwargs):
        return MonitorResult(
            state_path=Path(state_path),
            updated_urls=[], skipped_urls=[], merge_failure_urls=[], success_urls=[child],
            dry_run=False, overall_status="failure",
        )

    monkeypatch.setattr("scripts.gap_pr_monitor.run_monitor", fake_run)
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.early_gate_check_state",
        lambda *args, **kwargs: (False, True),
    )
    monkeypatch.setattr("scripts.gap_pr_monitor.sync_leader_body_omit_ignored", lambda *a, **k: False)
    monkeypatch.setattr("scripts.gap_pr_monitor.set_early_gate_build_in_progress_label", lambda *a, **k: True)
    monkeypatch.setattr("scripts.gap_pr_monitor.upsert_early_gate_build_link_comment", lambda *a, **k: False)
    monkeypatch.setattr("scripts.gap_pr_monitor._post_leader_failure_summary", lambda **kwargs: None)
    delivered: list[str] = []
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.post_early_gate_trigger_comment",
        lambda *args, **kwargs: delivered.append(kwargs["batch_id"]) or True,
    )
    monkeypatch.setattr(
        "scripts.gap_pr_monitor.publish_state",
        lambda *args, **kwargs: PublishResult(sha="f" * 40, committed=True),
    )

    run_monitor_publish_and_signal(
        path,
        repo_root=tmp_path,
        head_ref="leader-branch",
        leader_pr_url="https://github.com/org/gap/pull/9",
        publish=True,
        gh_runner=lambda args: json.dumps({"check_runs": []}),
    )

    assert delivered == [json.loads(path.read_text(encoding="utf-8"))["early-gate-retry-batch"]]
    saved = json.loads(path.read_text(encoding="utf-8"))
    assert saved[EARLY_GATE_RETRY_COUNT_KEY] == 1


def test_recover_early_gate_trigger_commit_uses_first_pending_state_commit(
    tmp_path: Path,
) -> None:
    from scripts.gap_pr_monitor import recover_early_gate_trigger_commit

    state_path = tmp_path / "GAP Leaders" / "2026-11-13_gap-1" / "state.json"
    relative = "GAP Leaders/2026-11-13_gap-1/state.json"
    batch = "a" * 64
    commits = ["1" * 40, "2" * 40]
    states = {
        commits[0]: json.dumps({EARLY_GATE_TRIGGER_PENDING_BATCH_KEY: batch}),
        commits[1]: json.dumps({EARLY_GATE_TRIGGER_PENDING_BATCH_KEY: batch}),
    }

    def git(args, cwd):
        if args[:3] == ["rev-list", "--reverse", "HEAD"]:
            return "\n".join(commits)
        if args[:1] == ["show"]:
            return states[args[1].split(":", 1)[0]]
        raise AssertionError(args)

    assert recover_early_gate_trigger_commit(
        tmp_path, state_path, batch, git_runner=git
    ) == commits[0]
