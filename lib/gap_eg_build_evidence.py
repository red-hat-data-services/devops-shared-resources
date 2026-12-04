"""Standalone parser for Early Gate build verdict comments on Leader PRs.

The EG pipeline posts a structured verdict comment after building operator,
bundle, and FBC images.  This module parses that comment body to extract
build evidence (pass/fail per block, build URLs, PipelineRun URL) for use
in GAP failure notifications and reporting.

The comment format is defined by the ``post-build-complete-comment`` Tekton
task in ``konflux-central``.  A hidden HTML marker identifies the comment.
Two shapes exist:

Multiline (with KV metadata on subsequent lines)::

    <!-- early-gate-build-complete
    GAP_PR_COMMIT=abc123
    OPERATOR_IMAGE_REF_BY_DIGEST=quay.io/...@sha256:...
    ...
    -->

Single-line / bare (self-closing, no KV metadata)::

    <!-- early-gate-build-complete -->

This module handles both shapes.  It has **no imports from early-gate
modules** and is usable as a standalone parser by any GAP component.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Optional, Sequence

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EG_COMMENT_MARKER = "<!-- early-gate-build-complete"

# Regex to extract the full HTML comment block.
# Supports both multiline markers (newline after the tag, KV pairs on
# subsequent lines) and single-line/bare markers like
# ``<!-- early-gate-build-complete -->`` or
# ``<!-- early-gate-build-complete GAP_PR_COMMIT=abc123 -->``.
_MARKER_RE = re.compile(
    r"<!--\s*early-gate-build-complete\s*(.*?)-->",
    re.DOTALL,
)

# Key=Value lines inside the HTML comment.
_KV_RE = re.compile(r"^([A-Z_]+)=(.+)$", re.MULTILINE)

# Heading detection.
_PASSED_HEADING_RE = re.compile(
    r":white_check_mark:\s*\*\*Early Gate(?:\s+Build)?\s+[Pp]assed\*\*"
)
_FAILED_HEADING_RE = re.compile(
    r":x:\s*\*\*Early Gate(?:\s+Build)?\s+[Ff]ailed\*\*"
)

# Block status rows in the failure blocks table.
# Matches lines like: | 1 · Operator | :white_check_mark: passed | n/a |
_BLOCK_ROW_RE = re.compile(
    r"\|\s*\d+\s*·\s*(?P<block>\w+)\s*\|\s*(?P<status>[^|]+)\|",
)

# Build link extraction.
_OPERATOR_BUILD_LINK_RE = re.compile(r"\[Operator build\]\(([^)]+)\)")
_BUNDLE_BUILD_LINK_RE = re.compile(r"\[Bundle build\]\(([^)]+)\)")
_FBC_BUILD_LINK_RE = re.compile(r"\[FBC build\]\(([^)]+)\)")

# PipelineRun URL from the Field/Value table.
_PIPELINERUN_LINK_RE = re.compile(
    r"\|\s*\*\*PipelineRun\*\*\s*\|\s*\[`[^`]*`\]\(([^)]+)\)\s*\|"
)


# ---------------------------------------------------------------------------
# Data class
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class EGBuildEvidence:
    """Parsed Early Gate build verdict from a Leader PR comment.

    Attributes:
        overall_passed: Whether the EG build passed (all blocks succeeded).
        operator_status: "passed", "failed", or "did_not_run".
        bundle_status: Same values.
        fbc_status: Same values.
        operator_build_url: URL to the operator build PipelineRun, if present.
        bundle_build_url: URL to the bundle build PipelineRun, if present.
        fbc_build_url: URL to the FBC build PipelineRun, if present.
        pipelinerun_url: URL to the overall EG PipelineRun, if present.
        gap_pr_commit: The Leader PR commit SHA recorded in the verdict.
    """

    overall_passed: bool
    operator_status: str
    bundle_status: str
    fbc_status: str
    operator_build_url: Optional[str] = None
    bundle_build_url: Optional[str] = None
    fbc_build_url: Optional[str] = None
    pipelinerun_url: Optional[str] = None
    gap_pr_commit: Optional[str] = None


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def is_eg_verdict_comment(body: str) -> bool:
    """Return True if ``body`` contains the Early Gate verdict HTML marker.

    This is a fast check suitable for filtering comments before full parsing.
    """
    try:
        return bool(body) and EG_COMMENT_MARKER in body
    except Exception:
        return False


def parse_eg_verdict(body: str) -> Optional[EGBuildEvidence]:
    """Parse a single EG verdict comment body into structured evidence.

    Returns ``None`` when the body does not contain a recognisable EG verdict.
    All exceptions are caught and logged; the function never raises.
    """
    try:
        if not is_eg_verdict_comment(body):
            return None
        return _do_parse(body)
    except Exception:
        logger.warning("Failed to parse EG verdict comment", exc_info=True)
        return None


def find_latest_eg_verdict(
    comments: Sequence[Any],
) -> Optional[EGBuildEvidence]:
    """Find and parse the most recent EG verdict from a list of PR comments.

    ``comments`` is a sequence of dicts, each with at least a ``body`` key.
    Comments are searched in reverse order (newest first) so the latest
    verdict wins when multiple exist.

    Returns ``None`` when no EG verdict comment is found or parsing fails.
    All exceptions are caught and logged; the function never raises.
    """
    try:
        if not comments:
            return None
        # Iterate newest-first so we find the latest verdict.
        for comment in reversed(list(comments)):
            if not isinstance(comment, dict):
                continue
            body = comment.get("body")
            if not body or not isinstance(body, str):
                continue
            if not is_eg_verdict_comment(body):
                continue
            evidence = parse_eg_verdict(body)
            if evidence is not None:
                return evidence
        return None
    except Exception:
        logger.warning("Failed to find EG verdict in comments", exc_info=True)
        return None


# ---------------------------------------------------------------------------
# Internal parsing
# ---------------------------------------------------------------------------

def _normalise_block_status(raw: str) -> str:
    """Map a rendered block-state cell to a canonical status string.

    The ``post-build-complete-comment`` task renders block statuses as:
        Succeeded → ``:white_check_mark: passed``
        Failed    → ``:x: failed``
        None/""   → ``— did not run``
    """
    text = raw.strip()
    lower = text.lower()
    if "passed" in lower or ":white_check_mark:" in text:
        return "passed"
    if "failed" in lower or ":x:" in text:
        return "failed"
    if "did not run" in lower or text.startswith("—") or text.startswith("\u2014"):
        return "did_not_run"
    # Unknown status text — return as-is for diagnostics.
    return text.strip() if text else "did_not_run"


def _do_parse(body: str) -> Optional[EGBuildEvidence]:
    """Core parsing logic, expected to be called within a try/except."""
    # --- Extract HTML marker block ---
    marker_match = _MARKER_RE.search(body)
    if not marker_match:
        return None

    marker_content = marker_match.group(1)
    kv_pairs = {k: v.strip() for k, v in _KV_RE.findall(marker_content)}

    gap_pr_commit = kv_pairs.get("GAP_PR_COMMIT")
    has_operator = bool(kv_pairs.get("OPERATOR_IMAGE_REF_BY_DIGEST"))
    has_bundle = bool(kv_pairs.get("BUNDLE_IMAGE_REF_BY_DIGEST"))
    has_fbc = bool(kv_pairs.get("FBC_IMAGE_REF_BY_DIGEST"))

    # --- Determine overall pass/fail ---
    if _PASSED_HEADING_RE.search(body):
        overall_passed = True
    elif _FAILED_HEADING_RE.search(body):
        overall_passed = False
    else:
        # Fallback: success when all three image refs are present.
        overall_passed = has_operator and has_bundle and has_fbc

    # --- Per-block status ---
    if overall_passed:
        operator_status = "passed"
        bundle_status = "passed"
        fbc_status = "passed"
    else:
        # Parse the failure blocks table.
        block_statuses = _parse_block_statuses(body)
        operator_status = block_statuses.get("operator", "did_not_run")
        bundle_status = block_statuses.get("bundle", "did_not_run")
        fbc_status = block_statuses.get("fbc", "did_not_run")

    # --- Build links ---
    operator_build_url = _extract_link(_OPERATOR_BUILD_LINK_RE, body)
    bundle_build_url = _extract_link(_BUNDLE_BUILD_LINK_RE, body)
    fbc_build_url = _extract_link(_FBC_BUILD_LINK_RE, body)

    # --- PipelineRun URL ---
    pipelinerun_url = _extract_link(_PIPELINERUN_LINK_RE, body)

    return EGBuildEvidence(
        overall_passed=overall_passed,
        operator_status=operator_status,
        bundle_status=bundle_status,
        fbc_status=fbc_status,
        operator_build_url=operator_build_url,
        bundle_build_url=bundle_build_url,
        fbc_build_url=fbc_build_url,
        pipelinerun_url=pipelinerun_url,
        gap_pr_commit=gap_pr_commit,
    )


def _parse_block_statuses(body: str) -> dict[str, str]:
    """Extract per-block build statuses from the failure blocks table."""
    statuses: dict[str, str] = {}
    for match in _BLOCK_ROW_RE.finditer(body):
        block_name = match.group("block").strip().lower()
        raw_status = match.group("status").strip()
        statuses[block_name] = _normalise_block_status(raw_status)
    return statuses


def _extract_link(pattern: re.Pattern[str], body: str) -> Optional[str]:
    """Extract the first URL captured by ``pattern`` from ``body``."""
    match = pattern.search(body)
    if match:
        url = match.group(1).strip()
        return url if url else None
    return None
