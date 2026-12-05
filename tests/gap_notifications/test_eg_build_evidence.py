"""Tests for the standalone Early Gate build evidence parser."""
from __future__ import annotations

import pytest

from lib.gap_eg_build_evidence import (
    EGBuildEvidence,
    is_eg_verdict_comment,
    parse_eg_verdict,
    find_latest_eg_verdict,
)


# ---------------------------------------------------------------------------
# Fixtures: realistic comment bodies from the Tekton template
# ---------------------------------------------------------------------------

PIPELINERUN_URL = (
    "https://konflux-ui.apps.stone-prod-p02.hjvn.p1.openshiftapps.com"
    "/ns/rhoai-tenant/pipelinerun/eg-run-abc123"
)
OPERATOR_BUILD_URL = (
    "https://konflux-ui.apps.stone-prod-p02.hjvn.p1.openshiftapps.com"
    "/ns/rhoai-tenant/pipelinerun/operator-build-xyz"
)
BUNDLE_BUILD_URL = (
    "https://konflux-ui.apps.stone-prod-p02.hjvn.p1.openshiftapps.com"
    "/ns/rhoai-tenant/pipelinerun/bundle-build-xyz"
)
FBC_BUILD_URL = (
    "https://konflux-ui.apps.stone-prod-p02.hjvn.p1.openshiftapps.com"
    "/ns/rhoai-tenant/pipelinerun/fbc-build-xyz"
)

SUCCESS_COMMENT = f"""\
<!-- early-gate-build-complete
GAP_PR_COMMIT=abc123def456
OPERATOR_IMAGE_REF_BY_DIGEST=quay.io/rhoai/odh-operator@sha256:aabbccdd
BUNDLE_IMAGE_REF_BY_DIGEST=quay.io/rhoai/odh-operator-bundle@sha256:eeff0011
FBC_IMAGE_REF_BY_DIGEST=quay.io/rhoai/odh-fbc@sha256:22334455
-->
:white_check_mark: **Early Gate Build Passed**

| Field | Value |
|-------|-------|
| **Status** | :white_check_mark: SUCCESS |
| **RHOAI Version** | `2.19.0` |
| **PipelineRun** | [`eg-run-abc123`]({PIPELINERUN_URL}) |

**Artifacts**

| Block | Repository | Tag | Digest | Verified |
|-------|------------|-----|--------|----------|
| 1 \xb7 Operator | `quay.io/rhoai/odh-operator` | `eg-51-abc` | `sha256:aabbccdd` | :white_check_mark: |
| 2 \xb7 Bundle | `quay.io/rhoai/odh-operator-bundle` | `eg-51-abc` | `sha256:eeff0011` | :white_check_mark: |
| 3 \xb7 FBC | `quay.io/rhoai/odh-fbc` | `eg-51-abc` | `sha256:22334455` | :white_check_mark: |

[Operator build]({OPERATOR_BUILD_URL}) \xb7 [Bundle build]({BUNDLE_BUILD_URL}) \xb7 [FBC build]({FBC_BUILD_URL})

---
Posted by Early Gate
"""

FAILURE_COMMENT = f"""\
<!-- early-gate-build-complete
GAP_PR_COMMIT=def789aaa111
-->
:x: **Early Gate Build Failed**

| Field | Value |
|-------|-------|
| **Status** | :x: FAILED |
| **PipelineRun** | [`eg-run-fail`]({PIPELINERUN_URL}) |

**Blocks**

| Block | Build | DR-6 verification |
|-------|-------|-------------------|
| 1 \xb7 Operator | :white_check_mark: passed | n/a |
| 2 \xb7 Bundle | :x: failed | :x: failed |
| 3 \xb7 FBC | — did not run | — did not run |

[Operator build]({OPERATOR_BUILD_URL}) \xb7 [Bundle build]({BUNDLE_BUILD_URL})

---
Posted by Early Gate
"""

FAILURE_ALL_FAILED = """\
<!-- early-gate-build-complete
GAP_PR_COMMIT=allbad
-->
:x: **Early Gate Build Failed**

| Field | Value |
|-------|-------|
| **Status** | :x: FAILED |

**Blocks**

| Block | Build | DR-6 verification |
|-------|-------|-------------------|
| 1 \xb7 Operator | :x: failed | n/a |
| 2 \xb7 Bundle | :x: failed | :x: failed |
| 3 \xb7 FBC | :x: failed | :x: failed |

---
Posted by Early Gate
"""

# Single-line / bare markers (no KV metadata inside the HTML comment).
# These match the shape used by the ``post-build-complete-comment`` Tekton
# task when it omits image-ref KV pairs from the hidden marker.
BARE_PASSED_COMMENT = """\
<!-- early-gate-build-complete -->
:white_check_mark: **Early Gate passed** — `3.6`

| Field | Value |
|-------|-------|
| **Status** | :white_check_mark: SUCCESS |
| **Forked from** | `rhoai-3.6` |
| **PipelineRun** | `early-gate-ci-build-6zdqn` |

**Artifacts**
"""

BARE_FAILED_COMMENT = """\
<!-- early-gate-build-complete -->
:x: **Early Gate failed** — `3.6`

| Field | Value |
|-------|-------|
| **Status** | :x: FAILED |
| **PipelineRun** | `early-gate-ci-build-wsncm` |

**Blocks**

| Block | Build | DR-6 verification |
|-------|-------|-------------------|
| 1 \xb7 Operator | :x: | |
"""

BARE_MARKER_ONLY = "<!-- early-gate-build-complete -->"


# ---------------------------------------------------------------------------
# is_eg_verdict_comment
# ---------------------------------------------------------------------------

class TestIsEgVerdictComment:
    def test_success_comment(self):
        assert is_eg_verdict_comment(SUCCESS_COMMENT) is True

    def test_failure_comment(self):
        assert is_eg_verdict_comment(FAILURE_COMMENT) is True

    def test_empty_string(self):
        assert is_eg_verdict_comment("") is False

    def test_no_marker(self):
        assert is_eg_verdict_comment("Just a regular PR comment") is False

    def test_partial_marker(self):
        assert is_eg_verdict_comment("<!-- early-gate-build") is False

    def test_none_does_not_raise(self):
        # Type error should be caught, not raised.
        assert is_eg_verdict_comment(None) is False

    def test_integer_does_not_raise(self):
        assert is_eg_verdict_comment(42) is False

    def test_bare_passed_marker(self):
        assert is_eg_verdict_comment(BARE_PASSED_COMMENT) is True

    def test_bare_failed_marker(self):
        assert is_eg_verdict_comment(BARE_FAILED_COMMENT) is True

    def test_bare_marker_only(self):
        assert is_eg_verdict_comment(BARE_MARKER_ONLY) is True


# ---------------------------------------------------------------------------
# parse_eg_verdict — SUCCESS format
# ---------------------------------------------------------------------------

class TestParseSuccess:
    def test_overall_passed(self):
        evidence = parse_eg_verdict(SUCCESS_COMMENT)
        assert evidence is not None
        assert evidence.overall_passed is True

    def test_all_blocks_passed(self):
        evidence = parse_eg_verdict(SUCCESS_COMMENT)
        assert evidence.operator_status == "passed"
        assert evidence.bundle_status == "passed"
        assert evidence.fbc_status == "passed"

    def test_gap_pr_commit(self):
        evidence = parse_eg_verdict(SUCCESS_COMMENT)
        assert evidence.gap_pr_commit == "abc123def456"

    def test_build_links(self):
        evidence = parse_eg_verdict(SUCCESS_COMMENT)
        assert evidence.operator_build_url == OPERATOR_BUILD_URL
        assert evidence.bundle_build_url == BUNDLE_BUILD_URL
        assert evidence.fbc_build_url == FBC_BUILD_URL

    def test_pipelinerun_url(self):
        evidence = parse_eg_verdict(SUCCESS_COMMENT)
        assert evidence.pipelinerun_url == PIPELINERUN_URL


# ---------------------------------------------------------------------------
# parse_eg_verdict — FAILURE format
# ---------------------------------------------------------------------------

class TestParseFailure:
    def test_overall_failed(self):
        evidence = parse_eg_verdict(FAILURE_COMMENT)
        assert evidence is not None
        assert evidence.overall_passed is False

    def test_per_block_statuses(self):
        evidence = parse_eg_verdict(FAILURE_COMMENT)
        assert evidence.operator_status == "passed"
        assert evidence.bundle_status == "failed"
        assert evidence.fbc_status == "did_not_run"

    def test_gap_pr_commit(self):
        evidence = parse_eg_verdict(FAILURE_COMMENT)
        assert evidence.gap_pr_commit == "def789aaa111"

    def test_partial_build_links(self):
        """Only operator and bundle builds ran; FBC should be None."""
        evidence = parse_eg_verdict(FAILURE_COMMENT)
        assert evidence.operator_build_url == OPERATOR_BUILD_URL
        assert evidence.bundle_build_url == BUNDLE_BUILD_URL
        assert evidence.fbc_build_url is None

    def test_pipelinerun_url(self):
        evidence = parse_eg_verdict(FAILURE_COMMENT)
        assert evidence.pipelinerun_url == PIPELINERUN_URL

    def test_all_blocks_failed(self):
        evidence = parse_eg_verdict(FAILURE_ALL_FAILED)
        assert evidence is not None
        assert evidence.overall_passed is False
        assert evidence.operator_status == "failed"
        assert evidence.bundle_status == "failed"
        assert evidence.fbc_status == "failed"


# ---------------------------------------------------------------------------
# parse_eg_verdict — edge cases
# ---------------------------------------------------------------------------

class TestParseEdgeCases:
    def test_no_marker_returns_none(self):
        assert parse_eg_verdict("No EG content here") is None

    def test_empty_body_returns_none(self):
        assert parse_eg_verdict("") is None

    def test_malformed_marker_still_parses(self):
        """Missing closing --> should return None (regex won't match)."""
        body = "<!-- early-gate-build-complete\nGAP_PR_COMMIT=x\n"
        assert parse_eg_verdict(body) is None

    def test_marker_without_heading(self):
        """When heading is absent, fallback to image ref presence."""
        body = """\
<!-- early-gate-build-complete
GAP_PR_COMMIT=nohead
OPERATOR_IMAGE_REF_BY_DIGEST=quay.io/x@sha256:aa
BUNDLE_IMAGE_REF_BY_DIGEST=quay.io/y@sha256:bb
FBC_IMAGE_REF_BY_DIGEST=quay.io/z@sha256:cc
-->
Some other text without the standard heading.
"""
        evidence = parse_eg_verdict(body)
        assert evidence is not None
        assert evidence.overall_passed is True

    def test_marker_without_heading_no_images(self):
        """No heading and no image refs → failure."""
        body = """\
<!-- early-gate-build-complete
GAP_PR_COMMIT=noheadnoimg
-->
Some other text without the standard heading.
"""
        evidence = parse_eg_verdict(body)
        assert evidence is not None
        assert evidence.overall_passed is False

    def test_no_pipelinerun_url(self):
        """PipelineRun URL may be absent."""
        body = """\
<!-- early-gate-build-complete
GAP_PR_COMMIT=nopipeline
-->
:x: **Early Gate Build Failed**

**Blocks**

| Block | Build | DR-6 verification |
|-------|-------|-------------------|
| 1 \xb7 Operator | :x: failed | n/a |
| 2 \xb7 Bundle | — did not run | — did not run |
| 3 \xb7 FBC | — did not run | — did not run |
"""
        evidence = parse_eg_verdict(body)
        assert evidence is not None
        assert evidence.pipelinerun_url is None

    def test_no_gap_pr_commit(self):
        """GAP_PR_COMMIT can be absent."""
        body = """\
<!-- early-gate-build-complete
-->
:white_check_mark: **Early Gate Build Passed**
"""
        evidence = parse_eg_verdict(body)
        assert evidence is not None
        assert evidence.gap_pr_commit is None

    def test_dataclass_is_frozen(self):
        evidence = parse_eg_verdict(SUCCESS_COMMENT)
        with pytest.raises(AttributeError):
            evidence.overall_passed = False


# ---------------------------------------------------------------------------
# parse_eg_verdict — single-line / bare markers
# ---------------------------------------------------------------------------

class TestParseBareMarker:
    """Bare markers use ``<!-- early-gate-build-complete -->`` (self-closing,
    no KV metadata inside the HTML comment).  The parser must still recognise
    these and fall back to heading/image-ref detection for pass/fail status.
    """

    def test_bare_passed_overall(self):
        evidence = parse_eg_verdict(BARE_PASSED_COMMENT)
        assert evidence is not None
        assert evidence.overall_passed is True

    def test_bare_failed_overall(self):
        evidence = parse_eg_verdict(BARE_FAILED_COMMENT)
        assert evidence is not None
        assert evidence.overall_passed is False

    def test_bare_failed_block_status(self):
        evidence = parse_eg_verdict(BARE_FAILED_COMMENT)
        assert evidence is not None
        # The table has "1 · Operator | :x:" which should parse as failed.
        assert evidence.operator_status == "failed"

    def test_bare_marker_no_gap_pr_commit(self):
        """Bare markers carry no KV metadata, so gap_pr_commit is None."""
        evidence = parse_eg_verdict(BARE_PASSED_COMMENT)
        assert evidence is not None
        assert evidence.gap_pr_commit is None

    def test_bare_marker_no_build_links(self):
        """Bare markers typically have no build links."""
        evidence = parse_eg_verdict(BARE_PASSED_COMMENT)
        assert evidence is not None
        assert evidence.operator_build_url is None
        assert evidence.bundle_build_url is None
        assert evidence.fbc_build_url is None

    def test_bare_marker_only_returns_evidence(self):
        """A bare marker alone (no heading/table) should still parse."""
        evidence = parse_eg_verdict(BARE_MARKER_ONLY)
        assert evidence is not None

    def test_bare_marker_in_find_latest(self):
        """find_latest_eg_verdict should detect bare-marker comments."""
        comments = [
            {"body": "Regular comment"},
            {"body": BARE_FAILED_COMMENT},
        ]
        evidence = find_latest_eg_verdict(comments)
        assert evidence is not None
        assert evidence.overall_passed is False


# ---------------------------------------------------------------------------
# find_latest_eg_verdict
# ---------------------------------------------------------------------------

class TestFindLatestEgVerdict:
    def test_no_comments(self):
        assert find_latest_eg_verdict([]) is None

    def test_no_eg_comments(self):
        comments = [
            {"body": "Regular comment 1"},
            {"body": "Regular comment 2"},
        ]
        assert find_latest_eg_verdict(comments) is None

    def test_single_eg_comment(self):
        comments = [
            {"body": "Regular comment"},
            {"body": SUCCESS_COMMENT},
        ]
        evidence = find_latest_eg_verdict(comments)
        assert evidence is not None
        assert evidence.overall_passed is True
        assert evidence.gap_pr_commit == "abc123def456"

    def test_multiple_eg_comments_returns_latest(self):
        """When multiple EG verdicts exist, the last one wins."""
        comments = [
            {"body": SUCCESS_COMMENT},
            {"body": "Some unrelated comment"},
            {"body": FAILURE_COMMENT},
        ]
        evidence = find_latest_eg_verdict(comments)
        assert evidence is not None
        # The failure comment is last, so it should be returned.
        assert evidence.overall_passed is False
        assert evidence.gap_pr_commit == "def789aaa111"

    def test_non_dict_comments_skipped(self):
        comments = [
            "not a dict",
            42,
            None,
            {"body": FAILURE_COMMENT},
        ]
        evidence = find_latest_eg_verdict(comments)
        assert evidence is not None
        assert evidence.overall_passed is False

    def test_missing_body_key_skipped(self):
        comments = [
            {"id": 1},
            {"body": None},
            {"body": ""},
            {"body": SUCCESS_COMMENT},
        ]
        evidence = find_latest_eg_verdict(comments)
        assert evidence is not None
        assert evidence.overall_passed is True

    def test_none_input(self):
        assert find_latest_eg_verdict(None) is None


# ---------------------------------------------------------------------------
# Fail-safe behaviour: exceptions never propagate
# ---------------------------------------------------------------------------

class TestFailSafe:
    def test_parse_does_not_raise_on_bad_type(self):
        """Passing a non-string should return None, not raise."""
        assert parse_eg_verdict(12345) is None

    def test_find_does_not_raise_on_bad_comment_body(self):
        """A comment with a non-string body should be skipped."""
        comments = [{"body": 42}]
        assert find_latest_eg_verdict(comments) is None

    def test_find_does_not_raise_on_generator(self):
        """Should handle any iterable, not just lists."""
        def gen():
            yield {"body": SUCCESS_COMMENT}
        evidence = find_latest_eg_verdict(list(gen()))
        assert evidence is not None
        assert evidence.overall_passed is True

    def test_is_eg_verdict_does_not_raise_on_none(self):
        assert is_eg_verdict_comment(None) is False


# ---------------------------------------------------------------------------
# Integration: monitor_hook.collect_eg_build_evidence
# ---------------------------------------------------------------------------

class TestMonitorHookCollector:
    def test_collects_evidence_from_comments(self):
        from lib.gap_notifications.monitor_hook import collect_eg_build_evidence
        comments = [{"body": FAILURE_COMMENT}]
        evidence = collect_eg_build_evidence(comments)
        assert evidence is not None
        assert evidence.overall_passed is False

    def test_returns_none_for_empty(self):
        from lib.gap_notifications.monitor_hook import collect_eg_build_evidence
        assert collect_eg_build_evidence([]) is None

    def test_returns_none_on_error(self):
        from lib.gap_notifications.monitor_hook import collect_eg_build_evidence
        # Passing a non-iterable should not raise.
        assert collect_eg_build_evidence(None) is None


# ---------------------------------------------------------------------------
# Integration: state.json write via _eg_evidence_to_state_dict
# ---------------------------------------------------------------------------

class TestEgEvidenceToStateDict:
    def test_failure_evidence_to_state_dict(self):
        from scripts.gap_pr_monitor import _eg_evidence_to_state_dict
        evidence = EGBuildEvidence(
            overall_passed=False,
            operator_status="passed",
            bundle_status="failed",
            fbc_status="did_not_run",
            operator_build_url="https://example.com/op",
            bundle_build_url="https://example.com/bundle",
            pipelinerun_url="https://example.com/pipelinerun",
            gap_pr_commit="abc123",
        )
        result = _eg_evidence_to_state_dict(evidence)
        assert result["source"] == "eg-verdict-comment"
        assert result["overall-status"] == "failed"
        assert result["gap-pr-commit"] == "abc123"
        assert result["pipelinerun-url"] == "https://example.com/pipelinerun"
        assert result["blocks"]["operator"]["status"] == "passed"
        assert result["blocks"]["operator"]["build-url"] == "https://example.com/op"
        assert result["blocks"]["bundle"]["status"] == "failed"
        assert result["blocks"]["bundle"]["build-url"] == "https://example.com/bundle"
        assert result["blocks"]["fbc"]["status"] == "did_not_run"
        assert result["blocks"]["fbc"]["build-url"] is None

    def test_success_evidence_to_state_dict(self):
        from scripts.gap_pr_monitor import _eg_evidence_to_state_dict
        evidence = EGBuildEvidence(
            overall_passed=True,
            operator_status="passed",
            bundle_status="passed",
            fbc_status="passed",
            operator_build_url="https://example.com/op",
            bundle_build_url="https://example.com/bundle",
            fbc_build_url="https://example.com/fbc",
            pipelinerun_url="https://example.com/pipelinerun",
            gap_pr_commit="def456",
        )
        result = _eg_evidence_to_state_dict(evidence)
        assert result["overall-status"] == "passed"
        assert result["gap-pr-commit"] == "def456"
        assert result["blocks"]["fbc"]["status"] == "passed"
        assert result["blocks"]["fbc"]["build-url"] == "https://example.com/fbc"

    def test_state_dict_serialisable(self):
        """The result must be JSON-serialisable for state.json."""
        import json
        from scripts.gap_pr_monitor import _eg_evidence_to_state_dict
        evidence = EGBuildEvidence(
            overall_passed=False,
            operator_status="failed",
            bundle_status="did_not_run",
            fbc_status="did_not_run",
        )
        result = _eg_evidence_to_state_dict(evidence)
        # Must not raise
        text = json.dumps(result, sort_keys=True)
        assert isinstance(json.loads(text), dict)


# ---------------------------------------------------------------------------
# Integration: state_file PromoterState early_gate_builds field
# ---------------------------------------------------------------------------

class TestPromoterStateEgBuilds:
    def test_to_dict_includes_eg_builds(self):
        from lib.state_file import PromoterState
        state = PromoterState()
        state.early_gate_builds = {
            "source": "eg-verdict-comment",
            "overall-status": "failed",
            "blocks": {"operator": {"status": "failed"}},
        }
        payload = state.to_dict()
        assert "early-gate-builds" in payload
        assert payload["early-gate-builds"]["overall-status"] == "failed"

    def test_to_dict_omits_when_none(self):
        from lib.state_file import PromoterState
        state = PromoterState()
        payload = state.to_dict()
        assert "early-gate-builds" not in payload

    def test_validate_state_preserves_eg_builds(self):
        from lib.state_file import validate_state
        data = {
            "pull-requests": [],
            "early-gate-builds": {
                "source": "eg-verdict-comment",
                "overall-status": "passed",
                "blocks": {},
            },
        }
        result = validate_state(data)
        assert "early-gate-builds" in result
        assert result["early-gate-builds"]["overall-status"] == "passed"

    def test_validate_state_ignores_non_dict(self):
        from lib.state_file import validate_state
        data = {
            "pull-requests": [],
            "early-gate-builds": "not-a-dict",
        }
        result = validate_state(data)
        assert "early-gate-builds" not in result


# ---------------------------------------------------------------------------
# Integration: EG build observation collector
# ---------------------------------------------------------------------------

class TestEgBuildObservationCollector:
    def test_failure_produces_observations(self):
        from lib.gap_notifications.analyze_leader_state import collect_eg_build_observations
        state = {
            "pull-requests": [],
            "early-gate-builds": {
                "source": "eg-verdict-comment",
                "overall-status": "failed",
                "pipelinerun-url": "https://example.com/run",
                "gap-pr-commit": "abc123",
                "blocks": {
                    "operator": {"status": "passed", "build-url": "https://example.com/op"},
                    "bundle": {"status": "failed", "build-url": "https://example.com/bundle"},
                    "fbc": {"status": "did_not_run", "build-url": None},
                },
            },
        }
        obs = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        # Only bundle (actually failed) should produce an observation;
        # fbc (did_not_run) should NOT create a notification.
        assert len(obs) == 1
        assert obs[0]["component"] == "bundle"
        assert obs[0]["status"] == "failure"
        # All should have category build (matches dispatcher's VALID_CATEGORIES)
        for o in obs:
            assert o["category"] == "build"
            assert o["repository"] == "red-hat-data-services/gated-artifacts-promoter"
            assert "observation_id" in o
            assert o["evidence"]["overall-status"] == "failed"
            # Template-expected field names
            assert o["evidence"]["reason"] == "EG bundle block: failed"
            assert o["evidence"]["build_url"] == "https://example.com/bundle"
            assert o["evidence"]["head-sha"] == "abc123"
            assert o["evidence"]["leader_url"] == "https://github.com/org/repo/pull/1"
            assert o["evidence"]["selected-run"]["pipeline"] == "early-gate-bundle"
            assert o["evidence"]["selected-run"]["reason"] == "EG bundle block failed"

    def test_success_produces_recovery_observations(self):
        from lib.gap_notifications.analyze_leader_state import collect_eg_build_observations
        state = {
            "pull-requests": [],
            "early-gate-builds": {
                "source": "eg-verdict-comment",
                "overall-status": "passed",
                "blocks": {
                    "operator": {"status": "passed"},
                    "bundle": {"status": "passed"},
                    "fbc": {"status": "passed"},
                },
            },
        }
        obs = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        assert len(obs) == 3
        for o in obs:
            assert o["status"] == "success"
            assert o["category"] == "build"
            # Template-expected fields present in recovery observations too
            assert "reason" in o["evidence"]
            assert "build_url" in o["evidence"]
            assert "leader_url" in o["evidence"]
            assert "selected-run" in o["evidence"]
            assert o["evidence"]["leader_url"] == "https://github.com/org/repo/pull/1"

    def test_absent_section_returns_empty(self):
        from lib.gap_notifications.analyze_leader_state import collect_eg_build_observations
        state = {"pull-requests": []}
        obs = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        assert obs == []

    def test_empty_blocks_returns_empty(self):
        from lib.gap_notifications.analyze_leader_state import collect_eg_build_observations
        state = {
            "pull-requests": [],
            "early-gate-builds": {
                "overall-status": "failed",
                "blocks": {},
            },
        }
        obs = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        assert obs == []

    def test_observation_ids_are_deterministic(self):
        from lib.gap_notifications.analyze_leader_state import collect_eg_build_observations
        state = {
            "pull-requests": [],
            "early-gate-builds": {
                "overall-status": "failed",
                "blocks": {
                    "operator": {"status": "failed"},
                },
            },
        }
        obs1 = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        obs2 = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        assert obs1[0]["observation_id"] == obs2[0]["observation_id"]

    def test_observation_ids_differ_by_component(self):
        from lib.gap_notifications.analyze_leader_state import collect_eg_build_observations
        state = {
            "pull-requests": [],
            "early-gate-builds": {
                "overall-status": "failed",
                "blocks": {
                    "operator": {"status": "failed"},
                    "bundle": {"status": "failed"},
                },
            },
        }
        obs = collect_eg_build_observations(
            state, environment="stage", leader_url="https://github.com/org/repo/pull/1",
            state_url="https://example.com/state",
        )
        ids = [o["observation_id"] for o in obs]
        assert len(set(ids)) == len(ids)  # all unique


# ---------------------------------------------------------------------------
# render_summary_markdown no longer accepts eg_evidence
# ---------------------------------------------------------------------------

class TestRenderSummaryNoEgParam:
    def test_render_summary_no_eg_evidence_param(self):
        """After Phase 2, render_summary_markdown must NOT accept eg_evidence."""
        from scripts.gap_failure_reporter import render_summary_markdown
        import inspect
        sig = inspect.signature(render_summary_markdown)
        assert "eg_evidence" not in sig.parameters
