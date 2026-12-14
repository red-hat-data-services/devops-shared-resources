"""Unit tests for GAP promotion-gates helpers (SoT checklist)."""

from __future__ import annotations

import pytest

from lib.gap_promotion_gates import (
    GATE_COMPONENT_BUILDS,
    GATE_EARLY_GATE_BUILD,
    GATE_EARLY_GATE_TEST,
    GATE_STATUS_FAILURE,
    GATE_STATUS_PENDING,
    GATE_STATUS_SUCCESS,
    LABEL_EG_BUILD_FAILED,
    LABEL_EG_BUILD_SUCCESS,
    LABEL_EG_TEST_FAILED,
    LABEL_EG_TEST_SUCCESS,
    apply_component_builds_from_children,
    both_early_gate_gates_terminal,
    children_ready_for_success_status,
    derive_legacy_overall_status,
    early_gate_pair_overall,
    ensure_promotion_gates,
    gate_status_from_labels,
    get_gate_required,
    get_gate_status,
    migrate_legacy_overall_status,
    required_gates,
    set_gate_required,
    set_gate_status,
    should_green_leader_for_build_failure,
    should_trigger_early_gate,
    strip_legacy_overall_status,
)


def test_ensure_creates_defaults() -> None:
    payload: dict = {}
    gates = ensure_promotion_gates(payload)
    assert [g["id"] for g in gates] == [
        "component-builds",
        "early-gate-build",
        "early-gate-test",
    ]
    assert all(g["status"] == GATE_STATUS_PENDING for g in gates)
    assert get_gate_required(payload, GATE_COMPONENT_BUILDS) is True
    assert get_gate_required(payload, GATE_EARLY_GATE_BUILD) is True
    assert get_gate_required(payload, GATE_EARLY_GATE_TEST) is True
    assert payload["promotion-gates"] == gates


def test_ensure_merges_partial_existing() -> None:
    payload = {
        "promotion-gates": [
            {"id": "early-gate-build", "status": "success", "required": False},
        ]
    }
    gates = ensure_promotion_gates(payload)
    assert get_gate_status(payload, GATE_EARLY_GATE_BUILD) == GATE_STATUS_SUCCESS
    assert get_gate_status(payload, GATE_EARLY_GATE_TEST) == GATE_STATUS_PENDING
    assert len(gates) == 3


def test_set_and_pair_overall() -> None:
    payload: dict = {}
    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
    assert both_early_gate_gates_terminal(payload) is False
    assert early_gate_pair_overall(payload) is None

    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_FAILURE)
    assert both_early_gate_gates_terminal(payload) is True
    assert early_gate_pair_overall(payload) == GATE_STATUS_FAILURE

    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
    assert early_gate_pair_overall(payload) == GATE_STATUS_SUCCESS


def test_gate_status_from_labels_prefers_failed() -> None:
    assert (
        gate_status_from_labels(
            [LABEL_EG_BUILD_SUCCESS, LABEL_EG_BUILD_FAILED],
            success_label=LABEL_EG_BUILD_SUCCESS,
            failed_label=LABEL_EG_BUILD_FAILED,
        )
        == GATE_STATUS_FAILURE
    )
    assert (
        gate_status_from_labels(
            [LABEL_EG_TEST_SUCCESS],
            success_label=LABEL_EG_TEST_SUCCESS,
            failed_label=LABEL_EG_TEST_FAILED,
        )
        == GATE_STATUS_SUCCESS
    )
    assert (
        gate_status_from_labels(
            [],
            success_label=LABEL_EG_TEST_SUCCESS,
            failed_label=LABEL_EG_TEST_FAILED,
        )
        is None
    )


def test_children_remain_blocked_after_eg_failure() -> None:
    """A finished failure still blocks child approval when EG is required."""
    from lib.gap_promotion_gates import early_gate_concluded, waiting_for_early_gate

    payload: dict = {}
    assert children_ready_for_success_status(payload) is False

    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    set_gate_required(payload, GATE_EARLY_GATE_BUILD, True)
    set_gate_required(payload, GATE_EARLY_GATE_TEST, True)
    assert should_trigger_early_gate(payload) is True
    assert waiting_for_early_gate(payload) is True
    assert children_ready_for_success_status(payload) is False

    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_FAILURE)
    assert early_gate_concluded(payload) is True
    assert children_ready_for_success_status(payload) is False


def test_children_blocked_on_eg_build_failure_without_test() -> None:
    from lib.gap_promotion_gates import mark_eg_test_skipped_after_build_failure

    payload: dict = {}
    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    set_gate_required(payload, GATE_EARLY_GATE_BUILD, True)
    set_gate_required(payload, GATE_EARLY_GATE_TEST, True)
    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_FAILURE)
    assert children_ready_for_success_status(payload) is False
    assert mark_eg_test_skipped_after_build_failure(payload) is False  # pair evaluation marked it skipped
    assert get_gate_status(payload, GATE_EARLY_GATE_TEST) == GATE_STATUS_FAILURE


def test_children_and_leader_blocked_on_component_failure() -> None:
    payload: dict = {}
    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_FAILURE)
    assert children_ready_for_success_status(payload) is False
    assert should_trigger_early_gate(payload) is False
    assert should_green_leader_for_build_failure(payload) is False


def test_making_eg_required_demands_eg_success() -> None:
    payload: dict = {}
    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    set_gate_required(payload, GATE_EARLY_GATE_BUILD, True)
    set_gate_required(payload, GATE_EARLY_GATE_TEST, True)
    assert children_ready_for_success_status(payload) is False

    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_FAILURE)
    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
    # required=true ⇒ EG failure does not green children
    assert children_ready_for_success_status(payload) is False

    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
    assert children_ready_for_success_status(payload) is True


def test_apply_component_builds_from_children_all_success() -> None:
    payload = {
        "pull-requests": [
            {"pr-url": "https://ex/a/1", "pr-status": "success"},
            {"pr-url": "https://ex/b/2", "pr-status": "build-success"},
        ]
    }
    assert apply_component_builds_from_children(payload) == GATE_STATUS_SUCCESS
    assert get_gate_status(payload, GATE_COMPONENT_BUILDS) == GATE_STATUS_SUCCESS


def test_apply_component_builds_from_children_any_failure() -> None:
    payload = {
        "pull-requests": [
            {"pr-url": "https://ex/a/1", "pr-status": "success"},
            {"pr-url": "https://ex/b/2", "pr-status": "build-failure"},
        ]
    }
    assert apply_component_builds_from_children(payload) == GATE_STATUS_FAILURE


def test_apply_component_builds_ignores_flagged_failures() -> None:
    payload = {
        "pull-requests": [
            {"pr-url": "https://ex/a/1", "pr-status": "success"},
            {
                "pr-url": "https://ex/b/2",
                "pr-status": "build-failure",
                "ignore": True,
            },
        ]
    }
    assert apply_component_builds_from_children(payload) == GATE_STATUS_SUCCESS
    assert get_gate_status(payload, GATE_COMPONENT_BUILDS) == GATE_STATUS_SUCCESS
    assert should_trigger_early_gate(payload) is True


def test_apply_component_builds_all_ignored_is_success() -> None:
    payload = {
        "pull-requests": [
            {
                "pr-url": "https://ex/b/2",
                "pr-status": "build-failure",
                "ignore": True,
            },
        ]
    }
    assert apply_component_builds_from_children(payload) == GATE_STATUS_SUCCESS


def test_apply_component_builds_pending_while_open() -> None:
    payload = {
        "pull-requests": [
            {"pr-url": "https://ex/a/1", "pr-status": "success"},
            {"pr-url": "https://ex/b/2", "pr-status": "build-pending"},
        ]
    }
    assert apply_component_builds_from_children(payload) == GATE_STATUS_PENDING


def test_migrate_legacy_early_gate_triggered() -> None:
    payload = {"overall-status": "early-gate-triggered"}
    assert migrate_legacy_overall_status(payload) is True
    assert "overall-status" not in payload
    assert get_gate_status(payload, GATE_COMPONENT_BUILDS) == GATE_STATUS_SUCCESS
    assert get_gate_status(payload, GATE_EARLY_GATE_BUILD) == GATE_STATUS_PENDING


def test_migrate_legacy_success_fills_eg() -> None:
    payload = {"overall-status": "success"}
    migrate_legacy_overall_status(payload)
    assert get_gate_status(payload, GATE_COMPONENT_BUILDS) == GATE_STATUS_SUCCESS
    assert get_gate_status(payload, GATE_EARLY_GATE_BUILD) == GATE_STATUS_SUCCESS
    assert get_gate_status(payload, GATE_EARLY_GATE_TEST) == GATE_STATUS_SUCCESS
    assert "overall-status" not in payload


def test_migrate_legacy_failure_without_eg_is_build_failure() -> None:
    payload = {"overall-status": "failure"}
    migrate_legacy_overall_status(payload)
    assert get_gate_status(payload, GATE_COMPONENT_BUILDS) == GATE_STATUS_FAILURE


def test_migrate_legacy_failure_with_eg_terminal_keeps_builds_success() -> None:
    payload = {
        "overall-status": "failure",
        "promotion-gates": [
            {"id": GATE_EARLY_GATE_BUILD, "status": "failure", "required": False},
            {"id": GATE_EARLY_GATE_TEST, "status": "success", "required": False},
        ],
    }
    migrate_legacy_overall_status(payload)
    assert get_gate_status(payload, GATE_COMPONENT_BUILDS) == GATE_STATUS_SUCCESS


def test_derive_legacy_overall_status_matrix() -> None:
    # EG not required: must still wait for EG to conclude.
    payload: dict = {}
    # Override both EG gates to not required for this "both not required" section.
    set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
    set_gate_required(payload, GATE_EARLY_GATE_TEST, False)
    assert derive_legacy_overall_status(payload) is None

    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_FAILURE)
    assert derive_legacy_overall_status(payload) == "failure"

    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    # EG not concluded yet (both pending) → must wait even when not required.
    assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    # EG concluded (both terminal) + not required → success (EG informational).
    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
    assert derive_legacy_overall_status(payload) == "success"

    # EG concluded with failure + not required → still success (informational).
    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_FAILURE)
    assert derive_legacy_overall_status(payload) == "success"

    # EG required: must wait for EG pair result.
    payload_req: dict = {}
    set_gate_status(payload_req, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    set_gate_required(payload_req, GATE_EARLY_GATE_BUILD, True)
    set_gate_required(payload_req, GATE_EARLY_GATE_TEST, True)
    assert derive_legacy_overall_status(payload_req) == "early-gate-triggered"

    set_gate_status(payload_req, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
    set_gate_status(payload_req, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
    assert derive_legacy_overall_status(payload_req) == "success"

    set_gate_status(payload_req, GATE_EARLY_GATE_TEST, GATE_STATUS_FAILURE)
    assert derive_legacy_overall_status(payload_req) == "failure"


def test_strip_legacy_overall_status() -> None:
    payload = {"overall-status": "success", "x": 1}
    strip_legacy_overall_status(payload)
    assert "overall-status" not in payload
    assert payload["x"] == 1


def test_children_ready_when_eg_not_required_and_failed() -> None:
    """When neither EG gate is required, component-builds success alone suffices."""
    payload: dict = {}
    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    # Override both EG gates to not required for this scenario.
    set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
    set_gate_required(payload, GATE_EARLY_GATE_TEST, False)
    set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_FAILURE)
    set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_FAILURE)
    assert get_gate_required(payload, GATE_EARLY_GATE_BUILD) is False
    assert get_gate_required(payload, GATE_EARLY_GATE_TEST) is False
    assert children_ready_for_success_status(payload) is True


def test_children_ready_eg_not_required_pending() -> None:
    """With EG not required but not concluded, children must wait (PR #172 fix)."""
    payload: dict = {}
    set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
    # Override both EG gates to not required for this scenario.
    set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
    set_gate_required(payload, GATE_EARLY_GATE_TEST, False)
    # EG must conclude before children are released, even when not required.
    assert children_ready_for_success_status(payload) is False


def test_set_gate_status_rejects_invalid() -> None:
    with pytest.raises(ValueError, match="Invalid gate status"):
        set_gate_status({}, GATE_COMPONENT_BUILDS, "nope")


# ---------------------------------------------------------------------------
# PR #172 regression fix: EG must conclude before children are released.
#
# PR #140 introduced a regression where children_ready_for_success_status()
# and derive_legacy_overall_status() returned True/success immediately when
# EG gates were not required, WITHOUT waiting for early_gate_concluded().
# This caused child PRs to auto-merge before EG even ran.
# ---------------------------------------------------------------------------


class TestChildrenReadyBehaviorMatrix:
    """Full behavior matrix for children_ready_for_success_status.

    Covers every combination of EG pending/concluded × required/not-required.
    With the new defaults: EG build and EG test are both required.
    """

    @staticmethod
    def _payload(
        builds: str = GATE_STATUS_SUCCESS,
        eg_build: str = GATE_STATUS_PENDING,
        eg_test: str = GATE_STATUS_PENDING,
        eg_build_required: bool = True,
        eg_test_required: bool = True,
    ) -> dict:
        p: dict = {}
        set_gate_status(p, GATE_COMPONENT_BUILDS, builds)
        set_gate_status(p, GATE_EARLY_GATE_BUILD, eg_build)
        set_gate_status(p, GATE_EARLY_GATE_TEST, eg_test)
        set_gate_required(p, GATE_EARLY_GATE_BUILD, eg_build_required)
        set_gate_required(p, GATE_EARLY_GATE_TEST, eg_test_required)
        return p

    # --- New behavior matrix (EG build and test both required) ---

    # Scenario 1: EG build passed + test passed → RELEASE ✅
    def test_eg_build_pass_test_pass_releases(self) -> None:
        """EG build passed + test passed → release children."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
        )
        assert children_ready_for_success_status(payload) is True

    # Scenario 2: EG build passed + test failed → BLOCK ❌ (test is required)
    def test_eg_build_pass_test_fail_releases(self) -> None:
        """EG build passed + test failed → block (test is required)."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
        )
        assert children_ready_for_success_status(payload) is False

    # Scenario 2b: EG build passed + test failed + both required → BLOCK ❌
    def test_eg_build_pass_test_fail_blocks_when_required(self) -> None:
        """EG build success + test failure + both required → blocks."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
            eg_build_required=True,
            eg_test_required=True,
        )
        assert children_ready_for_success_status(payload) is False

    # Scenario 3: EG build failed + test not run → BLOCK ❌
    def test_eg_build_fail_test_not_run_blocks(self) -> None:
        """EG build failed + test not run → block."""
        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
            eg_test=GATE_STATUS_PENDING,
        )
        assert children_ready_for_success_status(payload) is False

    # Scenario 4: EG build failed + test passed → BLOCK ❌ (build must pass)
    def test_eg_build_fail_test_pass_blocks(self) -> None:
        """EG build failed + test passed → block (build must pass)."""
        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
            eg_test=GATE_STATUS_SUCCESS,
        )
        assert children_ready_for_success_status(payload) is False

    # Scenario 5: EG pending → WAIT
    def test_eg_pending_must_wait(self) -> None:
        """EG pending → children must wait."""
        payload = self._payload()
        assert children_ready_for_success_status(payload) is False

    # --- Preserved older scenarios ---

    def test_eg_pending_not_required_must_wait(self) -> None:
        """PR #172 regression: EG pending, not required → children must wait."""
        payload = self._payload(eg_build_required=False, eg_test_required=False)
        assert children_ready_for_success_status(payload) is False

    def test_eg_concluded_not_required_success(self) -> None:
        """EG concluded with success, not required → release children."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert children_ready_for_success_status(payload) is True

    def test_eg_concluded_not_required_failure(self) -> None:
        """EG concluded with failure, not required → release (EG informational)."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert children_ready_for_success_status(payload) is True

    def test_eg_concluded_not_required_build_failure(self) -> None:
        """EG build failure (test skipped), not required → release."""
        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
            eg_test=GATE_STATUS_PENDING,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert children_ready_for_success_status(payload) is True

    def test_eg_concluded_required_success(self) -> None:
        """EG concluded with success, both required → release children."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
            eg_build_required=True,
            eg_test_required=True,
        )
        assert children_ready_for_success_status(payload) is True

    def test_eg_concluded_required_failure(self) -> None:
        """EG concluded with failure, both required → block children."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
            eg_build_required=True,
            eg_test_required=True,
        )
        assert children_ready_for_success_status(payload) is False

    def test_eg_pending_required_must_wait(self) -> None:
        """EG pending, required → must wait."""
        payload = self._payload(eg_build_required=True, eg_test_required=True)
        assert children_ready_for_success_status(payload) is False

    def test_builds_pending_always_blocks(self) -> None:
        """Component builds not passed → always block, regardless of EG."""
        payload = self._payload(builds=GATE_STATUS_PENDING)
        assert children_ready_for_success_status(payload) is False

    def test_builds_failure_always_blocks(self) -> None:
        """Component builds failed → always block, regardless of EG."""
        payload = self._payload(builds=GATE_STATUS_FAILURE)
        assert children_ready_for_success_status(payload) is False

    def test_eg_build_success_test_pending_not_required_waits(self) -> None:
        """EG build passed but test still pending → not concluded → wait."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_PENDING,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert children_ready_for_success_status(payload) is False


class TestDeriveLegacyOverallStatusBehaviorMatrix:
    """Full behavior matrix for derive_legacy_overall_status.

    Mirrors the children_ready matrix for the legacy status string derivation.
    With the new defaults: EG build and EG test are both required.
    """

    @staticmethod
    def _payload(
        builds: str = GATE_STATUS_SUCCESS,
        eg_build: str = GATE_STATUS_PENDING,
        eg_test: str = GATE_STATUS_PENDING,
        eg_build_required: bool = True,
        eg_test_required: bool = True,
    ) -> dict:
        p: dict = {}
        set_gate_status(p, GATE_COMPONENT_BUILDS, builds)
        set_gate_status(p, GATE_EARLY_GATE_BUILD, eg_build)
        set_gate_status(p, GATE_EARLY_GATE_TEST, eg_test)
        set_gate_required(p, GATE_EARLY_GATE_BUILD, eg_build_required)
        set_gate_required(p, GATE_EARLY_GATE_TEST, eg_test_required)
        return p

    def test_builds_pending_returns_none(self) -> None:
        payload = self._payload(builds=GATE_STATUS_PENDING)
        assert derive_legacy_overall_status(payload) is None

    def test_builds_failure_returns_failure(self) -> None:
        payload = self._payload(builds=GATE_STATUS_FAILURE)
        assert derive_legacy_overall_status(payload) == "failure"

    # --- New behavior matrix (EG build and test both required) ---

    # Scenario 1: EG build passed + test passed → success
    def test_eg_build_pass_test_pass_success(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
        )
        assert derive_legacy_overall_status(payload) == "success"

    # Scenario 2: EG build passed + test failed → failure (test is required)
    def test_eg_build_pass_test_fail_success(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
        )
        assert derive_legacy_overall_status(payload) == "failure"

    # Scenario 3: EG build failed + test not run → failure
    def test_eg_build_fail_test_not_run_failure(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
            eg_test=GATE_STATUS_PENDING,
        )
        assert derive_legacy_overall_status(payload) == "failure"

    # Scenario 4: EG build failed + test passed → failure (build must pass)
    def test_eg_build_fail_test_pass_failure(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
            eg_test=GATE_STATUS_SUCCESS,
        )
        assert derive_legacy_overall_status(payload) == "failure"

    # Scenario 5: EG pending → early-gate-triggered (wait)
    def test_eg_pending_waits(self) -> None:
        payload = self._payload()
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    # --- Preserved older scenarios (both not required) ---

    def test_eg_pending_not_required_waits(self) -> None:
        """PR #172 regression: EG pending, not required → must wait."""
        payload = self._payload(eg_build_required=False, eg_test_required=False)
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    def test_eg_concluded_not_required_success(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert derive_legacy_overall_status(payload) == "success"

    def test_eg_concluded_not_required_failure(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert derive_legacy_overall_status(payload) == "success"

    def test_eg_concluded_required_success(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
            eg_build_required=True,
            eg_test_required=True,
        )
        assert derive_legacy_overall_status(payload) == "success"

    def test_eg_concluded_required_failure(self) -> None:
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_FAILURE,
            eg_build_required=True,
            eg_test_required=True,
        )
        assert derive_legacy_overall_status(payload) == "failure"

    def test_eg_pending_required_waits(self) -> None:
        payload = self._payload(eg_build_required=True, eg_test_required=True)
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    def test_eg_build_success_test_pending_not_required_waits(self) -> None:
        """EG build passed but test still pending → not concluded → wait."""
        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_PENDING,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    def test_eg_build_failure_not_required_success(self) -> None:
        """EG build failed → pair concluded. Not required → success."""
        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
            eg_test=GATE_STATUS_PENDING,
            eg_build_required=False,
            eg_test_required=False,
        )
        assert derive_legacy_overall_status(payload) == "success"


class TestPR172RegressionScenario:
    """Exact reproduction of the PR #172 regression scenario.

    PR #172 (Leader PR) exposed the bug: children merged at 11:37 UTC,
    but EG wasn't triggered until 11:38 UTC — 1 minute later.

    Root cause: children_ready_for_success_status() returned True
    immediately when EG gates were not required, WITHOUT checking
    early_gate_concluded(). This caused child PRs to auto-merge before
    EG even ran.
    """

    def test_children_must_not_be_released_before_eg_runs(self) -> None:
        """Exact PR #172 scenario: EG not concluded, gates not required."""
        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        # Override both EG gates to not required for this "both not required" scenario.
        set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
        set_gate_required(payload, GATE_EARLY_GATE_TEST, False)
        assert get_gate_required(payload, GATE_EARLY_GATE_BUILD) is False
        assert get_gate_required(payload, GATE_EARLY_GATE_TEST) is False
        assert get_gate_status(payload, GATE_EARLY_GATE_BUILD) == GATE_STATUS_PENDING
        assert get_gate_status(payload, GATE_EARLY_GATE_TEST) == GATE_STATUS_PENDING

        # Bug: old code returned True here (children released before EG runs).
        # Fix: returns False — EG must conclude first.
        assert children_ready_for_success_status(payload) is False

        # derive_legacy_overall_status must also indicate waiting.
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    def test_children_released_after_eg_concludes_successfully(self) -> None:
        """PR #163 scenario: EG concludes with success → children released."""
        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
        # EG build now required by default — but it passed, so children released.
        assert get_gate_required(payload, GATE_EARLY_GATE_BUILD) is True

        assert children_ready_for_success_status(payload) is True
        assert derive_legacy_overall_status(payload) == "success"

    def test_children_released_after_eg_fails_when_not_required(self) -> None:
        """EG failure is informational when not required → children still released."""
        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        # Override both EG gates to not required for this scenario.
        set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
        set_gate_required(payload, GATE_EARLY_GATE_TEST, False)
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_FAILURE)
        # EG build failure → pair concluded (test never starts).
        assert children_ready_for_success_status(payload) is True
        assert derive_legacy_overall_status(payload) == "success"


class TestShouldDeferChildSuccessStatusIntegration:
    """Integration tests: should_defer_child_success_status with EG gate states.

    This function is the main caller of children_ready_for_success_status
    in the PR monitor flow.
    """

    @staticmethod
    def _payload(
        builds: str = GATE_STATUS_SUCCESS,
        eg_build: str = GATE_STATUS_PENDING,
        eg_test: str = GATE_STATUS_PENDING,
    ) -> dict:
        p: dict = {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component/pull/1",
                 "pr-status": "success"},
            ],
        }
        set_gate_status(p, GATE_COMPONENT_BUILDS, builds)
        set_gate_status(p, GATE_EARLY_GATE_BUILD, eg_build)
        set_gate_status(p, GATE_EARLY_GATE_TEST, eg_test)
        return p

    def test_defer_while_eg_pending_not_required(self) -> None:
        """Children must be deferred while EG is pending even when not required."""
        from scripts.gap_pr_monitor import should_defer_child_success_status

        payload = self._payload()
        # A passing child should be deferred because EG hasn't concluded.
        assert should_defer_child_success_status(
            pr_status="success",
            batch_concluded=True,
            payload=payload,
        ) is True

    def test_no_defer_after_eg_concludes(self) -> None:
        """After EG concludes, children should not be deferred."""
        from scripts.gap_pr_monitor import should_defer_child_success_status

        payload = self._payload(
            eg_build=GATE_STATUS_SUCCESS,
            eg_test=GATE_STATUS_SUCCESS,
        )
        assert should_defer_child_success_status(
            pr_status="success",
            batch_concluded=True,
            payload=payload,
        ) is False

    def test_no_defer_after_eg_fails_not_required(self) -> None:
        """EG failure + not required → children not deferred (informational)."""
        from scripts.gap_pr_monitor import should_defer_child_success_status

        payload = self._payload(
            eg_build=GATE_STATUS_FAILURE,
        )
        # Override both EG gates to not required for this scenario.
        set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
        set_gate_required(payload, GATE_EARLY_GATE_TEST, False)
        # EG build failure → pair concluded → not required → children ready.
        assert should_defer_child_success_status(
            pr_status="success",
            batch_concluded=True,
            payload=payload,
        ) is False

    def test_failing_child_never_deferred(self) -> None:
        """A child that failed build/merge is never deferred (only passing children)."""
        from scripts.gap_pr_monitor import should_defer_child_success_status

        payload = self._payload()
        assert should_defer_child_success_status(
            pr_status="merge-failure",
            batch_concluded=True,
            payload=payload,
        ) is False


class TestWaitingForEarlyGateConsistency:
    """Verify waiting_for_early_gate is consistent with the fixed functions."""

    def test_waiting_for_early_gate_matches_children_ready_inverse(self) -> None:
        """When builds pass and EG not concluded → waiting_for_early_gate=True."""
        from lib.gap_promotion_gates import waiting_for_early_gate

        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        # EG pending.
        assert waiting_for_early_gate(payload) is True
        assert children_ready_for_success_status(payload) is False

    def test_not_waiting_after_eg_concludes(self) -> None:
        """EG concluded → waiting_for_early_gate=False, children ready."""
        from lib.gap_promotion_gates import waiting_for_early_gate

        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
        assert waiting_for_early_gate(payload) is False
        assert children_ready_for_success_status(payload) is True

    def test_not_waiting_on_build_failure(self) -> None:
        """EG build failure → concluded → not waiting, but build required so blocked."""
        from lib.gap_promotion_gates import waiting_for_early_gate

        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_FAILURE)
        assert waiting_for_early_gate(payload) is False
        # EG build is now required by default, so build failure blocks children.
        assert children_ready_for_success_status(payload) is False


class TestEndToEndMonitorCycleSimulation:
    """End-to-end simulation: full monitor progression through gate states.

    These tests simulate the complete lifecycle of a GAP batch from child
    builds passing through EG triggering, running, and concluding.
    """

    @staticmethod
    def _fresh_payload() -> dict:
        return {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component-a/pull/1",
                 "pr-status": "success", "head-sha": "a" * 40},
                {"pr-url": "https://github.com/acme/component-b/pull/2",
                 "pr-status": "success", "head-sha": "b" * 40},
            ],
        }

    def test_full_cycle_eg_not_triggered_children_held(self) -> None:
        """Children pass builds → EG not triggered yet → children HELD."""
        from lib.gap_promotion_gates import (
            apply_component_builds_from_children,
            should_trigger_early_gate,
            waiting_for_early_gate,
        )

        payload = self._fresh_payload()
        # Stage 1: apply component-builds from children.
        status = apply_component_builds_from_children(payload)
        assert status == GATE_STATUS_SUCCESS

        # EG should be triggered.
        assert should_trigger_early_gate(payload) is True

        # But EG hasn't run yet — EG gates still pending.
        assert waiting_for_early_gate(payload) is True

        # Children must NOT be released.
        assert children_ready_for_success_status(payload) is False
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"

    def test_full_cycle_eg_triggered_then_concludes_success(self) -> None:
        """Children pass → EG triggered → EG concludes success → children released."""
        from lib.gap_promotion_gates import (
            apply_component_builds_from_children,
            early_gate_concluded,
            should_trigger_early_gate,
        )

        payload = self._fresh_payload()
        apply_component_builds_from_children(payload)
        assert should_trigger_early_gate(payload) is True

        # Simulate EG running and concluding successfully.
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)

        assert early_gate_concluded(payload) is True
        assert children_ready_for_success_status(payload) is True
        assert derive_legacy_overall_status(payload) == "success"

    def test_full_cycle_eg_fails_not_required_children_released(self) -> None:
        """Children pass → EG fails → not required → children still released."""
        from lib.gap_promotion_gates import (
            apply_component_builds_from_children,
            early_gate_concluded,
        )

        payload = self._fresh_payload()
        apply_component_builds_from_children(payload)

        # Override both EG gates to not required for this scenario.
        set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
        set_gate_required(payload, GATE_EARLY_GATE_TEST, False)

        # Simulate EG build failure (tests never start).
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_FAILURE)

        assert early_gate_concluded(payload) is True
        # EG not required → failure is informational → children released.
        assert children_ready_for_success_status(payload) is True
        assert derive_legacy_overall_status(payload) == "success"

    def test_full_cycle_eg_fails_required_children_blocked(self) -> None:
        """Children pass → EG fails → required → children blocked."""
        from lib.gap_promotion_gates import (
            apply_component_builds_from_children,
            early_gate_concluded,
        )

        payload = self._fresh_payload()
        apply_component_builds_from_children(payload)

        # Make EG required.
        set_gate_required(payload, GATE_EARLY_GATE_BUILD, True)
        set_gate_required(payload, GATE_EARLY_GATE_TEST, True)

        # Simulate EG failure.
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_FAILURE)

        assert early_gate_concluded(payload) is True
        # EG required + failure → children blocked.
        assert children_ready_for_success_status(payload) is False
        assert derive_legacy_overall_status(payload) == "failure"

    def test_full_cycle_eg_partial_children_held(self) -> None:
        """EG build passes, test still running → not concluded → children held."""
        from lib.gap_promotion_gates import (
            apply_component_builds_from_children,
            early_gate_concluded,
        )

        payload = self._fresh_payload()
        apply_component_builds_from_children(payload)

        # EG build done, test still running.
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        # eg_test remains pending.

        assert early_gate_concluded(payload) is False
        assert children_ready_for_success_status(payload) is False
        assert derive_legacy_overall_status(payload) == "early-gate-triggered"


class TestDecideOverallFromCommentsIntegration:
    """Integration tests for decide_overall_from_comments with the EG gate fix.

    Verifies the merge-orchestrator's decision logic is consistent with
    the fixed children_ready_for_success_status.
    """

    def test_eg_concluded_success_not_required(self) -> None:
        """decide_overall returns success when EG concludes, not required."""
        from scripts.gap_early_gate_results import decide_overall_from_comments

        payload: dict = {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component/pull/1",
                 "pr-status": "success"},
            ],
        }
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)

        overall, reason, snap = decide_overall_from_comments(
            comments=[], labels=[], payload=payload,
            eg_already_concluded=True,
        )
        # Already concluded with success → no-op.
        assert overall is None
        assert "already concluded" in reason

    def test_eg_concluded_failure_not_required_still_success(self) -> None:
        """decide_overall → success when EG fails but isn't required."""
        from scripts.gap_early_gate_results import decide_overall_from_comments

        payload: dict = {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component/pull/1",
                 "pr-status": "success"},
            ],
        }
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        # Override both EG gates to not required for this scenario.
        set_gate_required(payload, GATE_EARLY_GATE_BUILD, False)
        set_gate_required(payload, GATE_EARLY_GATE_TEST, False)

        # Simulate EG build failed from comment/label.
        overall, reason, snap = decide_overall_from_comments(
            comments=[],
            labels=["early-gate-build-failed"],
            payload=payload,
        )
        # EG build failure → concluded. Not required → success.
        assert overall == "success"

    def test_eg_not_concluded_returns_none(self) -> None:
        """decide_overall returns None when EG hasn't concluded yet."""
        from scripts.gap_early_gate_results import decide_overall_from_comments

        payload: dict = {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component/pull/1",
                 "pr-status": "success"},
            ],
        }
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        # EG build success from label, but test not concluded.
        overall, reason, snap = decide_overall_from_comments(
            comments=[], labels=["early-gate-build-successful"],
            payload=payload,
        )
        assert overall is None
        assert "waiting" in reason


class TestCallerConsistency:
    """Verify callers of children_ready and derive_legacy handle the fix correctly.

    These tests ensure compute_overall_status, should_trigger_early_gate,
    and other callers produce consistent results with the fixed functions.
    """

    def test_compute_overall_status_waits_for_eg(self) -> None:
        """compute_overall_status (gap_pr_monitor) must also wait for EG."""
        from scripts.gap_pr_monitor import compute_overall_status

        payload: dict = {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component/pull/1",
                 "pr-status": "success"},
            ],
        }
        # compute_overall applies component-builds from children, then derives.
        result = compute_overall_status(payload)
        # Builds succeed from children, but EG not concluded → must wait.
        assert result == "early-gate-triggered"

    def test_should_trigger_early_gate_unaffected(self) -> None:
        """should_trigger_early_gate is based on builds, not EG status."""
        from lib.gap_promotion_gates import should_trigger_early_gate

        payload: dict = {}
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        # should_trigger_early_gate only checks builds=success (and not retired).
        assert should_trigger_early_gate(payload) is True

    def test_children_ready_with_retired_payload(self) -> None:
        """Retired payloads always return False, regardless of gate state."""
        from lib.leader_lifecycle import retire_leader

        payload: dict = {
            "pull-requests": [
                {"pr-url": "https://github.com/acme/component/pull/1",
                 "pr-status": "success"},
            ],
        }
        set_gate_status(payload, GATE_COMPONENT_BUILDS, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_BUILD, GATE_STATUS_SUCCESS)
        set_gate_status(payload, GATE_EARLY_GATE_TEST, GATE_STATUS_SUCCESS)
        # Before retirement: children are ready.
        assert children_ready_for_success_status(payload) is True
        # After retirement: always False.
        retire_leader(
            payload,
            replacement_url="https://github.com/acme/gap/pull/10",
            source_sha="a" * 40,
        )
        assert children_ready_for_success_status(payload) is False
