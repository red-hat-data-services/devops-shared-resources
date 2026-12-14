"""Produce the final feasibility verdict from GitHub Actions needs results."""
from __future__ import annotations

import os
import sys
from pathlib import Path


def verdict(setup_result: str, check: str, matrix_result: str) -> tuple[bool, str]:
    if setup_result != "success":
        return False, f"Release configuration/setup did not succeed: {setup_result}"
    if check == "false" and matrix_result == "skipped":
        return True, "Not applicable: no active releases (configuration validated)."
    if check == "true" and matrix_result == "success":
        return True, "All release merge dry runs succeeded."
    return False, f"Unexpected feasibility result: check={check!r}, matrix={matrix_result!r}"


def main() -> int:
    passed, message = verdict(
        os.environ.get("SETUP_RESULT", ""),
        os.environ.get("CHECK_RELEASES", ""),
        os.environ.get("MATRIX_RESULT", ""),
    )
    print(message, file=sys.stdout if passed else sys.stderr)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with Path(summary).open("a", encoding="utf-8") as handle:
            handle.write(f"## Main-to-release feasibility\n\n{message}\n")
    return 0 if passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
